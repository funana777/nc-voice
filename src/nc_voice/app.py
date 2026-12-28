# SPDX-License-Identifier: AGPL-3.0-or-later
"""The application: builds every part, connects them, and handles the command line."""

from __future__ import annotations

import logging
import os
import shlex
import shutil
import signal
import sys
import threading
import time
from pathlib import Path
from typing import Callable

import gi

gi.require_version("Gdk", "4.0")
gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gio, GLib, Gtk  # noqa: E402

from . import __version__, autostart, config, hotkey  # noqa: E402
from .account import AccountManager, Keyring  # noqa: E402
from .api import NCClient  # noqa: E402
from .audio import GstAudioBackend  # noqa: E402
from .cleanup import CleanupService, Ledger  # noqa: E402
from .controller import Controller  # noqa: E402
from .conversation import Conversation  # noqa: E402
from .phrases import PhraseCache  # noqa: E402
from .screenlock import ScreenLock  # noqa: E402
from .settings import SettingsStore  # noqa: E402
from .tray import TrayIcon, TrayMenuItem  # noqa: E402
from .types import (  # noqa: E402
    AppError,
    ConfirmChoice,
    ConversationObserver,
    Credentials,
    EndReason,
    ErrorKind,
    PendingAction,
    Stage,
    Start,
    StartSource,
    Stop,
    StopSource,
    Toggle,
    TrayState,
    WakeWordStatus,
)
from .ui.a11y import screen_reader_on  # noqa: E402
from .ui.preferences import PreferencesDeps, PreferencesDialog, wake_word_text  # noqa: E402
from .ui.window import ConversationWindow  # noqa: E402
from .wakeword import WakeWordService  # noqa: E402
from .worker import GLibScheduler, Worker  # noqa: E402

log = logging.getLogger(__name__)

_ITEM_TOGGLE = 1
_ITEM_MUTE = 6
_NOTIFICATION_ID = "wake-word"
_CONFIRM_NOTIFICATION_ID = "confirm"
_WAKE_WORD_OFF_NOTIFICATION_ID = "wake-word-off"
_EXIT_GRACE_S = 2.0
_KEYRING_GRACE_MS = 2_000
# A stopped conversation job can wait up to two minutes for a slow upload. With this many
# threads, stopping and starting again does not have to wait for it.
_CONVERSATION_THREADS = 16


def _installed_launcher(launcher: str) -> str | None:
    """The link that install.sh makes, if it starts this copy of the app. It stays the
    same when the folder of the app is moved."""
    link = Path.home() / ".local" / "bin" / "nc-voice"
    try:
        return str(link) if os.path.samefile(link, launcher) else None
    except OSError:
        return None


def launcher_command() -> str:
    """The shell-quoted command that starts NC Voice from outside (shortcut, autostart)."""
    launcher = os.environ.get("NC_VOICE_LAUNCHER") or shutil.which("nc-voice")
    if launcher:
        launcher = _installed_launcher(launcher) or launcher
        return shlex.quote(os.path.abspath(launcher))
    return f"{shlex.quote(sys.executable)} -m nc_voice"


def _update_installed_commands() -> None:
    """Repair our shortcut and autostart entry if they start the app from an old place."""
    launcher = os.environ.get("NC_VOICE_LAUNCHER")
    if not launcher or _installed_launcher(launcher) is None:
        return  # started from a checkout that is not installed
    command = launcher_command()
    try:
        for shortcut in (hotkey.TOGGLE, hotkey.MUTE):
            hotkey.update_command(f"{command} {shortcut.option}", shortcut)
        autostart.update_command(command)
    except Exception:
        log.exception("Could not check the shortcut and the autostart entry")


def tray_state(stage: Stage, wake_word: WakeWordStatus, muted: bool = False) -> TrayState:
    """What the tray shows. An open microphone always wins."""
    if stage is Stage.LISTENING:
        return TrayState.MIC_ON
    if muted:
        return TrayState.MUTED
    if stage not in (Stage.IDLE, Stage.ERROR):
        return TrayState.BUSY
    if wake_word is WakeWordStatus.LISTENING:
        return TrayState.WAKE_WORD
    return TrayState.IDLE


class _AppObserver(ConversationObserver):
    """Keeps wake word, tray and window in step with the conversation."""

    def __init__(self, app: NCVoiceApp) -> None:
        self._app = app

    def conversation_started(self, source: StartSource) -> None:
        self._app._conversation_started()

    def stage_changed(self, stage: Stage, speech_detected: bool) -> None:
        self._app._stage_changed(stage)

    def confirmation_requested(self, prompt: str, actions: tuple[PendingAction, ...]) -> None:
        self._app._confirmation_requested()

    def confirmation_hidden(self) -> None:
        self._app.withdraw_notification(_CONFIRM_NOTIFICATION_ID)

    def conversation_ended(self, reason: EndReason, error: AppError | None) -> None:
        self._app._conversation_ended(error)


class NCVoiceApp(Adw.Application):
    """Single instance: ``nc-voice --toggle`` reaches the running app over D-Bus."""

    __gtype_name__ = "NCVoiceApp"

    def __init__(self) -> None:
        super().__init__(
            application_id=config.APP_ID, flags=Gio.ApplicationFlags.HANDLES_COMMAND_LINE
        )
        for name, description in (
            ("toggle", "Start or stop a conversation"),
            ("toggle-mute", "Mute or unmute the microphone of the running app"),
            ("background", "Start without showing the window"),
            ("version", "Print the version and exit"),
            ("debug", "Write more details to the log"),
        ):
            self.add_main_option(
                name, 0, GLib.OptionFlags.NONE, GLib.OptionArg.NONE, description, None
            )
        self._credentials: Credentials | None = None
        self._client: NCClient | None = None  # of these credentials
        self._account_busy = False  # loading the account or logging out
        self._load_error: AppError | None = None
        self._pending_toggle: StartSource | None = None
        self._stage = Stage.IDLE
        self._preferences: PreferencesDialog | None = None
        self._tray: TrayIcon | None = None
        self._quitting = False
        self._quit_timer = 0
        self._screen_lock: ScreenLock | None = None
        self._locked = False  # the GNOME screen lock is on
        self._muted = False  # by the user, until they unmute or quit
        self._mute_command_at = -config.MUTE_REPEAT_S  # time.monotonic()
        self._login_refused = False  # the window asks for a new login, but the account is kept
        self._keep_screen_on = False  # during a conversation
        self._idle_inhibitor = 0  # 0 also if the desktop does not support it

    # ---- GApplication ------------------------------------------------------
    def do_handle_local_options(self, options: GLib.VariantDict) -> int:
        if options.contains("version"):
            print(f"nc-voice {__version__}")
            return 0
        if options.contains("debug"):
            logging.getLogger("nc_voice").setLevel(logging.DEBUG)
        if options.contains("toggle-mute") and not self._is_running():
            print("NC Voice is not running.")  # nothing to mute: do not start it for that
            return 0
        return -1

    def _is_running(self) -> bool:
        try:
            reply = Gio.bus_get_sync(Gio.BusType.SESSION).call_sync(
                "org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus", "NameHasOwner",
                GLib.Variant("(s)", (self.get_application_id(),)), GLib.VariantType("(b)"),
                Gio.DBusCallFlags.NONE, -1, None,
            )
        except GLib.Error:
            return False
        return reply.unpack()[0]

    def do_startup(self) -> None:
        Adw.Application.do_startup(self)
        self.hold()  # stay ready for the shortcut without a window
        for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, number, self._quit_on_signal)
        icons = self._add_icons()

        self._worker = Worker()
        self._conversation_worker = Worker(max_workers=_CONVERSATION_THREADS)
        scheduler = GLibScheduler()
        self._settings = SettingsStore()
        self._account = AccountManager(self._settings, Keyring(), self._worker)
        ledger = Ledger()
        self._cleanup = CleanupService(ledger, self._worker, scheduler)
        # One thread of its own: jobs that wait for a slow server never delay the other work,
        # above all removing the app password at logout.
        self._phrase_worker = Worker(max_workers=1)
        self._phrases = PhraseCache(self._phrase_worker)
        self._controller = Controller(
            audio=GstAudioBackend(), runner=self._conversation_worker, scheduler=scheduler,
            ledger=ledger, machine=Conversation(), listening_cue=screen_reader_on,
            phrases=self._phrases,
        )
        self._wake_word = WakeWordService(self._worker, self._wake_word_heard)
        self._window = ConversationWindow(
            self,
            account=self._account,
            on_logged_in=self._logged_in,
            on_confirm=lambda yes: self._controller.handle(ConfirmChoice(yes)),
            on_start=lambda: self._controller.handle(Start(StartSource.WINDOW)),
            on_stop=lambda source: self._controller.handle(Stop(source)),
            on_log_in=self._log_in_again,
        )
        self._window.connect("notify::visible", lambda *_args: self._update_notification())
        self._shortcut_changed()
        # The app goes first: it pauses the wake word before anything else happens.
        self._controller.add_observer(_AppObserver(self))
        self._controller.add_observer(self._window)
        self._wake_word.connect_status(self._wake_word_status_changed)
        self._add_actions()
        self._start_tray(icons)
        _update_installed_commands()
        self._watch_screen_lock()
        self._load_account()

    def do_command_line(self, command_line: Gio.ApplicationCommandLine) -> int:
        options = command_line.get_options_dict()
        if options.contains("debug"):
            logging.getLogger("nc_voice").setLevel(logging.DEBUG)
        if options.contains("toggle"):
            self._toggle(StartSource.HOTKEY)
        elif options.contains("toggle-mute"):
            self._mute_command()
        elif not options.contains("background"):
            self.activate()
        return 0

    def do_activate(self) -> None:
        if self._load_error is not None:
            self._load_account()  # the keyring may be unlocked by now
        self._window.present()
        if os.environ.get("NC_VOICE_SMOKE") == "1":
            GLib.timeout_add(1000, self._smoke_done)

    def _smoke_done(self) -> bool:
        log.info("SMOKE OK")
        self._quit()
        return GLib.SOURCE_REMOVE

    # ---- start-up ----------------------------------------------------------
    def _add_icons(self) -> str | None:
        Gtk.Window.set_default_icon_name(config.APP_ID)
        data_dir = config.data_dir()
        icons = data_dir / "icons" if data_dir else None
        if icons is None or not icons.is_dir():
            return None
        Gtk.IconTheme.get_for_display(Gdk.Display.get_default()).add_search_path(str(icons))
        # The top bar finds icons only directly in the folder it gets: ours is no complete
        # icon theme (no index.theme).
        return str(icons / "hicolor/symbolic/apps")

    def _add_actions(self) -> None:
        for name, callback in (
            ("toggle", lambda: self._toggle(StartSource.COMMAND_LINE)),
            ("show", self.activate),
            ("preferences", self._show_preferences),
            ("quit", self._quit),
        ):
            action = Gio.SimpleAction.new(name, None)
            action.connect("activate", lambda _action, _value, run=callback: run())
            self.add_action(action)
        self._mute_action = Gio.SimpleAction.new_stateful("mute", None, GLib.Variant("b", False))
        self._mute_action.connect("activate", lambda *_args: self._toggle_mute())
        self.add_action(self._mute_action)
        self.set_accels_for_action("app.mute", ["<Control>m"])
        self.set_accels_for_action("win.stop", ["Escape"])
        self.set_accels_for_action("win.confirm", ["Return", "KP_Enter"])
        self.set_accels_for_action("app.preferences", ["<Control>comma"])
        self.set_accels_for_action("app.quit", ["<Control>q"])

    def _start_tray(self, icons: str | None) -> None:
        connection = self.get_dbus_connection()
        if connection is None:
            return
        self._tray = TrayIcon(
            connection,
            icon_theme_path=icons,
            items=[
                TrayMenuItem(_ITEM_TOGGLE, "Start conversation", self._from_tray(self._tray_toggle)),
                TrayMenuItem(_ITEM_MUTE, "Mute microphone", self._toggle_mute),
                TrayMenuItem(2, "Show window", self._from_tray(self.activate)),
                TrayMenuItem(3, "", None, separator=True),
                TrayMenuItem(4, "Settings", self._from_tray(self._show_preferences)),
                TrayMenuItem(5, "Quit", self._quit),
            ],
            on_activate=self._tray_activated,
            on_registered_changed=lambda _registered: self._update_notification(),
        )
        self._tray.start()

    def _watch_screen_lock(self) -> None:
        connection = self.get_dbus_connection()
        if connection is not None:
            self._screen_lock = ScreenLock(connection, self._screen_lock_changed)
            self._screen_lock.start()

    def _screen_lock_changed(self, locked: bool) -> None:
        """Behind the lock screen nobody sees the indicators, and anybody could talk to
        the Assistant. So the microphone stays closed until the user is back."""
        if self._quitting:
            return
        self._locked = locked
        if locked:
            self._controller.handle(Stop(StopSource.SCREEN_LOCK))
            self._wake_word.pause()
        else:
            self._controller.when_quiet(self._resume_wake_word)

    # ---- account -----------------------------------------------------------
    def _load_account(self) -> None:
        if self._account_busy or self._window.logging_in:
            return
        self._account_busy = True
        self._load_error = None
        self._window.show_busy("Opening your account…")
        self._account.load(self._account_loaded)

    def _account_loaded(self, credentials: Credentials | None, error: AppError | None) -> None:
        if self._quitting:
            return
        self._account_busy = False
        if credentials is not None:
            self._use_account(credentials)
        else:
            self._load_error = error
            self._window.show_login(self._settings.load().server, error)
        source, self._pending_toggle = self._pending_toggle, None
        if source is not None:
            self._toggle(source)

    def _logged_in(self, credentials: Credentials) -> None:
        self._load_error = None
        self._use_account(credentials)
        self._window.present()

    def _use_account(self, credentials: Credentials) -> None:
        self._credentials = credentials
        self._login_refused = False
        self._window.set_login_server(credentials.server)
        self._connect_client()
        self._window.show_conversation()
        if self._preferences is not None:
            self._preferences.refresh()
        if self._settings.load().wake_word_enabled:
            self._enable_wake_word()

    def _connect_client(self) -> None:
        """Use the current account and certificate file for everything from now on."""
        credentials = self._credentials
        if credentials is None:
            return
        client = self._client = NCClient(credentials, ca_file=self._settings.load().ca_file)
        account = {"server": credentials.server, "user_id": credentials.user_id}
        self._controller.set_backend(client, **account)
        self._cleanup.stop()
        self._cleanup.start(client, **account, on_auth_error=self._cleanup_refused)
        self._update_phrases()

    def _update_phrases(self) -> None:
        """Fetch the phrases in the background, or delete them if the switch is off."""
        credentials = self._credentials
        if credentials is not None and self._client is not None and self._settings.load().say_phrases:
            self._phrases.start(self._client, credentials.server, credentials.user_id)
        else:
            self._phrases.forget()

    def _cleanup_refused(self) -> None:
        """The server refused the login in the background: say so, but do not log out."""
        if self._credentials is not None and not self._controller.active:
            self._window.error(AppError(ErrorKind.AUTH, config.ERROR_MESSAGES[ErrorKind.AUTH]))

    def _log_in_again(self) -> None:
        """The "Log in" button of the banner. The login page has no microphone indicator."""
        self._login_refused = True
        self._wake_word.pause()
        self._window.show_login()

    def _logout(self) -> None:
        credentials = self._credentials
        if credentials is None or self._account_busy:
            return
        self._credentials = None  # before anything that could resume the wake word
        self._account_busy = True
        self._wake_word.pause()
        self._controller.set_backend(None)
        self._client = None
        self._update_phrases()
        self._cleanup.stop()
        if self._preferences is not None:
            self._preferences.refresh()
            self._preferences.force_close()
        self._window.show_busy("Logging out…")
        self._account.logout(credentials, lambda: self._account_loaded(None, None))

    # ---- conversation ------------------------------------------------------
    def _toggle(self, source: StartSource) -> None:
        if self._locked:
            return
        if self._load_error is not None:
            self._load_account()
        if self._account_busy:
            self._pending_toggle = None if self._pending_toggle else source
            self._window.present()
        elif self._credentials is None or self._window.logging_in:
            self._window.present()
        else:
            self._controller.handle(Toggle(source))

    def _wake_word_heard(self) -> None:
        if self._wake_word_allowed and not self._window.logging_in:
            self._controller.handle(Start(StartSource.WAKE_WORD))

    def _conversation_started(self) -> None:
        self._wake_word.pause()
        self.lookup_action("preferences").set_enabled(False)  # it would hide the microphone state
        if self._tray is not None:
            self._tray.set_item_label(_ITEM_TOGGLE, "Stop conversation")
        self._window.present()
        self._update_idle_inhibitor()

    def _update_idle_inhibitor(self) -> None:
        """Talking does not count as activity. GNOME would turn the screen off after a few
        minutes and report it like a lock, which ends the conversation. That is right for a
        conversation that only waits for the user to unmute."""
        wanted = self._controller.active and self._stage is not Stage.MUTED
        if wanted == self._keep_screen_on:
            return
        self._keep_screen_on = wanted
        if wanted:
            self._idle_inhibitor = self.inhibit(
                self._window, Gtk.ApplicationInhibitFlags.IDLE, "A conversation is running")
        elif self._idle_inhibitor:
            self.uninhibit(self._idle_inhibitor)
            self._idle_inhibitor = 0

    def _stage_changed(self, stage: Stage) -> None:
        self._stage = stage
        self._update_tray()
        self._update_idle_inhibitor()

    def _mute_command(self) -> None:
        """The GNOME shortcut. Held keys repeat it: that must not open the microphone again."""
        now = time.monotonic()
        repeated = now - self._mute_command_at < config.MUTE_REPEAT_S
        self._mute_command_at = now
        if not (self._muted and repeated):
            self._toggle_mute()

    def _toggle_mute(self) -> None:
        """Close the microphone for the conversation and the wake word, or allow it again."""
        if self._quitting:
            return
        self._muted = not self._muted
        self._controller.set_muted(self._muted)
        if self._muted:
            self._wake_word.pause()
        else:
            self._controller.when_quiet(self._resume_wake_word)
        self._mute_action.set_state(GLib.Variant("b", self._muted))
        self._window.set_muted(self._muted)
        if self._tray is not None:
            self._tray.set_item_label(_ITEM_MUTE, "Unmute microphone" if self._muted else "Mute microphone")
        self._update_tray()
        self._update_notification()

    def _confirmation_requested(self) -> None:
        """The answer is due in one minute, but the window may be hidden behind another one."""
        if self._window.is_active():
            return
        notification = Gio.Notification.new("The Assistant asks for your confirmation")
        notification.set_body("Open NC Voice to confirm or cancel.")
        notification.set_priority(Gio.NotificationPriority.HIGH)
        notification.set_default_action("app.show")
        self.send_notification(_CONFIRM_NOTIFICATION_ID, notification)

    def _conversation_ended(self, error: AppError | None) -> None:
        self.lookup_action("preferences").set_enabled(True)
        self._update_idle_inhibitor()
        if self._tray is not None:
            self._tray.set_item_label(_ITEM_TOGGLE, "Start conversation")
        self._login_refused = error is not None and error.kind is ErrorKind.AUTH
        if self._credentials is not None:
            # Only after the goodbye sound: it must not reach an open microphone.
            self._controller.when_quiet(self._resume_wake_word)
            if self._login_refused:
                self._window.show_login(self._credentials.server, error)

    def _resume_wake_word(self) -> None:
        if (
            self._wake_word_allowed
            and not self._quitting
            and not self._controller.active
            and self._settings.load().wake_word_enabled
        ):
            self._wake_word.resume()

    @property
    def _wake_word_allowed(self) -> bool:
        """Not without an account, not while muted, not behind the lock screen, and not on the
        login page after a refused login: it does not show that the microphone is on."""
        return (self._credentials is not None and not self._muted and not self._locked
                and not self._login_refused)

    # ---- microphone indicators ---------------------------------------------
    def _enable_wake_word(self) -> WakeWordStatus:
        """Listen for the wake word, but never without an account or in a conversation."""
        if self._credentials is None:
            return self._wake_word.status
        # The microphone stays closed during a conversation and while a sound plays (F9).
        blocked = self._controller.active or not self._controller.quiet or not self._wake_word_allowed
        status = self._wake_word.enable(paused=blocked)
        if blocked and not self._controller.active:
            self._controller.when_quiet(self._resume_wake_word)
        return status

    def _wake_word_status_changed(self, status: WakeWordStatus) -> None:
        self._window.set_wake_word_status(status)
        self._update_tray()
        self._update_notification()
        unusable = status in (WakeWordStatus.NOT_DOWNLOADED, WakeWordStatus.UNSUPPORTED)
        if unusable and self._settings.load().wake_word_enabled:
            # The switch must not say "on" when nothing can listen.
            self._settings.update(wake_word_enabled=False)
            if self._preferences is None or not self._preferences.get_mapped():
                self._wake_word_failed(wake_word_text(self._wake_word))
        elif status is WakeWordStatus.LISTENING:
            self.withdraw_notification(_WAKE_WORD_OFF_NOTIFICATION_ID)

    def _wake_word_failed(self, reason: str) -> None:
        """It is switched off now, but not by the user, and Settings are not open to show it."""
        if self._quitting:
            return
        notification = Gio.Notification.new("“Hey Nextcloud” is switched off")
        notification.set_body(reason)
        notification.set_default_action("app.show")
        notification.add_button("Settings", "app.preferences")
        self.send_notification(_WAKE_WORD_OFF_NOTIFICATION_ID, notification)

    def _update_tray(self) -> None:
        if self._tray is not None:
            self._tray.set_state(tray_state(self._stage, self._wake_word.status, self._muted))

    def _update_notification(self) -> None:
        """Without a tray and a window, a notification says that the microphone is on, or muted."""
        visible = self._window.get_visible() or (self._tray is not None and self._tray.registered)
        if self._muted and not visible and not self._quitting:
            notification = Gio.Notification.new("NC Voice is muted")
            notification.set_body("Its microphone is off until you unmute it.")
            notification.set_default_action("app.show")
            notification.add_button("Unmute", "app.mute")
            self.send_notification(_NOTIFICATION_ID, notification)
            return
        if visible or self._quitting or self._wake_word.status is not WakeWordStatus.LISTENING:
            self.withdraw_notification(_NOTIFICATION_ID)
            return
        notification = Gio.Notification.new("NC Voice is listening for “Hey Nextcloud”")
        notification.set_body("The microphone is on. Speech is checked on this device only.")
        notification.set_default_action("app.show")
        notification.add_button("Settings", "app.preferences")
        notification.add_button("Quit", "app.quit")
        self.send_notification(_NOTIFICATION_ID, notification)

    # ---- tray --------------------------------------------------------------
    def _from_tray(self, callback: Callable[[], None]) -> Callable[[], None]:
        def run() -> None:
            self._use_token(self._tray.take_activation_token())
            callback()

        return run

    def _use_token(self, token: str | None) -> None:
        if token:  # lets the window take the focus on Wayland
            self._window.set_startup_id(token)

    def _tray_toggle(self) -> None:
        self._toggle(StartSource.TRAY)

    def _tray_activated(self, token: str | None) -> None:
        self._use_token(token)
        self._toggle(StartSource.TRAY)

    # ---- settings ----------------------------------------------------------
    def _show_preferences(self) -> None:
        self._window.present()
        if self._controller.active:
            return
        if self._preferences is None:
            self._preferences = PreferencesDialog(PreferencesDeps(
                settings=self._settings,
                account=self._account,
                wake_word=self._wake_word,
                get_credentials=lambda: self._credentials,
                on_logout=self._logout,
                on_ca_file_changed=lambda _path: self._connect_client(),
                launcher_command=launcher_command(),
                enable_wake_word=self._enable_wake_word,
                on_shortcut_changed=self._shortcut_changed,
                on_wake_word_failed=self._wake_word_failed,
                on_phrases_changed=self._update_phrases,
            ))
        self.withdraw_notification(_WAKE_WORD_OFF_NOTIFICATION_ID)  # the switch shows it
        self._preferences.refresh()
        if self._window.get_visible_dialog() is None:
            self._preferences.present(self._window)

    def _shortcut_changed(self) -> None:
        self._window.set_shortcut(hotkey.current())

    # ---- quit --------------------------------------------------------------
    def _quit_on_signal(self) -> bool:
        self._quit()
        return GLib.SOURCE_REMOVE

    def _quit(self) -> None:
        if self._quitting:
            return
        self._quitting = True
        self._window.cancel_login()
        self._controller.shutdown()
        self._phrases.stop()
        self._wake_word.disable()
        self._update_notification()
        self._cleanup.stop()
        if self._screen_lock is not None:
            self._screen_lock.stop()
        if self._tray is not None:
            self._tray.stop()
        # A logout may still be removing the password from the keyring.
        self._quit_timer = GLib.timeout_add(_KEYRING_GRACE_MS, self._finish_quit)
        self._account.when_idle(self._finish_quit)

    def _finish_quit(self) -> bool:
        if self._quit_timer:
            GLib.source_remove(self._quit_timer)
            self._quit_timer = 0
            self._conversation_worker.shutdown()
            self._phrase_worker.shutdown()
            self._worker.shutdown()
            self.release()
            self.quit()
        return GLib.SOURCE_REMOVE


def main(argv: list[str] | None = None) -> int:
    """Run the app; returns the exit code."""
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    status = NCVoiceApp().run(sys.argv if argv is None else argv)
    _exit_if_blocked(status)
    return status


def _exit_if_blocked(status: int) -> None:
    """Do not let a slow network call keep the process (and its D-Bus name) alive.

    Python waits for worker threads at exit. While it waits, a new start would
    reach this instance, which no longer answers.
    """
    deadline = time.monotonic() + _EXIT_GRACE_S
    for thread in threading.enumerate():
        if thread.name.startswith("ncv-worker"):
            thread.join(max(0.0, deadline - time.monotonic()))
            if thread.is_alive():
                logging.shutdown()
                sys.stdout.flush()
                os._exit(status)
