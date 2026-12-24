# SPDX-License-Identifier: AGPL-3.0-or-later
"""The wiring in app.py and the settings dialog: real app and window, fake network and audio."""

from __future__ import annotations

import subprocess
import time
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

    def lookup(self, server, login_name, on_done):
        def answer():
            on_done(None if self.error else self.passwords.get((server, login_name)), self.error)

        self.waiting.append(answer) if self.hold else answer()

    def store(self, server, login_name, app_password, on_done):
        self.passwords[server, login_name] = app_password
        on_done(None)

    def clear(self, server, login_name, on_done):
        self.passwords.pop((server, login_name), None)
        on_done(None)


class FakeWakeWord:
    """WakeWordService without a microphone; ``opened`` counts how often it would open one."""

    def __init__(self, runner, on_detected) -> None:
        self.on_detected = on_detected
        self.status = WakeWordStatus.OFF
        self.vosk = self.model = True
        self.opened = 0
        self.download = None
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
            return self._set(WakeWordStatus.NO_VOSK)
        if not self.model:
            return self._set(WakeWordStatus.NO_MODEL)
        return self._set(WakeWordStatus.PAUSED if paused else WakeWordStatus.LISTENING)

    def download_model(self, on_progress, on_done):
        self.download = SimpleNamespace(progress=on_progress, done=on_done)
        self._set(WakeWordStatus.DOWNLOADING)

    def disable(self):
        self._set(WakeWordStatus.OFF)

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

    def make(*, account: bool = True, wake_word: bool = False, keyring: FakeKeyring | None = None):
        parts = SimpleNamespace(
            audio=FakeAudioBackend(), client=Client(), scheduler=FakeScheduler(),
            keyring=keyring or FakeKeyring(), store=SettingsStore(), revoked=[], notifications={},
        )
        user = ("alice@example.com", "alice") if account else (None, None)
        parts.store.save(Settings(
            server=SERVER if account else None, login_name=user[0], user_id=user[1],
            wake_word_enabled=wake_word,
        ))
        monkeypatch.setattr(app_module, "Keyring", lambda: parts.keyring)
        monkeypatch.setattr(app_module, "GstAudioBackend", lambda: parts.audio)
        monkeypatch.setattr(app_module, "Worker", Runner)
        monkeypatch.setattr(app_module, "GLibScheduler", lambda: parts.scheduler)
        monkeypatch.setattr(app_module, "WakeWordService", FakeWakeWord)
        monkeypatch.setattr(app_module, "NCClient", lambda creds, ca_file=None: parts.client)
        monkeypatch.setattr(app_module.hotkey, "current", lambda: None)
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


def test_settings_explain_a_missing_vosk(make_app):
    parts = make_app()
    parts.wake_word.vosk = False
    dialog = open_settings(parts)
    dialog._wake_word_row.set_active(True)
    assert not dialog._wake_word_row.get_active()
    assert "scripts/install-wakeword.sh" in dialog._wake_word_row.get_subtitle()
    assert not parts.store.load().wake_word_enabled


def ask_for_model(parts):
    parts.wake_word.model = False
    dialog = open_settings(parts)
    dialog._wake_word_row.set_active(True)
    iterate(timeout=0.2)
    question = parts.window.get_visible_dialog()
    assert "alphacephei.com" in question.get_body() and "40 MB" in question.get_body()
    assert parts.wake_word.download is None  # nothing before the user agrees
    return dialog, question


def test_model_is_downloaded_only_with_consent(make_app):
    parts = make_app()
    dialog, question = ask_for_model(parts)
    question.emit("response", "download")
    assert dialog._progress_row.get_visible()
    parts.wake_word.download.progress(0.5)
    assert dialog._progress.get_fraction() == 0.5
    parts.wake_word.model = True
    parts.wake_word.download.done(None)
    assert parts.wake_word.status is WakeWordStatus.LISTENING
    assert parts.store.load().wake_word_enabled and dialog._wake_word_row.get_active()
    assert not dialog._progress_row.get_visible()


def test_declined_or_failed_download_leaves_the_switch_off(make_app):
    parts = make_app()
    dialog, question = ask_for_model(parts)
    question.emit("response", "cancel")
    assert parts.wake_word.download is None and not dialog._wake_word_row.get_active()
    question.force_close()
    dialog, question = ask_for_model(parts)
    question.emit("response", "download")
    parts.wake_word.download.done(AppError(ErrorKind.NETWORK, "Cannot reach the server."))
    assert not dialog._wake_word_row.get_active()
    assert "Cannot reach the server." in dialog._wake_word_row.get_subtitle()
    assert not parts.store.load().wake_word_enabled


def test_download_finishing_during_a_conversation_leaves_the_wake_word_paused(make_app):
    parts = make_app()
    _dialog, question = ask_for_model(parts)
    question.emit("response", "download")
    parts.app._toggle(StartSource.HOTKEY)
    parts.wake_word.model = True
    parts.wake_word.download.done(None)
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


# ---- small pure parts ------------------------------------------------------
def test_tray_state_shows_the_microphone_first():
    from nc_voice.app import tray_state

    for wake_word in WakeWordStatus:
        assert tray_state(Stage.LISTENING, wake_word) is TrayState.MIC_ON
        assert tray_state(Stage.THINKING, wake_word) is TrayState.BUSY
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
