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
from typing import Callable

import gi

gi.require_version("Gdk", "4.0")
gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gio, GLib, Gtk  # noqa: E402

from . import __version__, config, hotkey  # noqa: E402
from .account import AccountManager, Keyring  # noqa: E402
from .api import NCClient  # noqa: E402
from .audio import GstAudioBackend  # noqa: E402
from .cleanup import CleanupService, Ledger  # noqa: E402
from .controller import Controller  # noqa: E402
from .conversation import Conversation  # noqa: E402
from .settings import SettingsStore  # noqa: E402
from .tray import TrayIcon, TrayMenuItem  # noqa: E402
from .types import (  # noqa: E402
    AppError,
    ConfirmChoice,
    ConversationObserver,
    Credentials,
    EndReason,
    ErrorKind,
    Stage,
    Start,
    StartSource,
    Stop,
    Toggle,
    TrayState,
    WakeWordStatus,
)
from .ui.preferences import PreferencesDeps, PreferencesDialog  # noqa: E402
from .ui.window import ConversationWindow  # noqa: E402
from .wakeword import WakeWordService  # noqa: E402
from .worker import GLibScheduler, Worker  # noqa: E402

log = logging.getLogger(__name__)

_ITEM_TOGGLE = 1
_NOTIFICATION_ID = "wake-word"
_EXIT_GRACE_S = 2.0


def launcher_command() -> str:
    """The shell-quoted command that starts NC Voice from outside (shortcut, autostart)."""
    launcher = os.environ.get("NC_VOICE_LAUNCHER") or shutil.which("nc-voice")
    if launcher:
        return shlex.quote(os.path.abspath(launcher))
    return f"{shlex.quote(sys.executable)} -m nc_voice"


def tray_state(stage: Stage, wake_word: WakeWordStatus) -> TrayState:
    """What the tray shows. An open microphone always wins."""
    if stage is Stage.LISTENING:
        return TrayState.MIC_ON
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
            ("background", "Start without showing the window"),
            ("version", "Print the version and exit"),
            ("debug", "Write more details to the log"),
        ):
            self.add_main_option(
                name, 0, GLib.OptionFlags.NONE, GLib.OptionArg.NONE, description, None
            )
        self._credentials: Credentials | None = None
        self._account_busy = False  # loading the account or logging out
        self._load_error: AppError | None = None
        self._pending_toggle: StartSource | None = None
        self._stage = Stage.IDLE
        self._preferences: PreferencesDialog | None = None
        self._tray: TrayIcon | None = None
        self._quitting = False

    # ---- GApplication ------------------------------------------------------
    def do_handle_local_options(self, options: GLib.VariantDict) -> int:
        if options.contains("version"):
            print(f"nc-voice {__version__}")
            return 0
        if options.contains("debug"):
            logging.getLogger("nc_voice").setLevel(logging.DEBUG)
        return -1

    def do_startup(self) -> None:
        Adw.Application.do_startup(self)
        self.hold()  # stay ready for the shortcut without a window
        for number in (signal.SIGINT, signal.SIGTERM):
            GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, number, self._quit_on_signal)
        icons = self._add_icons()

        self._worker = Worker()
        scheduler = GLibScheduler()
        self._settings = SettingsStore()
        self._account = AccountManager(self._settings, Keyring(), self._worker)
        ledger = Ledger()
        self._cleanup = CleanupService(ledger, self._worker, scheduler)
        self._controller = Controller(
            audio=GstAudioBackend(), runner=self._worker, scheduler=scheduler, ledger=ledger,
            machine=Conversation(),
        )
        self._wake_word = WakeWordService(self._worker, self._wake_word_heard)
        self._window = ConversationWindow(
            self,
            account=self._account,
            on_logged_in=self._logged_in,
            on_confirm=lambda yes: self._controller.handle(ConfirmChoice(yes)),
            on_start=lambda: self._controller.handle(Start(StartSource.WINDOW)),
            on_stop=lambda source: self._controller.handle(Stop(source)),
        )
        self._window.connect("notify::visible", lambda *_args: self._update_notification())
        self._shortcut_changed()
        # The app goes first: it pauses the wake word before anything else happens.
        self._controller.add_observer(_AppObserver(self))
        self._controller.add_observer(self._window)
        self._wake_word.connect_status(self._wake_word_status_changed)
        self._add_actions()
        self._start_tray(icons)
        self._load_account()

    def do_command_line(self, command_line: Gio.ApplicationCommandLine) -> int:
        options = command_line.get_options_dict()
        if options.contains("debug"):
            logging.getLogger("nc_voice").setLevel(logging.DEBUG)
        if options.contains("toggle"):
            self._toggle(StartSource.HOTKEY)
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
        return str(icons)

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
                TrayMenuItem(2, "Show window", self._from_tray(self.activate)),
                TrayMenuItem(3, "", None, separator=True),
                TrayMenuItem(4, "Settings", self._from_tray(self._show_preferences)),
                TrayMenuItem(5, "Quit", self._quit),
            ],
            on_activate=self._tray_activated,
            on_registered_changed=lambda _registered: self._update_notification(),
        )
        self._tray.start()

    # ---- account -----------------------------------------------------------
    def _load_account(self) -> None:
        if self._account_busy or self._window.logging_in:
            return
        self._account_busy = True
        self._load_error = None
        self._window.show_busy("Opening your account…")
        self._account.load(self._account_loaded)

    def _account_loaded(self, credentials: Credentials | None, error: AppError | None) -> None:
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
        client = NCClient(credentials, ca_file=self._settings.load().ca_file)
        account = {"server": credentials.server, "user_id": credentials.user_id}
        self._controller.set_backend(client, **account)
        self._cleanup.stop()
        self._cleanup.start(client, **account, on_auth_error=self._cleanup_refused)

    def _cleanup_refused(self) -> None:
        """The server refused the login in the background: say so, but do not log out."""
        if self._credentials is not None and not self._controller.active:
            self._window.error(AppError(ErrorKind.AUTH, config.ERROR_MESSAGES[ErrorKind.AUTH]))

    def _logout(self) -> None:
        credentials = self._credentials
        if credentials is None or self._account_busy:
            return
        self._credentials = None  # before anything that could resume the wake word
        self._account_busy = True
        self._wake_word.pause()
        self._controller.set_backend(None)
        self._cleanup.stop()
        if self._preferences is not None:
            self._preferences.refresh()
            self._preferences.force_close()
        self._window.show_busy("Logging out…")
        self._account.logout(credentials, lambda: self._account_loaded(None, None))

    # ---- conversation ------------------------------------------------------
    def _toggle(self, source: StartSource) -> None:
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
        if self._credentials is not None and not self._window.logging_in:
            self._controller.handle(Start(StartSource.WAKE_WORD))

    def _conversation_started(self) -> None:
        self._wake_word.pause()
        self.lookup_action("preferences").set_enabled(False)  # it would hide the microphone state
        if self._tray is not None:
            self._tray.set_item_label(_ITEM_TOGGLE, "Stop conversation")
        self._window.present()

    def _stage_changed(self, stage: Stage) -> None:
        self._stage = stage
        self._update_tray()

    def _conversation_ended(self, error: AppError | None) -> None:
        self.lookup_action("preferences").set_enabled(True)
        if self._tray is not None:
            self._tray.set_item_label(_ITEM_TOGGLE, "Start conversation")
        if self._credentials is not None:
            # Only after the goodbye sound: it must not reach an open microphone.
            self._controller.when_quiet(self._resume_wake_word)
            if error is not None and error.kind is ErrorKind.AUTH:
                self._window.show_login(self._credentials.server, error)

    def _resume_wake_word(self) -> None:
        if (
            self._credentials is not None
            and not self._quitting
            and not self._controller.active
            and self._settings.load().wake_word_enabled
        ):
            self._wake_word.resume()

    # ---- microphone indicators ---------------------------------------------
    def _enable_wake_word(self) -> WakeWordStatus:
        """Listen for the wake word, but never without an account or in a conversation."""
        if self._credentials is None:
            return self._wake_word.status
        # The microphone stays closed during a conversation and while a sound plays (F9).
        blocked = self._controller.active or not self._controller.quiet
        status = self._wake_word.enable(paused=blocked)
        if blocked and not self._controller.active:
            self._controller.when_quiet(self._resume_wake_word)
        return status

    def _wake_word_status_changed(self, status: WakeWordStatus) -> None:
        self._window.set_wake_word_status(status)
        self._update_tray()
        self._update_notification()

    def _update_tray(self) -> None:
        if self._tray is not None:
            self._tray.set_state(tray_state(self._stage, self._wake_word.status))

    def _update_notification(self) -> None:
        """Without a tray and a window, a notification says that the microphone is on."""
        visible = self._window.get_visible() or (self._tray is not None and self._tray.registered)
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
            ))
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
        self._wake_word.disable()
        self._update_notification()
        self._cleanup.stop()
        if self._tray is not None:
            self._tray.stop()
        self._worker.shutdown()
        self.release()
        self.quit()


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
