# SPDX-License-Identifier: AGPL-3.0-or-later
"""Settings dialog: account, shortcuts, phrases, start at login, wake word, certificate."""

from __future__ import annotations

import logging
import ssl
from dataclasses import dataclass
from pathlib import Path
from typing import Callable
from urllib.parse import urlsplit

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gio, GLib, Gtk  # noqa: E402

from .. import autostart, config, hotkey  # noqa: E402
from ..account import AccountManager  # noqa: E402
from ..settings import SettingsStore  # noqa: E402
from ..types import AppError, Credentials, WakeWordStatus  # noqa: E402
from ..wakeword import WakeWordService  # noqa: E402
from . import a11y  # noqa: E402

log = logging.getLogger(__name__)

_WAKE_WORD_TEXT = {
    WakeWordStatus.OFF: "Off. The microphone is on only during a conversation.",
    WakeWordStatus.UNSUPPORTED: (
        "This computer is not supported: there is no speech engine for its processor or Python version."
    ),
    WakeWordStatus.DOWNLOADING: "Downloading…",
    WakeWordStatus.LOADING: "Starting…",  # the speech model is loading
    WakeWordStatus.LISTENING: "The microphone is on. Speech is checked on this device only.",
    WakeWordStatus.PAUSED: "Paused. The microphone is off.",
    WakeWordStatus.ERROR: "The microphone or the speech model could not be opened.",
}
_RETENTION_TEXT = (
    "NC Voice deletes your voice recordings from your Nextcloud after 48 hours, while it runs. "
    "Spoken answers stay on your server until its own cleanup removes them, "
    "after about 6 months."
)


def wake_word_text(wake_word: WakeWordService) -> str:
    """What the wake word is doing now, or why it cannot listen."""
    if wake_word.status is not WakeWordStatus.NOT_DOWNLOADED:
        return _WAKE_WORD_TEXT[wake_word.status]
    missing = wake_word.missing()
    are, them = ("is", "it") if len(missing) == 1 else ("are", "them")
    return f"The {' and '.join(missing)} {are} missing or damaged. Switch this on to download {them}."


@dataclass
class PreferencesDeps:
    """What the dialog needs from the app."""

    settings: SettingsStore
    account: AccountManager
    wake_word: WakeWordService
    get_credentials: Callable[[], Credentials | None]
    on_logout: Callable[[], None]
    on_ca_file_changed: Callable[[str | None], None]
    launcher_command: str
    enable_wake_word: Callable[[], WakeWordStatus]  # never listens without an account
    on_shortcut_changed: Callable[[], None]
    on_wake_word_failed: Callable[[str], None]  # it is off now, and nobody sees the reason here
    on_phrases_changed: Callable[[], None]


def _accelerator_label(binding: str) -> str:
    ok, key, modifiers = Gtk.accelerator_parse(binding)
    return Gtk.accelerator_get_label(key, modifiers) if ok else binding


class _ShortcutGroup:
    """Shows one global shortcut, sets it up and removes it."""

    def __init__(self, shortcut: hotkey.Shortcut, title: str, description: str, launcher: str,
                 on_changed: Callable[[], None], on_error: Callable[[str], None]) -> None:
        self._shortcut = shortcut
        self._description = description
        self._launcher = launcher
        self._command = f"{launcher} {shortcut.option}"
        self._on_changed = on_changed
        self._on_error = on_error
        self.widget = Adw.PreferencesGroup(title=title)
        self._current_row = Adw.ActionRow(use_markup=False, title="Current shortcut")
        self._remove_button = self._button("Remove", self._remove)
        self._current_row.add_suffix(self._remove_button)
        self.widget.add(self._current_row)
        self._choices: dict[str, tuple[Adw.ActionRow, Gtk.Button]] = {}
        for binding in shortcut.bindings:
            row = Adw.ActionRow(use_markup=False, title=_accelerator_label(binding))
            button = self._button("Set Up", lambda b=binding: self.install(b))
            row.add_suffix(button)
            self._choices[binding] = (row, button)
            self.widget.add(row)

    @staticmethod
    def _button(label: str, on_click: Callable[[], None]) -> Gtk.Button:
        button = Gtk.Button(label=label, valign=Gtk.Align.CENTER)
        button.connect("clicked", lambda _button: on_click())
        return button

    def refresh(self) -> None:
        """Show the shortcut that is set up now."""
        if not hotkey.available():
            self.widget.set_description(
                "NC Voice cannot add a shortcut on this desktop. "
                "In your system settings, add one that runs this command."
            )
            self._current_row.set_title("Command")
            self._current_row.set_subtitle(self._command)
            self._current_row.set_subtitle_selectable(True)
            self._remove_button.set_visible(False)
            for row, _button in self._choices.values():
                row.set_visible(False)
            return
        text = self._description
        if self._launcher.endswith(" -m nc_voice"):
            text += (
                " NC Voice is not installed yet: run scripts/install.sh first, "
                "or the shortcut may not work."
            )
        self.widget.set_description(text)
        current = hotkey.current(self._shortcut)
        self._current_row.set_subtitle(_accelerator_label(current) if current else "Not set up")
        self._remove_button.set_visible(current is not None)
        for binding, (row, button) in self._choices.items():
            row.set_subtitle("")
            row.set_visible(binding != current)
            button.set_label("Use This" if current else "Set Up")

    def install(self, binding: str) -> None:
        """Set up ``binding``, or say what already uses it."""
        try:
            conflicts = hotkey.install(self._command, binding, self._shortcut)
        except Exception:
            log.exception("Could not set up the shortcut")
            self._on_error("Could not set up the shortcut.")
            return
        self.refresh()
        if conflicts:
            # "schema key 'value'": the schema id means nothing to most people.
            names = ", ".join(c.split(" ", 1)[1].rsplit(" ", 1)[0] for c in conflicts)
            self._choices[binding][0].set_subtitle(f"Already in use: {names}. Nothing was changed.")
        self._on_changed()

    def _remove(self) -> None:
        hotkey.uninstall(self._shortcut)
        self.refresh()
        self._on_changed()


class PreferencesDialog(Adw.PreferencesDialog):
    """One instance per app; call ``refresh()`` before presenting it again."""

    __gtype_name__ = "NCVoicePreferencesDialog"

    def __init__(self, deps: PreferencesDeps) -> None:
        super().__init__(title="Settings", content_width=420, content_height=560)
        self._deps = deps
        self._refreshing = False
        self._downloading = False
        self._download_error: str | None = None  # shown until the next try
        self._shortcuts = [
            _ShortcutGroup(shortcut, title, description, deps.launcher_command,
                           deps.on_shortcut_changed, self._toast)
            for shortcut, title, description in (
                (hotkey.TOGGLE, "Keyboard Shortcut", "Starts or stops a conversation from anywhere."),
                (hotkey.MUTE, "Mute Shortcut",
                 "Mutes or unmutes the microphone for NC Voice from anywhere. Other apps are not muted."),
            )
        ]
        page = Adw.PreferencesPage()
        for group in (
            self._build_account(),
            *(group.widget for group in self._shortcuts),
            self._build_conversation(),
            self._build_background(),
            self._build_privacy(),
            self._build_advanced(),
        ):
            page.add(group)
        self.add(page)
        deps.wake_word.connect_status(lambda _status: self._refresh_wake_word())
        self.refresh()

    # ---- construction ------------------------------------------------------
    @staticmethod
    def _row(title: str, subtitle: str = "") -> Adw.ActionRow:
        return Adw.ActionRow(use_markup=False, title=title, subtitle=subtitle)

    @staticmethod
    def _button(label: str, on_click: Callable[[], None], *classes: str) -> Gtk.Button:
        button = Gtk.Button(label=label, valign=Gtk.Align.CENTER, css_classes=list(classes))
        button.connect("clicked", lambda _button: on_click())
        return button

    def _build_account(self) -> Adw.PreferencesGroup:
        group = Adw.PreferencesGroup(title="Account")
        self._account_row = self._row("")
        self._logout_button = self._button("Log Out", self._deps.on_logout, "destructive-action")
        self._account_row.add_suffix(self._logout_button)
        group.add(self._account_row)
        return group

    def _build_conversation(self) -> Adw.PreferencesGroup:
        group = Adw.PreferencesGroup(title="Conversation")
        self._phrases_row = Adw.SwitchRow(
            title="Say a short phrase while you wait", subtitle="Off: a soft sound instead"
        )
        self._phrases_row.connect("notify::active", self._phrases_switched)
        group.add(self._phrases_row)
        return group

    def _build_background(self) -> Adw.PreferencesGroup:
        group = Adw.PreferencesGroup(title="In the Background")
        self._autostart_row = Adw.SwitchRow(
            title="Start at login", subtitle="The shortcut and the tray icon are ready right away."
        )
        self._autostart_row.connect("notify::active", self._autostart_switched)
        group.add(self._autostart_row)
        self._wake_word_row = Adw.SwitchRow(use_markup=False, title="Listen for “Hey Nextcloud”")
        self._wake_word_row.connect("notify::active", self._wake_word_switched)
        group.add(self._wake_word_row)
        self._progress = Gtk.ProgressBar(valign=Gtk.Align.CENTER, width_request=140)
        self._progress.update_property([Gtk.AccessibleProperty.LABEL], ["Download progress"])
        self._progress_row = self._row("Download")
        self._progress_row.add_suffix(self._progress)
        self._cancel_button = self._button("Cancel", self._deps.wake_word.disable)
        self._progress_row.add_suffix(self._cancel_button)
        self._progress_row.set_visible(False)
        group.add(self._progress_row)
        return group

    def _build_privacy(self) -> Adw.PreferencesGroup:
        return Adw.PreferencesGroup(title="Recordings", description=_RETENTION_TEXT)

    def _build_advanced(self) -> Adw.PreferencesGroup:
        group = Adw.PreferencesGroup(title="Advanced")
        self._ca_row = self._row("Certificate file")
        self._ca_reset_button = self._button("Reset", lambda: self._set_ca_file(None))
        self._ca_row.add_suffix(self._ca_reset_button)
        self._ca_row.add_suffix(self._button("Choose…", self._choose_ca_file))
        group.add(self._ca_row)
        return group

    # ---- current values ----------------------------------------------------
    def refresh(self) -> None:
        """Show the current values."""
        credentials = self._deps.get_credentials()
        if credentials is None:
            self._account_row.set_title("Not logged in")
            self._account_row.set_subtitle("")
        else:
            name = credentials.login_name
            if credentials.user_id != name:
                name = f"{name} ({credentials.user_id})"
            self._account_row.set_title(name)
            self._account_row.set_subtitle(credentials.server)
        self._logout_button.set_visible(credentials is not None)
        for group in self._shortcuts:
            group.refresh()
        self._set_switch(self._phrases_row, self._deps.settings.load().say_phrases)
        self._set_switch(self._autostart_row, autostart.is_enabled())
        self._refresh_wake_word()
        ca_file = self._deps.settings.load().ca_file
        self._ca_row.set_subtitle(ca_file or "Only for servers with their own certificate")
        self._ca_reset_button.set_visible(bool(ca_file))

    def _set_switch(self, row: Adw.SwitchRow, active: bool) -> None:
        self._refreshing = True
        row.set_active(active)
        self._refreshing = False

    # ---- phrases -----------------------------------------------------------
    def _phrases_switched(self, row: Adw.SwitchRow, _param: object) -> None:
        if self._refreshing:
            return
        self._deps.settings.update(say_phrases=row.get_active())
        self._deps.on_phrases_changed()

    # ---- start at login ----------------------------------------------------
    def _autostart_switched(self, row: Adw.SwitchRow, _param: object) -> None:
        if self._refreshing:
            return
        try:
            autostart.set_enabled(row.get_active(), self._deps.launcher_command)
        except (OSError, GLib.Error) as error:
            log.warning("autostart entry: %s", error)
            self._set_switch(row, autostart.is_enabled())
            self._toast("Could not change the autostart entry.")

    # ---- wake word ---------------------------------------------------------
    def _refresh_wake_word(self) -> None:
        logged_in = self._deps.get_credentials() is not None
        enabled = self._deps.settings.load().wake_word_enabled
        self._set_switch(self._wake_word_row, enabled or self._downloading)
        self._wake_word_row.set_sensitive(logged_in and not self._downloading)
        if not logged_in:
            text = "Log in first. The microphone is off."
        elif self._download_error is not None and not enabled:
            text = self._download_error
        else:
            text = wake_word_text(self._deps.wake_word)
        self._wake_word_row.set_subtitle(text)
        self._progress_row.set_visible(self._downloading)

    def _wake_word_switched(self, row: Adw.SwitchRow, _param: object) -> None:
        # The row reports a change once more after this handler has turned it back.
        if self._refreshing or row.get_active() == self._deps.settings.load().wake_word_enabled:
            return
        if row.get_active():
            self._enable_wake_word()
        else:
            self._save_wake_word(False)
            self._deps.wake_word.disable()
            self._refresh_wake_word()

    def _enable_wake_word(self) -> None:
        self._download_error = None
        # Saved first: the app only lets the wake word listen while the switch is on.
        self._save_wake_word(True)
        status = self._deps.enable_wake_word()
        if status in (WakeWordStatus.UNSUPPORTED, WakeWordStatus.NOT_DOWNLOADED):
            self._save_wake_word(False)
        self._refresh_wake_word()
        if status is WakeWordStatus.NOT_DOWNLOADED:
            self._ask_for_download()

    def _save_wake_word(self, enabled: bool) -> None:
        self._deps.settings.update(wake_word_enabled=enabled)

    def _ask_for_download(self) -> None:
        missing = self._deps.wake_word.missing()
        downloads = [download for part in missing.values() for download in part]
        megabytes = sum(download.size for download in downloads) / 1_000_000
        sites = dict.fromkeys(urlsplit(download.url).hostname for download in downloads)
        dialog = Adw.AlertDialog(
            heading="Download Now?",
            body=(
                f"“Hey Nextcloud” needs a {' and a '.join(missing)}. "
                f"This downloads about {megabytes:.0f} MB from {' and '.join(sites)}. "
                "Listening stays on this device."
            ),
        )
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("download", "Download")
        dialog.set_response_appearance("download", Adw.ResponseAppearance.SUGGESTED)
        dialog.set_default_response("download")
        dialog.set_close_response("cancel")
        dialog.connect("response", self._download_answer)
        dialog.connect("unmap", lambda _dialog: GLib.idle_add(self._show_progress))
        dialog.present(self)

    def _show_progress(self) -> bool:
        """The progress may be below the visible part of a small window: the focus scrolls to it."""
        if self._downloading:
            self._cancel_button.grab_focus()
        return GLib.SOURCE_REMOVE

    def _download_answer(self, _dialog: Adw.AlertDialog, response: str) -> None:
        if response != "download":
            self._deps.wake_word.disable()
            self._refresh_wake_word()
            return
        self._downloading = True
        self._progress.set_fraction(0)
        self._refresh_wake_word()
        self._deps.wake_word.download(self._progress.set_fraction, self._downloaded)

    def _downloaded(self, error: AppError | None) -> None:
        self._downloading = False
        if self._cancel_button.is_focus():
            # The row shows the result. The focus cannot go to an insensitive widget, and
            # moves somewhere else once the button is hidden.
            self._wake_word_row.set_sensitive(True)
            self._wake_word_row.grab_focus()
        if error is not None:
            self._deps.wake_word.disable()
            self._download_error = error.message
            self._refresh_wake_word()
            if self.get_mapped():
                a11y.announce(self, error.message, Gtk.AccessibleAnnouncementPriority.HIGH)
            else:
                self._deps.on_wake_word_failed(error.message)
        elif self._deps.get_credentials() is not None:
            self._enable_wake_word()
            if self.get_mapped():
                text = f"The download is finished. {self._wake_word_row.get_subtitle()}"
                a11y.announce(self, text, Gtk.AccessibleAnnouncementPriority.MEDIUM)
        else:
            self._deps.wake_word.disable()
            self._refresh_wake_word()

    # ---- certificate -------------------------------------------------------
    def _choose_ca_file(self) -> None:
        certificates = Gtk.FileFilter(name="Certificates")
        for suffix in ("pem", "crt", "cer"):
            certificates.add_suffix(suffix)
        everything = Gtk.FileFilter(name="All files")
        everything.add_pattern("*")
        filters = Gio.ListStore.new(Gtk.FileFilter)
        filters.append(certificates)
        filters.append(everything)
        chooser = Gtk.FileDialog(title="Choose a Certificate File", filters=filters)
        root = self.get_root()
        chooser.open(root if isinstance(root, Gtk.Window) else None, None, self._ca_file_chosen)

    def _ca_file_chosen(self, chooser: Gtk.FileDialog, result: Gio.AsyncResult) -> None:
        try:
            chosen = chooser.open_finish(result)
        except GLib.Error:
            return  # dismissed
        path = chosen.get_path() if chosen else None
        if path:
            self._set_ca_file(path)

    def _set_ca_file(self, path: str | None) -> None:
        if path is not None:
            try:
                ssl.create_default_context(cafile=str(Path(path)))
            except (OSError, ssl.SSLError) as error:
                log.warning("certificate file refused: %s", error)
                self._toast("This file is not a certificate in PEM format.")
                return
        self._deps.settings.update(ca_file=path)
        self._deps.on_ca_file_changed(path)
        self.refresh()

    def _toast(self, text: str) -> None:
        self.add_toast(Adw.Toast(title=text, use_markup=False))
