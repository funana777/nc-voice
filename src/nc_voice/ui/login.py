# SPDX-License-Identifier: AGPL-3.0-or-later
"""Login page: server address, then the browser (Nextcloud Login Flow v2)."""

from __future__ import annotations

import logging
from typing import Callable

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gio, GLib, Gtk, Pango  # noqa: E402

from .. import config  # noqa: E402
from ..account import AccountManager, LoginHandle  # noqa: E402
from ..types import AppError, Credentials, ErrorKind  # noqa: E402
from . import a11y  # noqa: E402

log = logging.getLogger(__name__)

_TLS_HINT = (
    "Install your server's certificate on this computer, "
    "or choose a certificate file in Settings."
)
_WAITING_TEXT = "Continue in your browser…"


class LoginPage(Gtk.Box):
    """Asks for the server, then waits until the user has logged in with the browser."""

    __gtype_name__ = "NCVoiceLoginPage"

    def __init__(
        self,
        account: AccountManager,
        on_logged_in: Callable[[Credentials], None],
        initial_server: str | None = None,
    ) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self._account = account
        self._on_logged_in = on_logged_in
        self._handle: LoginHandle | None = None
        self._attempt = 0
        self._url = ""

        self._steps = Gtk.Stack(transition_type=Gtk.StackTransitionType.CROSSFADE, vexpand=True)
        self._steps.add_named(self._build_form(), "form")
        self._steps.add_named(self._build_waiting(), "waiting")
        scroller = Gtk.ScrolledWindow(
            hscrollbar_policy=Gtk.PolicyType.NEVER, vexpand=True,
            child=Adw.Clamp(child=self._steps, maximum_size=420, margin_start=18, margin_end=18),
        )
        self.append(scroller)
        self.reset(initial_server)

    @staticmethod
    def _column() -> Gtk.Box:
        return Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL, spacing=18, valign=Gtk.Align.CENTER,
            margin_top=12, margin_bottom=24,
        )

    @staticmethod
    def _text(text: str, *classes: str) -> Gtk.Label:
        return Gtk.Label(
            label=text, wrap=True, justify=Gtk.Justification.CENTER, css_classes=list(classes)
        )

    def _build_form(self) -> Gtk.Widget:
        box = self._column()
        box.append(Gtk.Image(icon_name=config.APP_ID, pixel_size=96))
        box.append(self._text("Welcome to NC Voice", "title-1"))
        box.append(self._text("Talk hands-free with your Nextcloud Assistant."))
        self._server = Adw.EntryRow(
            title="Server address", input_purpose=Gtk.InputPurpose.URL,
            input_hints=Gtk.InputHints.NO_SPELLCHECK,
        )
        self._server.connect("changed", lambda _row: self._server_changed())
        self._server.connect("entry-activated", lambda _row: self._begin())
        entries = Gtk.ListBox(
            selection_mode=Gtk.SelectionMode.NONE, css_classes=["boxed-list"]
        )
        entries.append(self._server)
        box.append(entries)
        self._error = self._text("", "error")
        box.append(self._error)
        self._login_button = Gtk.Button(
            label="Log in with browser", css_classes=["pill", "suggested-action"],
            halign=Gtk.Align.CENTER,
        )
        self._login_button.connect("clicked", lambda _button: self._begin())
        box.append(self._login_button)
        return box

    def _build_waiting(self) -> Gtk.Widget:
        box = self._column()
        self._spinner = Gtk.Spinner(width_request=32, height_request=32)
        box.append(self._spinner)
        box.append(self._text(_WAITING_TEXT, "title-2"))
        self._link_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        self._link_box.append(self._text(
            "Log in there and allow access. If no browser opened, open this link yourself:"
        ))
        self._link = Gtk.Label(
            wrap=True, wrap_mode=Pango.WrapMode.CHAR, selectable=True, xalign=0,
            css_classes=["caption", "monospace"],
            margin_top=12, margin_bottom=12, margin_start=12, margin_end=12,
        )
        attributes = Pango.AttrList()
        attributes.insert(Pango.attr_insert_hyphens_new(False))  # not part of the link
        self._link.set_attributes(attributes)
        card = Gtk.Box(css_classes=["card"])
        self._link.set_hexpand(True)
        card.append(self._link)
        self._link_box.append(card)
        self._copy_button = Gtk.Button(
            label="Copy link", css_classes=["pill"], halign=Gtk.Align.CENTER
        )
        self._copy_button.connect("clicked", lambda _button: self._copy())
        self._link_box.append(self._copy_button)
        box.append(self._link_box)
        self._cancel_button = Gtk.Button(
            label="Cancel", css_classes=["pill"], halign=Gtk.Align.CENTER
        )
        self._cancel_button.connect("clicked", lambda _button: self.cancel())
        box.append(self._cancel_button)
        return box

    # ---- state -------------------------------------------------------------
    @property
    def waiting(self) -> bool:
        """True while the app waits for the browser."""
        return self._steps.get_visible_child_name() == "waiting"

    def reset(self, server: str | None = None, error: AppError | None = None) -> None:
        """Back to the server entry; ``server`` prefills it, ``error`` says why."""
        self.cancel()
        if server:
            self.prefill(server)
        self._show_error(error)
        self._server_changed(clear_error=False)

    def prefill(self, server: str) -> None:
        """Put ``server`` into the address field."""
        self._server.set_text(server)

    def cancel(self) -> None:
        """Stop waiting for the browser. Does nothing if no login is running."""
        self._attempt += 1  # late callbacks of the old attempt are ignored
        handle, self._handle = self._handle, None
        if handle is not None:
            handle.cancel()
        self._show_form()

    def _show_form(self) -> None:
        self._spinner.set_spinning(False)
        self._steps.set_visible_child_name("form")

    def _server_changed(self, clear_error: bool = True) -> None:
        self._login_button.set_sensitive(bool(self._server.get_text().strip()))
        if clear_error:
            self._show_error(None)

    def _show_error(self, error: AppError | None) -> None:
        text = error.message if error else ""
        if error and error.kind is ErrorKind.TLS:
            text = f"{text} {_TLS_HINT}"
        self._error.set_label(text)
        self._error.set_visible(bool(text))
        if text:
            self._say(text)

    def _say(self, text: str) -> None:
        """For screen readers: nothing else tells that the page has changed."""
        a11y.announce(self, text, Gtk.AccessibleAnnouncementPriority.HIGH)

    # ---- login -------------------------------------------------------------
    def _begin(self) -> None:
        server = self._server.get_text().strip()
        if not server or self.waiting:
            return
        self._show_error(None)
        self._link_box.set_visible(False)
        self._copy_button.set_label("Copy link")
        self._spinner.set_spinning(True)
        self._steps.set_visible_child_name("waiting")
        self._say(_WAITING_TEXT)
        self._attempt += 1
        attempt = self._attempt
        handle = self._account.begin_login(
            server,
            lambda url: self._open(attempt, url),
            lambda credentials, error: self._finished(attempt, credentials, error),
        )
        if attempt == self._attempt and self.waiting:
            self._handle = handle

    def _finished(
        self, attempt: int, credentials: Credentials | None, error: AppError | None
    ) -> None:
        if attempt != self._attempt:
            return
        self._handle = None
        self._show_form()
        if credentials is not None:
            self._on_logged_in(credentials)
        else:
            self._show_error(error)

    def _open(self, attempt: int, url: str) -> None:
        if attempt != self._attempt:
            return
        self._url = url
        self._link.set_label(url)
        self._link_box.set_visible(True)  # always: a browser may not open
        root = self.get_root()
        parent = root if isinstance(root, Gtk.Window) else None
        Gtk.UriLauncher.new(url).launch(parent, None, self._launched)

    def _launched(self, launcher: Gtk.UriLauncher, result: Gio.AsyncResult) -> None:
        try:
            launcher.launch_finish(result)
        except GLib.Error as error:
            log.info("the portal did not open the browser: %s", error.message)
            try:
                Gio.AppInfo.launch_default_for_uri(launcher.get_uri(), None)
            except GLib.Error as fallback_error:
                log.warning("no browser could be opened: %s", fallback_error.message)

    def _copy(self) -> None:
        self.get_clipboard().set(self._url)
        self._copy_button.set_label("Copied")
