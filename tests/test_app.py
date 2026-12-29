# SPDX-License-Identifier: AGPL-3.0-or-later
"""The wiring in app.py and the settings dialog: real app and window, fake network and audio."""

from __future__ import annotations

import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from fakes import (
    FakeAssistantBackend,
    FakeAudioBackend,
    FakeFileStore,
    FakeScheduler,
    ImmediateRunner,
    make_server_check,
    make_turn_result,
)
from nc_voice import config
from nc_voice.types import (
    AppError,
    AuthError,
    Earcon,
    ErrorKind,
    NetworkError,
    PendingAction,
    ServerPart,
    Settings,
    Stage,
    StartSource,
    TrayState,
    WakeWordStatus,
)

pytestmark = [pytest.mark.gtk, pytest.mark.gst]

SERVER = "https://cloud.example.com"
QUIET_MS = 2000  # longer than any earcon


def iterate(condition=lambda: False, timeout: float = 3.0) -> bool:
    from gi.repository import GLib

    end = time.monotonic() + timeout
    while not condition():
        if time.monotonic() > end:
            return False
        GLib.MainContext.default().iteration(False)
        time.sleep(0.002)
    return True


class Runner(ImmediateRunner):
    def __init__(self, max_workers: int = 4) -> None:
        super().__init__()

    def shutdown(self) -> None:
        pass


class Client(FakeAssistantBackend, FakeFileStore):
    """Both interfaces of NCClient in one object, like the real one."""

    def __init__(self) -> None:
        FakeAssistantBackend.__init__(self)
        backend_calls = self.calls
        FakeFileStore.__init__(self)
        self.calls = backend_calls


class FakeKeyring:
    def __init__(self) -> None:
        self.passwords = {(SERVER, "alice@example.com"): "app-password"}
        self.error: AppError | None = None
        self.hold = False  # keep lookups waiting, like an unlock prompt
        self.waiting: list = []
        self.clearing: list | None = None  # a list: keep removals waiting

    def lookup(self, server, login_name, on_done):
        def answer():
            on_done(None if self.error else self.passwords.get((server, login_name)), self.error)

        self.waiting.append(answer) if self.hold else answer()

    def store(self, server, login_name, app_password, on_done):
        self.passwords[server, login_name] = app_password
        on_done(None)

    def clear(self, server, login_name, on_done):
        def finish():
            self.passwords.pop((server, login_name), None)
            on_done(None)

        finish() if self.clearing is None else self.clearing.append(finish)


class FakeWakeWord:
    """WakeWordService without a microphone; ``opened`` counts how often it would open one."""

    def __init__(self, runner, on_detected) -> None:
        self.on_detected = on_detected
        self.status = WakeWordStatus.OFF
        self.vosk = self.model = self.supported = True
        self.opened = 0
        self.running = None
        self._callbacks: list = []

    def connect_status(self, callback):
        self._callbacks.append(callback)

    def _set(self, status):
        self.opened += status is WakeWordStatus.LISTENING
        self.status = status
        for callback in self._callbacks:
            callback(status)
        return status

    def enable(self, *, paused=False):
        if not self.vosk:
            return self._set(WakeWordStatus.NOT_DOWNLOADED if self.supported else WakeWordStatus.UNSUPPORTED)
        if not self.model:
            return self._set(WakeWordStatus.NOT_DOWNLOADED)
        return self._set(WakeWordStatus.PAUSED if paused else WakeWordStatus.LISTENING)

    def missing(self):
        parts = {}
        if not self.vosk:
            parts["speech engine"] = config.WAKE_WORD.engine["cpython-312-x86_64-linux-gnu"]
        if not self.model:
            parts["speech model"] = (config.WAKE_WORD.model,)
        return parts

    def download(self, on_progress, on_done):
        self.running = SimpleNamespace(progress=on_progress, done=on_done)
        self._set(WakeWordStatus.DOWNLOADING)

    def disable(self):
        self._set(WakeWordStatus.OFF)
        running, self.running = self.running, None
        if running is not None:
            running.done(AppError(ErrorKind.INTERNAL, "The download was cancelled."))

    def finish_download(self, error=None):
        running, self.running = self.running, None
        self.vosk = self.model = error is None
        running.done(error)

    def pause(self):
        if self.status is WakeWordStatus.LISTENING:
            self._set(WakeWordStatus.PAUSED)

    def resume(self):
        if self.status is WakeWordStatus.PAUSED:
            self._set(WakeWordStatus.LISTENING)


@pytest.fixture
def make_app(monkeypatch):
    """Build a started app; ``account=False`` starts logged out."""
    from gi.repository import Gio

    from nc_voice import account as account_module
    from nc_voice import app as app_module
    from nc_voice.settings import SettingsStore

    started = []

    def make(*, account: bool = True, wake_word: bool = False, keyring: FakeKeyring | None = None,
             worker=Runner, speech: bytes | None = None, say_phrases: bool = True):
        parts = SimpleNamespace(
            audio=FakeAudioBackend(), client=Client(), scheduler=FakeScheduler(),
            keyring=keyring or FakeKeyring(), store=SettingsStore(), revoked=[], notifications={},
        )
        if speech is not None:
            parts.client.speech = speech
        user = ("alice@example.com", "alice") if account else (None, None)
        parts.store.save(Settings(
            server=SERVER if account else None, login_name=user[0], user_id=user[1],
            wake_word_enabled=wake_word, say_phrases=say_phrases,
        ))
        monkeypatch.setattr(app_module, "Keyring", lambda: parts.keyring)
        monkeypatch.setattr(app_module, "GstAudioBackend", lambda: parts.audio)
        monkeypatch.setattr(app_module, "Worker", worker)
        monkeypatch.setattr(app_module, "GLibScheduler", lambda: parts.scheduler)
        monkeypatch.setattr(app_module, "WakeWordService", FakeWakeWord)
        monkeypatch.setattr(app_module, "NCClient", lambda creds, ca_file=None: parts.client)
        monkeypatch.setattr(app_module.hotkey, "current", lambda *_args: None)
        monkeypatch.setattr(
            account_module, "revoke_app_password",
            lambda creds, verify=True: parts.revoked.append(creds.login_name) or True,
        )
        app = app_module.NCVoiceApp()
        app.set_application_id(f"{config.APP_ID}.Test{time.monotonic_ns()}")  # one per app
        app.set_flags(Gio.ApplicationFlags.NON_UNIQUE | Gio.ApplicationFlags.HANDLES_COMMAND_LINE)
        monkeypatch.setattr(
            app_module.NCVoiceApp, "send_notification",
            lambda _app, key, note: parts.notifications.__setitem__(key, note),
        )
        monkeypatch.setattr(
            app_module.NCVoiceApp, "withdraw_notification",
            lambda _app, key: parts.notifications.pop(key, None),
        )
        app.register(None)
        started.append(app)
        parts.app, parts.window, parts.wake_word = app, app._window, app._wake_word
        parts.action = lambda name: app.activate_action(name, None)
        parts.escape = lambda: parts.window.activate_action("win.stop", None)
        return parts

    yield make
    for app in started:
        app._account.when_idle = lambda fn: fn()
        app._quit()
        app._window.destroy()
    iterate(timeout=0.05)


def finish_sounds(parts) -> None:
    parts.scheduler.advance(QUIET_MS)


# ---- one conversation ------------------------------------------------------
def test_whole_conversation_from_the_shortcut(make_app):
    parts = make_app()
    parts.client.with_audio = True
    assert not parts.window.get_visible()  # nothing pops up at start
    parts.app._toggle(StartSource.HOTKEY)
    assert parts.window.get_visible() and parts.window.page == "conversation"
    assert parts.audio.mic_open and "(microphone on)" in parts.window.get_title()

    parts.audio.finish_recording()
    assert not parts.audio.mic_open and parts.audio.playing
    assert parts.window.get_title() == "NC Voice – Speaking"

    parts.audio.finish_playback()
    finish_sounds(parts)
    assert parts.audio.mic_open  # listens again without any click

    parts.app._toggle(StartSource.HOTKEY)
    assert not parts.audio.mic_open and parts.window.get_title() == "NC Voice – Ready"
    assert parts.audio.earcons[-1] is Earcon.GOODBYE


def test_confirm_and_escape_reach_the_conversation(make_app):
    action = PendingAction("Send Talk message", None, {}, {})
    parts = make_app()
    parts.client.voice_turns.extend([make_turn_result(pending_actions=(action,))] * 2)
    parts.app._toggle(StartSource.HOTKEY)
    parts.audio.finish_recording()
    parts.window.activate_action("win.confirm", None)
    assert parts.client.count("run_confirmation_turn") == 1
    finish_sounds(parts)
    parts.audio.finish_recording()
    assert "Confirm" in parts.window.get_title()
    parts.escape()
    assert not parts.app._controller.active
    assert parts.client.count("run_confirmation_turn") == 1  # Esc never confirms


def test_stopped_conversations_do_not_block_the_next_one(make_app, monkeypatch):
    """A stopped job waits for the server, for a slow upload up to two minutes."""
    import threading

    from nc_voice.worker import Worker

    parts = make_app(worker=Worker)
    release, check, calls = threading.Event(), parts.client.check_server, []

    def slow_check():
        calls.append(1)
        if len(calls) <= 5:
            release.wait(10)
        return check()

    monkeypatch.setattr(parts.client, "check_server", slow_check)
    try:
        for number in range(5):
            parts.app._toggle(StartSource.HOTKEY)
            iterate(lambda: len(calls) > number, 0.3)
            parts.app._toggle(StartSource.HOTKEY)
        finish_sounds(parts)
        parts.app._toggle(StartSource.HOTKEY)
        assert iterate(lambda: parts.audio.mic_open)
    finally:
        release.set()


def test_closing_the_window_closes_the_microphone(make_app):
    parts = make_app()
    parts.app._toggle(StartSource.TRAY)
    assert parts.audio.mic_open
    parts.window.close()
    assert not parts.audio.mic_open and not parts.window.get_visible()


def test_missing_server_part_is_named_and_the_microphone_stays_off(make_app):
    from test_window import shown_texts

    parts = make_app()
    parts.client.server_check = make_server_check(missing=[ServerPart.TEXT_TO_SPEECH])
    parts.app._toggle(StartSource.HOTKEY)
    iterate(timeout=0.4)
    assert "Text to speech is not set up on your server." in shown_texts(parts.window)
    assert not any(call[0] == "start_recording" for call in parts.audio.calls)


# ---- phrases ---------------------------------------------------------------
PHRASE_COUNT = sum(map(len, config.PHRASES.texts.values()))


def phrase_files() -> list:
    folder = config.phrases_dir()
    return sorted(folder.iterdir()) if folder.exists() else []


def test_phrases_are_fetched_at_start_and_played(make_app):
    parts = make_app(speech=b"phrase")
    assert parts.client.count("make_speech") == len(phrase_files()) == PHRASE_COUNT
    parts.app._toggle(StartSource.HOTKEY)
    parts.audio.finish_recording()
    assert parts.audio.playing_path in phrase_files() and parts.audio.earcons == []
    assert parts.client.count("make_speech") == PHRASE_COUNT  # not asked again
    parts.audio.finish_playback()
    finish_sounds(parts)
    assert parts.audio.mic_open


def test_phrases_are_fetched_after_a_login_and_deleted_at_logout(make_app):
    from nc_voice.types import Credentials

    parts = make_app(account=False, speech=b"phrase")
    assert parts.client.count("make_speech") == 0
    parts.app._logged_in(Credentials(SERVER, "alice@example.com", "new", "alice"))
    old = phrase_files()
    assert len(old) == PHRASE_COUNT
    parts.app._logged_in(Credentials(SERVER, "bob@example.com", "new", "bob"))  # without a logout
    assert len(phrase_files()) == PHRASE_COUNT and set(old).isdisjoint(phrase_files())
    parts.app._logout()
    assert phrase_files() == [] and parts.window.page == "login"


def test_quitting_keeps_the_phrases(make_app):
    parts = make_app(speech=b"phrase")
    parts.app._quit()
    assert len(phrase_files()) == PHRASE_COUNT


def test_slow_phrases_block_neither_a_conversation_nor_logout_and_quit(make_app, monkeypatch):
    import threading

    from nc_voice.types import Credentials
    from nc_voice.worker import Worker

    parts, asked = make_app(account=False, worker=Worker), threading.Event()

    def slow_speech(_text, cancel):
        asked.set()
        cancel.wait(10)
        return b"too late", "audio/mpeg"

    monkeypatch.setattr(parts.client, "make_speech", slow_speech)
    parts.app._logged_in(Credentials(SERVER, "alice@example.com", "new", "alice"))
    assert asked.wait(5) and parts.window.page == "conversation"
    parts.app._toggle(StartSource.HOTKEY)
    assert iterate(lambda: parts.audio.mic_open)
    parts.audio.finish_recording()
    assert parts.audio.earcons == [Earcon.GOT_IT]  # as without phrases
    started = time.monotonic()
    parts.app._logout()
    parts.app._quit()
    assert time.monotonic() - started < 1
    iterate(timeout=0.3)
    assert phrase_files() == []


def test_waiting_phrase_jobs_never_delay_the_logout(make_app, monkeypatch):
    """The server hangs and the user switches the phrases off and on several times."""
    import threading

    from nc_voice.worker import Worker

    parts, release, asked = make_app(worker=Worker), threading.Event(), []

    def hanging_speech(_text, _cancel):
        asked.append(1)
        release.wait(10)
        return b"too late", "audio/mpeg"

    monkeypatch.setattr(parts.client, "make_speech", hanging_speech)
    try:
        for number in range(6):
            parts.app._phrases.forget()
            parts.app._update_phrases()
            iterate(lambda: len(asked) > number, 0.3)
        parts.app._logout()
        assert iterate(lambda: parts.revoked, 2)
        assert len(asked) == 1  # one request at a time
    finally:
        release.set()
    iterate(timeout=0.2)
    assert len(asked) == 1 and phrase_files() == []


def test_failed_phrases_are_not_shown(make_app):
    parts = make_app()
    assert parts.client.count("make_speech") == PHRASE_COUNT and phrase_files() == []
    assert parts.window.page == "conversation" and not parts.window._banner.get_revealed()


def test_with_the_switch_off_nothing_is_fetched(make_app):
    parts = make_app(speech=b"phrase", say_phrases=False)
    parts.app._toggle(StartSource.HOTKEY)
    parts.audio.finish_recording()
    assert parts.audio.earcons[0] is Earcon.GOT_IT
    assert parts.client.count("make_speech") == 0 and phrase_files() == []


def test_switch_for_the_phrases(make_app):
    parts = make_app(speech=b"phrase")
    row = open_settings(parts)._phrases_row
    assert row.get_active() and parts.store.load().say_phrases
    assert (row.get_title(), row.get_subtitle()) == (
        "Say a short phrase while you wait", "Off: a soft sound instead")
    row.set_active(False)
    assert not parts.store.load().say_phrases and phrase_files() == []
    parts.app._preferences.refresh()
    assert not row.get_active() and parts.client.count("make_speech") == PHRASE_COUNT
    row.set_active(True)
    assert parts.store.load().say_phrases and len(phrase_files()) == PHRASE_COUNT
    parts.app._logout()
    row.set_active(False)  # without an account the switch is only saved
    row.set_active(True)
    assert parts.client.count("make_speech") == 2 * PHRASE_COUNT and phrase_files() == []


@pytest.mark.parametrize("stop", ["escape", "close", "lock"])
def test_a_phrase_after_an_error_can_be_silenced(make_app, stop):
    parts = make_app(speech=b"phrase", wake_word=True)
    parts.client.voice_turns.append(NetworkError("offline"))
    parts.app._toggle(StartSource.HOTKEY)
    parts.audio.finish_recording()
    assert parts.audio.playing and not parts.app._controller.active
    assert parts.wake_word.status is WakeWordStatus.PAUSED  # its microphone, too, waits for the phrase
    {"escape": parts.escape, "close": parts.window.close,
     "lock": lambda: parts.app._screen_lock_changed(True)}[stop]()
    assert not parts.audio.playing
    finish_sounds(parts)
    assert parts.wake_word.status is (WakeWordStatus.PAUSED if stop == "lock" else WakeWordStatus.LISTENING)


# ---- account ---------------------------------------------------------------
def test_without_an_account_the_shortcut_shows_the_login_page(make_app):
    parts = make_app(account=False)
    parts.app._toggle(StartSource.HOTKEY)
    assert parts.window.get_visible() and parts.window.page == "login"
    assert not parts.app._controller.active


def test_shortcut_waits_for_the_keyring(make_app):
    keyring = FakeKeyring()
    keyring.hold = True
    parts = make_app(keyring=keyring)
    parts.app._toggle(StartSource.HOTKEY)
    assert parts.window.page == "busy" and not parts.app._controller.active
    keyring.waiting.pop()()
    assert parts.audio.mic_open


def test_keyring_error_is_shown_and_opening_the_app_tries_again(make_app):
    keyring = FakeKeyring()
    keyring.error = AppError(ErrorKind.KEYRING, "Could not open the keyring.")
    parts = make_app(keyring=keyring)
    assert parts.window.page == "login"
    assert parts.window._login._error.get_label() == "Could not open the keyring."
    keyring.error = None
    parts.app.activate()
    assert parts.window.page == "conversation"


def test_opening_the_app_does_not_interrupt_a_running_login(make_app, monkeypatch):
    from gi.repository import Gtk

    monkeypatch.setattr(Gtk.UriLauncher, "launch", lambda *_args: None)
    keyring = FakeKeyring()
    keyring.error = AppError(ErrorKind.KEYRING, "Could not open the keyring.")
    parts = make_app(keyring=keyring)
    cancelled = []
    parts.app._account.begin_login = lambda _server, open_url, _done: SimpleNamespace(
        cancel=lambda: cancelled.append(True)
    )
    parts.window._login._begin()
    assert parts.window.logging_in
    parts.app.activate()
    parts.app._toggle(StartSource.HOTKEY)
    assert parts.window.logging_in and cancelled == []


def test_expired_login_asks_to_log_in_but_keeps_the_account(make_app):
    parts = make_app(wake_word=True)
    parts.client.server_check = AuthError("401", status=401)
    parts.app._toggle(StartSource.HOTKEY)
    assert parts.window.page == "login"
    assert parts.window._login._server.get_text() == SERVER
    assert config.ERROR_MESSAGES[ErrorKind.AUTH] in parts.window._login._error.get_label()
    assert parts.store.load().has_account and parts.revoked == []


def test_expired_login_found_by_the_cleanup_shows_a_banner(make_app):
    parts = make_app()
    parts.client.fail_auth()
    parts.app._connect_client()  # starts the cleanup
    assert parts.window._banner.get_revealed()
    assert parts.window._banner.get_button_label() == "Log in"
    parts.window._banner.emit("button-clicked")
    assert parts.window.page == "login"
    assert parts.window._login._server.get_text() == SERVER
    assert parts.store.load().has_account


def test_login_page_after_a_refused_login_keeps_the_wake_word_paused(make_app):
    """That page has no microphone indicator."""
    from nc_voice.types import Credentials

    parts = make_app(wake_word=True)
    parts.client.server_check = AuthError("401", status=401)
    parts.app._toggle(StartSource.HOTKEY)
    finish_sounds(parts)
    assert parts.window.page == "login" and parts.wake_word.status is WakeWordStatus.PAUSED
    parts.client.server_check = make_server_check()
    parts.app._logged_in(Credentials(SERVER, "alice@example.com", "new", "alice"))
    assert parts.wake_word.status is WakeWordStatus.LISTENING


def test_login_page_from_the_banner_closes_the_wake_word_microphone(make_app):
    from nc_voice.types import Credentials

    parts = make_app(wake_word=True)
    parts.app._cleanup_refused()
    assert parts.wake_word.status is WakeWordStatus.LISTENING  # this page shows it
    parts.window._banner.emit("button-clicked")
    assert parts.window.page == "login" and parts.wake_word.status is WakeWordStatus.PAUSED
    parts.app._resume_wake_word()  # for example after a sound or the lock screen
    assert parts.wake_word.status is WakeWordStatus.PAUSED
    parts.app._logged_in(Credentials(SERVER, "alice@example.com", "new", "alice"))
    assert parts.wake_word.status is WakeWordStatus.LISTENING


def test_quitting_right_after_logout_forgets_the_account(make_app):
    parts = make_app()
    parts.keyring.clearing = []
    quits = []
    parts.app.quit = lambda: quits.append(True)
    parts.app._logout()
    parts.app._quit()
    assert not parts.store.load().has_account
    assert quits == []  # first the password must leave the keyring
    parts.keyring.clearing.pop()()
    assert quits == [True] and parts.keyring.passwords == {}
    iterate(timeout=0.05)
    assert quits == [True]


def test_quitting_does_not_wait_for_a_keyring_that_hangs(make_app):
    parts = make_app()
    parts.keyring.clearing = []
    quits = []
    parts.app.quit = lambda: quits.append(True)
    parts.app._logout()
    parts.app._quit()
    assert iterate(lambda: quits, 4) and quits == [True]


def test_logout_during_a_conversation(make_app):
    parts = make_app(wake_word=True)
    parts.app._toggle(StartSource.HOTKEY)
    parts.app._logout()
    finish_sounds(parts)
    assert not parts.audio.mic_open and not parts.app._controller.active
    assert parts.wake_word.status is WakeWordStatus.PAUSED
    assert parts.window.page == "login"
    assert parts.revoked == ["alice@example.com"] and parts.keyring.passwords == {}
    settings = parts.store.load()
    assert not settings.has_account
    assert settings.wake_word_enabled  # F7: the saved switch does not change


# ---- wake word -------------------------------------------------------------
def test_wake_word_is_off_by_default(make_app):
    assert make_app().wake_word.opened == 0


def test_wake_word_never_listens_without_an_account(make_app):
    parts = make_app(account=False, wake_word=True)
    parts.wake_word.on_detected()
    assert parts.wake_word.opened == 0 and not parts.app._controller.active


def test_login_resumes_the_wake_word(make_app):
    from nc_voice.types import Credentials

    parts = make_app(wake_word=True)
    parts.app._logout()
    assert parts.wake_word.status is WakeWordStatus.PAUSED
    parts.app._logged_in(Credentials(SERVER, "alice@example.com", "new", "alice"))
    assert parts.wake_word.status is WakeWordStatus.LISTENING


def test_wake_word_and_recording_never_share_the_microphone(make_app):
    parts = make_app(wake_word=True)
    assert parts.wake_word.status is WakeWordStatus.LISTENING
    parts.wake_word.on_detected()
    assert parts.audio.earcons == [Earcon.AWAKE]  # "you can speak now", with both microphones closed
    assert not parts.audio.mic_open and parts.wake_word.status is WakeWordStatus.PAUSED
    finish_sounds(parts)
    assert parts.audio.mic_open and parts.wake_word.status is WakeWordStatus.PAUSED
    parts.escape()
    assert parts.wake_word.status is WakeWordStatus.PAUSED  # the goodbye sound still plays
    finish_sounds(parts)
    assert parts.wake_word.status is WakeWordStatus.LISTENING


def test_new_conversation_during_the_goodbye_sound_keeps_the_wake_word_paused(make_app):
    parts = make_app(wake_word=True)
    parts.wake_word.on_detected()
    parts.escape()
    parts.app._toggle(StartSource.HOTKEY)
    finish_sounds(parts)
    assert parts.audio.mic_open and parts.wake_word.status is WakeWordStatus.PAUSED


def test_hidden_wake_word_listening_is_announced_without_a_tray(make_app):
    parts = make_app(wake_word=True)
    assert not parts.window.get_visible()
    assert list(parts.notifications) == ["wake-word"]
    parts.app.activate()
    assert parts.notifications == {}
    parts.window.close()
    assert list(parts.notifications) == ["wake-word"]
    parts.app._quit()
    assert parts.notifications == {}


def test_no_notification_when_the_microphone_is_off(make_app):
    parts = make_app()
    parts.app.activate()
    parts.window.close()
    assert parts.notifications == {}


# ---- lock screen -------------------------------------------------------------
def lock_screen(parts, locked: bool) -> None:
    """The signal of GNOME Shell on the session bus."""
    from gi.repository import Gio, GLib

    bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
    bus.emit_signal(None, "/org/gnome/ScreenSaver", "org.gnome.ScreenSaver", "ActiveChanged",
                    GLib.Variant("(b)", (locked,)))
    bus.flush_sync(None)
    iterate(timeout=0.2)


@pytest.mark.dbus
def test_locked_screen_closes_the_microphone(make_app):
    parts = make_app(wake_word=True)
    parts.wake_word.on_detected()
    finish_sounds(parts)
    assert parts.audio.mic_open
    lock_screen(parts, True)
    finish_sounds(parts)
    assert not parts.audio.mic_open and parts.wake_word.status is WakeWordStatus.PAUSED

    # Nothing opens it again while the screen is locked.
    parts.wake_word.on_detected()
    parts.app._toggle(StartSource.COMMAND_LINE)
    parts.app._use_account(parts.app._credentials)
    finish_sounds(parts)
    assert not parts.audio.mic_open and parts.wake_word.status is WakeWordStatus.PAUSED

    lock_screen(parts, False)
    assert parts.wake_word.status is WakeWordStatus.LISTENING


@pytest.mark.dbus
def test_unlocking_does_not_switch_the_wake_word_on(make_app):
    parts = make_app()
    lock_screen(parts, True)
    lock_screen(parts, False)
    assert parts.wake_word.opened == 0


@pytest.mark.dbus
def test_app_started_behind_the_lock_screen(make_app):
    """GetActive tells the state at start."""
    from gi.repository import Gio, GLib

    interface = Gio.DBusNodeInfo.new_for_xml(
        "<node><interface name='org.gnome.ScreenSaver'><method name='GetActive'>"
        "<arg type='b' direction='out'/></method></interface></node>"
    ).interfaces[0]
    bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
    exported = bus.register_object(
        "/org/gnome/ScreenSaver", interface,
        lambda *args: args[-1].return_value(GLib.Variant("(b)", (True,))), None, None,
    )
    ready = []
    name = Gio.bus_own_name_on_connection(
        bus, "org.gnome.ScreenSaver", Gio.BusNameOwnerFlags.NONE, lambda *_args: ready.append(True), None
    )
    try:
        assert iterate(lambda: ready)
        parts = make_app(wake_word=True)
        assert iterate(lambda: parts.wake_word.status is WakeWordStatus.PAUSED)
        parts.app._toggle(StartSource.COMMAND_LINE)
        assert not parts.audio.mic_open
    finally:
        Gio.bus_unown_name(name)
        bus.unregister_object(exported)


@pytest.mark.parametrize("cookie", [7, 0])  # 0: the desktop does not support it
def test_screen_stays_on_only_during_a_conversation(make_app, monkeypatch, cookie):
    """GNOME reports a screen that turns off by itself like a lock."""
    from gi.repository import Gtk

    from nc_voice.app import NCVoiceApp

    parts, calls = make_app(wake_word=True), []
    monkeypatch.setattr(NCVoiceApp, "inhibit",
                        lambda _app, window, flags, _reason: calls.append((window, flags)) or cookie)
    monkeypatch.setattr(NCVoiceApp, "uninhibit", lambda _app, number: calls.append(number))
    keep_on = (parts.window, Gtk.ApplicationInhibitFlags.IDLE)
    released = [cookie] if cookie else []
    parts.app._toggle(StartSource.HOTKEY)
    assert calls == [keep_on]
    parts.audio.finish_recording()
    finish_sounds(parts)
    assert calls == [keep_on]
    parts.escape()
    assert calls == [keep_on, *released]
    finish_sounds(parts)
    parts.app._toggle(StartSource.HOTKEY)
    parts.app._quit()
    assert calls == [keep_on, *released] * 2


# ---- mute ----------------------------------------------------------------------
def test_mute_closes_the_microphone_and_the_conversation_waits(make_app):
    from test_window import button, shown_texts

    parts = make_app()
    parts.app._toggle(StartSource.HOTKEY)
    parts.action("mute")
    assert not parts.audio.mic_open and parts.app._controller.active
    assert parts.window.get_title() == "NC Voice – Muted"
    assert "Microphone muted" in shown_texts(parts.window)
    parts.scheduler.advance(10 * 60_000)
    assert parts.app._controller.active and not parts.audio.mic_open
    assert parts.window._mute_button.get_active()
    button(parts.window, "Unmute").emit("clicked")
    assert parts.audio.mic_open and "(microphone on)" in parts.window.get_title()
    assert not parts.window._mute_button.get_active()
    parts.window._mute_button.emit("clicked")
    assert not parts.audio.mic_open


def test_mute_pauses_the_wake_word_until_unmuted(make_app):
    parts = make_app(wake_word=True)
    opened = parts.wake_word.opened
    parts.action("mute")
    assert parts.wake_word.status is WakeWordStatus.PAUSED
    parts.wake_word.on_detected()  # heard just before
    assert not parts.app._controller.active
    # Nothing else opens it again.
    lock_screen(parts, True)
    lock_screen(parts, False)
    parts.app._enable_wake_word()
    parts.app._toggle(StartSource.HOTKEY)
    assert parts.window.get_title() == "NC Voice – Muted"
    parts.escape()
    finish_sounds(parts)
    assert parts.wake_word.opened == opened and not any(c[0] == "start_recording" for c in parts.audio.calls)
    parts.action("mute")
    assert parts.wake_word.status is WakeWordStatus.LISTENING


def test_unmute_does_not_switch_the_wake_word_on(make_app):
    parts = make_app()
    parts.action("mute")
    parts.action("mute")
    assert parts.wake_word.status is WakeWordStatus.OFF


def test_unmuting_behind_the_lock_screen_opens_nothing(make_app):
    parts = make_app(wake_word=True)
    parts.action("mute")
    lock_screen(parts, True)
    opened = parts.wake_word.opened
    parts.action("mute")
    assert parts.wake_word.opened == opened
    lock_screen(parts, False)
    assert parts.wake_word.status is WakeWordStatus.LISTENING


def test_mute_command_does_not_open_the_window(make_app):
    from gi.repository import GLib

    parts = make_app(wake_word=True)
    options = GLib.VariantDict.new(None)
    options.insert_value("toggle-mute", GLib.Variant("b", True))
    parts.app.do_command_line(SimpleNamespace(get_options_dict=lambda: options))
    assert parts.app._muted and not parts.window.get_visible()
    assert parts.app.do_handle_local_options(options) == 0  # this name is not on the bus: not running


def test_held_mute_shortcut_never_ends_with_an_open_microphone(make_app, monkeypatch):
    from nc_voice import app as app_module

    parts, now = make_app(), [100.0]
    monkeypatch.setattr(app_module, "time", SimpleNamespace(monotonic=lambda: now[0]))

    def press(after):
        now[0] += after
        parts.app._mute_command()
        return parts.app._muted

    assert [press(gap) for gap in (0, 0.5, 0.03, 0.03, 0.9)] == [True] * 5
    assert press(1.5) is False
    assert press(0.3) is True  # a mute is never ignored


def test_mute_is_announced_without_a_tray(make_app):
    parts = make_app()
    parts.action("mute")
    assert "wake-word" in parts.notifications
    parts.action("mute")
    assert "wake-word" not in parts.notifications


def test_screen_may_turn_off_while_a_conversation_waits_for_unmute(make_app, monkeypatch):
    from nc_voice.app import NCVoiceApp

    parts, calls = make_app(), []
    monkeypatch.setattr(NCVoiceApp, "inhibit", lambda *_args: calls.append("on") or 7)
    monkeypatch.setattr(NCVoiceApp, "uninhibit", lambda *_args: calls.append("off"))
    parts.app._toggle(StartSource.HOTKEY)
    parts.action("mute")
    assert calls == ["on", "off"]
    parts.action("mute")
    assert calls == ["on", "off", "on"]
    parts.escape()
    assert calls == ["on", "off", "on", "off"]


# ---- confirmation behind another window ----------------------------------------
def test_confirmation_is_announced_when_the_window_is_not_in_front(make_app, monkeypatch):
    action = PendingAction("Send Talk message", None, {"message": "secret"}, {})
    parts = make_app()
    parts.client.voice_turns.extend([make_turn_result(pending_actions=(action,))] * 2)
    active = [False]
    monkeypatch.setattr(parts.window, "is_active", lambda: active[0])
    parts.app._toggle(StartSource.HOTKEY)
    parts.audio.finish_recording()
    assert list(parts.notifications) == ["confirm"]
    parts.escape()
    assert parts.notifications == {}

    active[0] = True
    finish_sounds(parts)
    parts.app._toggle(StartSource.HOTKEY)
    parts.audio.finish_recording()
    assert "Confirm" in parts.window.get_title() and parts.notifications == {}


# ---- settings dialog -------------------------------------------------------
def open_settings(parts):
    parts.action("preferences")
    iterate(timeout=0.2)
    assert parts.window.get_visible_dialog() is parts.app._preferences
    return parts.app._preferences


def test_settings_switch_the_wake_word(make_app):
    parts = make_app()
    dialog = open_settings(parts)
    assert not dialog._wake_word_row.get_active()
    dialog._wake_word_row.set_active(True)
    assert parts.wake_word.status is WakeWordStatus.LISTENING
    assert parts.store.load().wake_word_enabled
    dialog._wake_word_row.set_active(False)
    assert parts.wake_word.status is WakeWordStatus.OFF
    assert not parts.store.load().wake_word_enabled


def test_settings_say_that_the_computer_is_not_supported(make_app):
    parts = make_app()
    parts.wake_word.vosk = parts.wake_word.supported = False
    dialog = open_settings(parts)
    dialog._wake_word_row.set_active(True)
    assert not dialog._wake_word_row.get_active()
    assert "not supported" in dialog._wake_word_row.get_subtitle()
    assert parts.window.get_visible_dialog() is dialog  # no question
    assert not parts.store.load().wake_word_enabled


def answer(question, label):
    """Click a button of an Adw.AlertDialog."""
    from gi.repository import Gtk

    def buttons(widget):
        child = widget.get_first_child()
        while child is not None:
            if isinstance(child, Gtk.Button) and child.get_label() == label:
                yield child
            yield from buttons(child)
            child = child.get_next_sibling()

    next(buttons(question)).emit("clicked")
    iterate(timeout=0.4)  # until the question is gone


def ask_for_download(parts, *, vosk=False):
    parts.wake_word.vosk, parts.wake_word.model = vosk, False
    dialog = open_settings(parts)
    dialog._wake_word_row.set_active(True)
    iterate(timeout=0.6)  # a dialog that is closed before it has drawn a few frames stays open
    question = parts.window.get_visible_dialog()
    assert parts.wake_word.running is None  # nothing before the user agrees
    return dialog, question


def test_one_question_and_one_progress_bar_for_everything(make_app):
    parts = make_app()
    dialog, question = ask_for_download(parts)
    for text in ("speech engine and a speech model", "49 MB", "files.pythonhosted.org and alphacephei.com",
                 "stays on this device"):
        assert text in question.get_body()
    answer(question, "Download")
    assert dialog._progress_row.get_visible() and dialog._cancel_button.get_sensitive()
    assert not parts.store.load().wake_word_enabled  # quitting now leaves the switch off
    parts.wake_word.running.progress(0.5)
    assert dialog._progress.get_fraction() == 0.5
    parts.wake_word.finish_download()
    assert parts.wake_word.status is WakeWordStatus.LISTENING
    assert parts.store.load().wake_word_enabled and dialog._wake_word_row.get_active()
    assert not dialog._progress_row.get_visible()


def test_question_names_only_what_is_missing(make_app):
    _dialog, question = ask_for_download(make_app(), vosk=True)
    body = question.get_body()
    assert "speech model" in body and "41 MB" in body and "alphacephei.com" in body
    assert "engine" not in body and "pythonhosted" not in body


def test_declined_cancelled_or_failed_download_leaves_the_switch_off(make_app):
    parts = make_app()
    dialog, question = ask_for_download(parts)
    answer(question, "Cancel")
    assert parts.wake_word.running is None and not dialog._wake_word_row.get_active()

    dialog, question = ask_for_download(parts)
    answer(question, "Download")
    dialog._cancel_button.emit("clicked")
    assert not dialog._wake_word_row.get_active() and dialog._wake_word_row.get_sensitive()
    assert dialog._wake_word_row.get_subtitle() == "The download was cancelled."
    assert not dialog._progress_row.get_visible()

    dialog, question = ask_for_download(parts)
    answer(question, "Download")
    parts.wake_word.finish_download(AppError(ErrorKind.NETWORK, "The download failed."))
    assert not dialog._wake_word_row.get_active()
    assert dialog._wake_word_row.get_subtitle() == "The download failed."
    assert not parts.store.load().wake_word_enabled


def start_download(parts, *, keep_open=True):
    dialog, question = ask_for_download(parts)
    answer(question, "Download")
    if not keep_open:
        dialog.close()
        assert iterate(lambda: parts.window.get_visible_dialog() is None and not dialog.get_mapped())
    return dialog


def test_download_that_fails_while_settings_are_closed_is_reported(make_app):
    parts = make_app()
    dialog = start_download(parts, keep_open=False)
    parts.wake_word.finish_download(AppError(ErrorKind.NETWORK, "The download failed."))
    assert list(parts.notifications) == ["wake-word-off"]
    assert open_settings(parts) is dialog and parts.notifications == {}
    assert not dialog._wake_word_row.get_active()
    assert dialog._wake_word_row.get_subtitle() == "The download failed."  # still there

    dialog._wake_word_row.set_active(True)  # a new try starts without the old message
    iterate(timeout=0.6)
    answer(parts.window.get_visible_dialog(), "Cancel")
    assert dialog._wake_word_row.get_subtitle().startswith("Off.")


def test_download_error_is_not_reported_twice_or_at_quit(make_app):
    parts = make_app()
    start_download(parts)
    parts.wake_word.finish_download(AppError(ErrorKind.NETWORK, "The download failed."))
    assert parts.notifications == {}  # the open Settings show it
    start_download(parts, keep_open=False)
    parts.app._quit()
    assert parts.notifications == {}


@pytest.mark.parametrize("end", ["cancel", "failure", "success"])
def test_focus_and_screen_reader_follow_the_end_of_a_download(make_app, monkeypatch, end):
    from nc_voice.ui import a11y

    said = []
    parts = make_app()
    dialog = start_download(parts)
    row, cancel = dialog._wake_word_row, dialog._cancel_button
    assert iterate(cancel.is_focus)
    monkeypatch.setattr(a11y, "announce", lambda _widget, text, _priority: said.append(text))
    if end == "cancel":
        cancel.emit("clicked")
    else:
        parts.wake_word.finish_download(AppError(ErrorKind.NETWORK, "It failed.") if end == "failure" else None)
    iterate(timeout=0.1)
    focus = parts.window.get_focus()
    assert focus is not None and (focus is row or focus.is_ancestor(row))
    expected = {"cancel": "The download was cancelled.", "failure": "It failed.",
                "success": f"The download is finished. {row.get_subtitle()}"}
    assert said == [expected[end]]


def test_progress_bar_has_a_name_for_screen_readers(make_app):
    from gi.repository import Gtk

    dialog = open_settings(make_app())
    assert Gtk.test_accessible_has_property(dialog._progress, Gtk.AccessibleProperty.LABEL)


def test_switch_goes_off_when_a_part_is_damaged(make_app):
    """The engine loads in the background, so the problem shows only after the switch is on."""
    parts = make_app()
    dialog = open_settings(parts)
    dialog._wake_word_row.set_active(True)
    parts.wake_word.model = False
    parts.wake_word._set(WakeWordStatus.NOT_DOWNLOADED)
    assert not parts.store.load().wake_word_enabled and not dialog._wake_word_row.get_active()
    assert dialog._wake_word_row.get_subtitle() == (
        "The speech model is missing or damaged. Switch this on to download it.")
    assert parts.notifications == {}
    dialog._wake_word_row.set_active(True)  # once is enough to get the question
    iterate(timeout=0.2)
    assert "speech model" in parts.window.get_visible_dialog().get_body()


@pytest.mark.parametrize(("supported", "text"), [
    (True, "speech engine is missing or damaged"), (False, "not supported")])
def test_start_without_a_usable_engine_switches_the_wake_word_off(make_app, monkeypatch, supported, text):
    """For example after an upgrade of Ubuntu with another Python version."""
    real_init = FakeWakeWord.__init__

    def init(self, *args):
        real_init(self, *args)
        self.vosk, self.supported = False, supported

    monkeypatch.setattr(FakeWakeWord, "__init__", init)
    parts = make_app(wake_word=True)
    assert not parts.store.load().wake_word_enabled
    assert list(parts.notifications) == ["wake-word-off"]  # nothing else is visible after a login
    dialog = open_settings(parts)
    assert not dialog._wake_word_row.get_active() and text in dialog._wake_word_row.get_subtitle()
    assert parts.notifications == {}


def test_download_finishing_during_a_conversation_leaves_the_wake_word_paused(make_app):
    parts = make_app()
    _dialog, question = ask_for_download(parts)
    answer(question, "Download")
    parts.app._toggle(StartSource.HOTKEY)
    parts.wake_word.finish_download()
    assert parts.audio.mic_open and parts.wake_word.status is WakeWordStatus.PAUSED
    assert parts.wake_word.opened == 0  # not even for a moment


def test_wake_word_switched_on_during_a_sound_waits_for_its_end(make_app):
    parts = make_app()
    parts.app._toggle(StartSource.HOTKEY)
    parts.escape()  # the goodbye sound plays now
    open_settings(parts)._wake_word_row.set_active(True)
    assert parts.wake_word.opened == 0 and parts.wake_word.status is WakeWordStatus.PAUSED
    finish_sounds(parts)
    assert parts.wake_word.status is WakeWordStatus.LISTENING


def test_logging_in_again_is_not_interrupted_by_a_conversation(make_app, monkeypatch):
    """The old login is still known, but it does not work any more."""
    from gi.repository import Gtk

    monkeypatch.setattr(Gtk.UriLauncher, "launch", lambda *_args: None)
    parts = make_app(wake_word=True)
    parts.client.server_check = AuthError("401", status=401)
    parts.app._toggle(StartSource.HOTKEY)
    parts.app._account.begin_login = lambda *_args: SimpleNamespace(cancel=lambda: None)
    parts.window._login._begin()
    assert parts.window.logging_in
    parts.app._toggle(StartSource.HOTKEY)
    parts.wake_word.on_detected()
    assert parts.window.logging_in and not parts.app._controller.active


def test_settings_cannot_cover_the_microphone_state(make_app):
    parts = make_app()
    open_settings(parts)
    parts.app._toggle(StartSource.HOTKEY)
    assert iterate(lambda: parts.window.get_visible_dialog() is None)
    parts.action("preferences")
    parts.app._show_preferences()  # tray entry
    iterate(timeout=0.1)
    assert parts.window.get_visible_dialog() is None and parts.audio.mic_open


def test_logout_from_settings(make_app):
    parts = make_app()
    dialog = open_settings(parts)
    assert dialog._account_row.get_subtitle() == SERVER
    dialog._logout_button.emit("clicked")
    assert iterate(lambda: parts.window.get_visible_dialog() is None)
    assert parts.window.page == "login"
    dialog = open_settings(parts)
    assert dialog._account_row.get_title() == "Not logged in"
    assert not dialog._wake_word_row.get_sensitive()


def test_certificate_file_is_checked_and_saved(make_app, tmp_path):
    import shutil

    if shutil.which("openssl") is None:
        pytest.skip("needs openssl")
    good, bad = tmp_path / "ca.pem", tmp_path / "bad.pem"
    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-subj", "/CN=test",
         "-keyout", str(tmp_path / "key.pem"), "-out", str(good)],
        check=True, capture_output=True,
    )
    bad.write_text("not a certificate")
    parts = make_app()
    dialog = open_settings(parts)
    dialog._set_ca_file(str(bad))
    assert parts.store.load().ca_file is None
    dialog._set_ca_file(str(good))
    assert parts.store.load().ca_file == str(good)
    dialog._ca_reset_button.emit("clicked")
    assert parts.store.load().ca_file is None


def test_autostart_switch(make_app):
    from nc_voice import autostart

    dialog = open_settings(make_app())
    dialog._autostart_row.set_active(True)
    assert autostart.is_enabled()
    dialog._autostart_row.set_active(False)
    assert not autostart.is_enabled()


def test_unexpected_shortcut_error_is_shown(make_app, monkeypatch):
    from nc_voice import hotkey

    dialog = open_settings(make_app())
    toasts = []
    monkeypatch.setattr(dialog._shortcuts[0], "_on_error", toasts.append)

    def broken(*_args):
        raise RuntimeError("dconf")

    monkeypatch.setattr(hotkey, "install", broken)
    dialog._shortcuts[0].install(config.HOTKEY_DEFAULT)
    assert toasts == ["Could not set up the shortcut."]


# ---- small pure parts ------------------------------------------------------
def test_top_bar_finds_every_icon_directly_in_its_folder(make_app):
    # In a sub-folder, the top bar shows three dots instead of the icon.
    folder = Path(make_app().app._add_icons())
    assert [name for name, _status, _tip in config.TRAY.values() if not (folder / f"{name}.svg").is_file()] == []


def test_tray_state_shows_the_microphone_first():
    from nc_voice.app import tray_state

    for wake_word in WakeWordStatus:
        assert tray_state(Stage.LISTENING, wake_word) is TrayState.MIC_ON
        assert tray_state(Stage.THINKING, wake_word) is TrayState.BUSY
        assert tray_state(Stage.LISTENING, wake_word, True) is TrayState.MIC_ON  # never hide an open one
        for stage in set(Stage) - {Stage.LISTENING}:
            assert tray_state(stage, wake_word, True) is TrayState.MUTED
    for stage in (Stage.IDLE, Stage.ERROR):
        assert tray_state(stage, WakeWordStatus.LISTENING) is TrayState.WAKE_WORD
        assert tray_state(stage, WakeWordStatus.PAUSED) is TrayState.IDLE


def test_launcher_command_is_quoted_for_the_shell(monkeypatch):
    from nc_voice.app import launcher_command

    monkeypatch.setenv("NC_VOICE_LAUNCHER", "/home/a b/nc-voice")
    assert launcher_command() == "'/home/a b/nc-voice'"
    monkeypatch.delenv("NC_VOICE_LAUNCHER")
    monkeypatch.setenv("PATH", "")
    assert launcher_command().endswith(" -m nc_voice")


def test_installed_link_is_used_as_the_command(monkeypatch, tmp_path):
    """The link stays valid when the folder of the app moves; the script's path does not."""
    from nc_voice import app as app_module

    monkeypatch.setenv("HOME", str(tmp_path))
    script, link = tmp_path / "nc-voice", tmp_path / ".local/bin/nc-voice"
    script.write_text("")
    link.parent.mkdir(parents=True)
    monkeypatch.setenv("NC_VOICE_LAUNCHER", str(script))
    link.symlink_to("/somewhere/else")
    assert app_module.launcher_command() == str(script)
    link.unlink()
    link.symlink_to(script)
    assert app_module.launcher_command() == str(link)


def test_start_repairs_the_commands_of_an_old_place(monkeypatch, tmp_path, make_app):
    from nc_voice import autostart, hotkey

    monkeypatch.setenv("HOME", str(tmp_path))
    script, link = tmp_path / "nc-voice", tmp_path / ".local/bin/nc-voice"
    script.write_text("")
    link.parent.mkdir(parents=True)
    monkeypatch.setenv("NC_VOICE_LAUNCHER", str(script))
    commands = []
    monkeypatch.setattr(hotkey, "update_command", lambda command, _shortcut: commands.append(command))
    autostart.set_enabled(True, "/old/place/nc-voice")
    make_app().app._quit()  # not installed: a test copy must not take over
    assert commands == [] and "/old/place/" in autostart._path().read_text()
    link.symlink_to(script)
    make_app()
    assert commands == [f"{link} --toggle", f"{link} --toggle-mute"]
    assert f"Exec={link} --background" in autostart._path().read_text()
