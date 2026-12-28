# SPDX-License-Identifier: AGPL-3.0-or-later
"""The conversation window: stage, microphone indicator, transcript, confirmation."""

from __future__ import annotations

from typing import Callable

import gi

gi.require_version("Gdk", "4.0")
gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gio, GLib, Gtk, Pango  # noqa: E402

from .. import config  # noqa: E402
from ..account import AccountManager  # noqa: E402
from ..plaintext import action_title, readable  # noqa: E402
from ..types import (  # noqa: E402
    AppError,
    ConversationObserver,
    Credentials,
    EndReason,
    ErrorKind,
    PendingAction,
    Stage,
    StartSource,
    StopSource,
    WakeWordStatus,
)
from . import a11y  # noqa: E402
from .login import LoginPage  # noqa: E402

_CSS = """
.ncv-stage-icon {
  min-width: 96px; min-height: 96px; border-radius: 9999px;
  background: alpha(currentColor, .08);
  transition: background 200ms ease, color 200ms ease;
}
.ncv-compact .ncv-stage-icon { min-width: 48px; min-height: 48px; }
.ncv-stage-icon.mic-on { background: @error_bg_color; color: @error_fg_color; }
.ncv-stage-icon.hearing { animation: ncv-hearing 1.2s ease-in-out infinite; }
@keyframes ncv-hearing {
  0% { box-shadow: 0 0 0 0 alpha(@error_bg_color, .5); }
  100% { box-shadow: 0 0 0 12px alpha(@error_bg_color, 0); }
}
.ncv-mic-pill {
  padding: 4px 12px; border-radius: 9999px; font-size: 0.9em;
  background: alpha(currentColor, .07);
}
.ncv-mic-pill.mic-on { background: @error_bg_color; color: @error_fg_color; font-weight: bold; }
.ncv-mic-pill.wake-word { background: alpha(@accent_bg_color, .2); font-weight: bold; }
.ncv-transcript { background: none; }
.ncv-transcript > row { padding: 3px 0; background: none; }
.ncv-bubble { padding: 8px 12px; border-radius: 12px; }
.ncv-bubble.user { background: alpha(@accent_bg_color, .2); }
.ncv-bubble.assistant { background: alpha(currentColor, .07); }
"""

_ACTIVE_STAGES = frozenset(Stage) - {Stage.IDLE, Stage.ERROR}
_WAITING_STAGES = (Stage.STARTING, Stage.THINKING)
# The microphone would record a screen reader that says these. A sound does it (Controller).
_SILENT_STAGES = (Stage.STARTING, Stage.LISTENING)
_MAX_ARGUMENT_CHARS = 200


def _install_css() -> None:
    provider = Gtk.CssProvider()
    provider.load_from_string(_CSS)
    Gtk.StyleContext.add_provider_for_display(
        Gdk.Display.get_default(), provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
    )


def _set_class(widget: Gtk.Widget, name: str, on: bool) -> None:
    (widget.add_css_class if on else widget.remove_css_class)(name)


def _describe_arguments(action: PendingAction) -> str:
    """What the action will use, one "name: value" per line, so people know what they confirm."""
    lines = []
    for name, value in action.args.items():
        text = " ".join(str(value).split())
        if len(text) > _MAX_ARGUMENT_CHARS:
            text = text[:_MAX_ARGUMENT_CHARS] + "…"
        lines.append(f"{name}: {text}")
    return "\n".join(lines)


class ConversationWindow(Adw.ApplicationWindow, ConversationObserver):
    """One window with three pages: login, a short wait, and the conversation.

    Closing it ends a running conversation and hides it; the app stays resident.
    """

    __gtype_name__ = "NCVoiceConversationWindow"

    def __init__(
        self,
        app: Adw.Application,
        *,
        account: AccountManager,
        on_logged_in: Callable[[Credentials], None],
        on_confirm: Callable[[bool], None],
        on_start: Callable[[], None],
        on_stop: Callable[[StopSource], None],
        on_log_in: Callable[[], None] | None = None,
    ) -> None:
        """``on_log_in``: the user clicked "Log in" in the banner (default: ``show_login``)."""
        super().__init__(
            application=app, title=config.APP_NAME, default_width=380, default_height=520
        )
        self.set_size_request(360, 360)  # the settings dialog needs this width
        self._on_confirm = on_confirm
        self._on_start = on_start
        self._on_stop = on_stop
        self._stage = Stage.IDLE
        self._speech_detected = False
        self._wake_word_status = WakeWordStatus.OFF
        self._muted = False
        self._shortcut: str | None = None
        self._message_count = 0
        _install_css()

        self._login = LoginPage(account, on_logged_in)
        self._pages = Gtk.Stack(transition_type=Gtk.StackTransitionType.CROSSFADE, vexpand=True)
        self._pages.add_named(self._login, "login")
        self._pages.add_named(self._build_busy_page(), "busy")
        self._pages.add_named(self._build_conversation_page(), "conversation")

        self._banner = Adw.Banner(use_markup=False)
        log_in = on_log_in or self.show_login
        self._banner.connect("button-clicked", lambda _banner: log_in())
        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        content.append(self._banner)
        content.append(self._pages)
        view = Adw.ToolbarView(content=content)
        view.add_top_bar(self._build_header())
        self.set_content(view)

        self._stop_action = self._add_action("stop", self._escape)
        self._confirm_action = self._add_action("confirm", self._enter)
        self._confirm_action.set_enabled(False)
        self._held_keys: set[int] = set()
        self._keys = Gtk.EventControllerKey(propagation_phase=Gtk.PropagationPhase.CAPTURE)
        self._keys.connect("key-pressed", self._key_pressed)
        self._keys.connect("key-released", lambda _keys, _val, code, _state: self._held_keys.discard(code))
        self.add_controller(self._keys)
        self.connect("notify::is-active", lambda *_args: self._held_keys.clear())
        self.connect("close-request", self._close_requested)
        self.show_conversation()

    # ---- construction ------------------------------------------------------
    def _add_action(self, name: str, callback: Callable[[], None]) -> Gio.SimpleAction:
        action = Gio.SimpleAction.new(name, None)
        action.connect("activate", lambda *_args: callback())
        self.add_action(action)
        return action

    def _key_pressed(self, _keys: Gtk.EventControllerKey, _val: int, code: int, state: Gdk.ModifierType) -> bool:
        """Drop the repeats of a held key where each one would mute or unmute again."""
        if code not in self._held_keys:
            self._held_keys.add(code)
            return False
        return self.page == "conversation" and (
            bool(state & Gdk.ModifierType.CONTROL_MASK)
            or self.get_focus() in (self._mute_button, self._unmute_button)
        )

    def _build_header(self) -> Adw.HeaderBar:
        menu = Gio.Menu()
        menu.append("Settings", "app.preferences")
        menu.append("Quit", "app.quit")
        self._title = Adw.WindowTitle(title=config.APP_NAME)
        header = Adw.HeaderBar(title_widget=self._title)
        self._mute_button = Gtk.ToggleButton(
            icon_name="audio-input-microphone-symbolic", action_name="app.mute", focus_on_click=False,
            tooltip_text="Mute microphone (Ctrl+M)",
        )
        self._mute_button.update_property([Gtk.AccessibleProperty.LABEL], ["Mute microphone"])
        # Before the menu button, which keeps the first focus: a second Enter must not mute.
        header.pack_end(self._mute_button)
        header.pack_end(Gtk.MenuButton(
            icon_name="open-menu-symbolic", menu_model=menu, primary=True,
            tooltip_text="Main menu",
        ))
        return header

    def _build_busy_page(self) -> Gtk.Widget:
        box = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL, spacing=18, valign=Gtk.Align.CENTER,
            margin_start=24, margin_end=24,
        )
        box.append(Gtk.Spinner(spinning=True, width_request=32, height_request=32))
        self._busy_label = Gtk.Label(wrap=True, justify=Gtk.Justification.CENTER)
        box.append(self._busy_label)
        return box

    def _build_conversation_page(self) -> Gtk.Widget:
        page = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL, spacing=12,
            margin_top=6, margin_bottom=18, margin_start=12, margin_end=12,
        )

        # The microphone indicator keeps its place in every stage.
        self._mic_icon = Gtk.Image()
        self._mic_label = Gtk.Label(wrap=True, justify=Gtk.Justification.CENTER)
        self._mic_pill = Gtk.Box(spacing=6, halign=Gtk.Align.CENTER, css_classes=["ncv-mic-pill"])
        self._mic_pill.append(self._mic_icon)
        self._mic_pill.append(self._mic_label)
        page.append(self._mic_pill)

        self._stage_icon = Gtk.Image(pixel_size=40)
        self._spinner = Gtk.Spinner(halign=Gtk.Align.CENTER, valign=Gtk.Align.CENTER)
        self._stage_picture = Gtk.Stack(
            halign=Gtk.Align.CENTER, valign=Gtk.Align.CENTER, css_classes=["ncv-stage-icon"]
        )
        self._stage_picture.add_named(self._stage_icon, "icon")
        self._stage_picture.add_named(self._spinner, "spinner")
        self._stage_label = Gtk.Label(wrap=True)
        self._stage_hint = Gtk.Label(wrap=True, css_classes=["dim-label"])
        texts = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, valign=Gtk.Align.CENTER)
        texts.append(self._stage_label)
        texts.append(self._stage_hint)
        self._stage_box = Gtk.Box(valign=Gtk.Align.CENTER)
        self._stage_box.append(self._stage_picture)
        self._stage_box.append(texts)
        page.append(self._stage_box)

        self._transcript = Gtk.ListBox(
            selection_mode=Gtk.SelectionMode.NONE, css_classes=["ncv-transcript"]
        )
        self._scroller = Gtk.ScrolledWindow(
            child=self._transcript, vexpand=True, hscrollbar_policy=Gtk.PolicyType.NEVER
        )
        self._scroller.get_vadjustment().connect("notify::upper", self._transcript_grew)
        page.append(self._scroller)

        self._confirmation = self._build_confirmation()
        page.append(self._confirmation)

        self._unmute_button = Gtk.Button(
            label="Unmute", css_classes=["pill", "suggested-action"], halign=Gtk.Align.CENTER,
            action_name="app.mute",
        )
        page.append(self._unmute_button)
        self._start_button = Gtk.Button(
            css_classes=["pill", "suggested-action"], halign=Gtk.Align.CENTER
        )
        self._start_button.connect("clicked", lambda _button: self._on_start())
        page.append(self._start_button)
        self._stop_button = Gtk.Button(
            label="Stop (Esc)", css_classes=["pill"], halign=Gtk.Align.CENTER
        )
        self._stop_button.connect(
            "clicked", lambda _button: self._on_stop(StopSource.WINDOW_BUTTON)
        )
        page.append(self._stop_button)
        self._set_compact(False)
        return Adw.Clamp(child=page, maximum_size=640)

    def _build_confirmation(self) -> Gtk.Widget:
        card = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL, spacing=12, visible=False, css_classes=["card"]
        )
        self._confirm_prompt = Gtk.Label(
            wrap=True, wrap_mode=Pango.WrapMode.WORD_CHAR, xalign=0, css_classes=["heading"],
            margin_top=12, margin_start=12, margin_end=12,
        )
        self._confirm_actions = Gtk.ListBox(
            selection_mode=Gtk.SelectionMode.NONE, css_classes=["ncv-transcript"]
        )
        details = Gtk.ScrolledWindow(
            child=self._confirm_actions, hscrollbar_policy=Gtk.PolicyType.NEVER,
            propagate_natural_height=True, max_content_height=140,
        )
        self._cancel_button = Gtk.Button(label="Cancel")
        self._cancel_button.connect("clicked", lambda _button: self._on_confirm(False))
        self._confirm_button = Gtk.Button(label="Confirm", css_classes=["suggested-action"])
        self._confirm_button.connect("clicked", lambda _button: self._on_confirm(True))
        buttons = Gtk.Box(
            spacing=12, homogeneous=True, margin_start=12, margin_end=12, margin_bottom=12
        )
        buttons.append(self._cancel_button)
        buttons.append(self._confirm_button)
        for child in (self._confirm_prompt, details, buttons):
            card.append(child)
        return card

    # ---- pages -------------------------------------------------------------
    @property
    def page(self) -> str:
        """Name of the visible page: login, busy or conversation."""
        return self._pages.get_visible_child_name()

    def show_login(self, initial_server: str | None = None, error: AppError | None = None) -> None:
        """Ask for the account, optionally saying why."""
        self._banner.set_revealed(False)
        self._login.reset(initial_server, error)
        self._show_page("login")

    def show_busy(self, text: str) -> None:
        """Show a spinner while the account is loading or logging out."""
        self._banner.set_revealed(False)
        self._busy_label.set_label(text)
        self._show_page("busy")

    def show_conversation(self) -> None:
        """Show the conversation page in its current stage."""
        self._show_page("conversation")

    @property
    def logging_in(self) -> bool:
        """True while the user is busy in the browser."""
        return self.page == "login" and self._login.waiting

    def set_login_server(self, server: str) -> None:
        """Remember the server, so logging in again does not start with an empty address."""
        self._login.prefill(server)

    def cancel_login(self) -> None:
        """Stop waiting for the browser (app quit)."""
        self._login.cancel()

    def _show_page(self, name: str) -> None:
        self._pages.set_visible_child_name(name)
        self._refresh()

    # ---- state shown in the window -----------------------------------------
    def set_wake_word_status(self, status: WakeWordStatus) -> None:
        """Show whether the app listens for the wake word."""
        self._wake_word_status = status
        self._refresh()

    def set_muted(self, muted: bool) -> None:
        """Show whether the user muted the microphone."""
        self._muted = muted
        icon = f"{config.APP_ID}-muted-symbolic" if muted else "audio-input-microphone-symbolic"
        self._mute_button.set_icon_name(icon)
        self._mute_button.set_tooltip_text(f"{'Unmute' if muted else 'Mute'} microphone (Ctrl+M)")
        self._refresh()
        if self._stage not in (*_SILENT_STAGES, Stage.MUTED):  # the stage "Muted" is announced by itself
            text = "Microphone muted" if muted else "Microphone no longer muted"
            self._say(text, Gtk.AccessibleAnnouncementPriority.MEDIUM)

    def set_shortcut(self, binding: str | None) -> None:
        """Tell the window which shortcut is installed, so its hint is true."""
        self._shortcut = None
        if binding:
            ok, key, modifiers = Gtk.accelerator_parse(binding)
            if ok:
                self._shortcut = Gtk.accelerator_get_label(key, modifiers)
        self._refresh()

    def _refresh(self) -> None:
        info = config.STAGES[self._stage]
        active = self._stage in _ACTIVE_STAGES
        if self.page != "conversation":
            self.set_title(config.APP_NAME)
            self._title.set_subtitle("")
        else:
            suffix = " (microphone on)" if info.mic_on else ""
            self.set_title(f"{config.APP_NAME} – {info.title}{suffix}")
            self._title.set_subtitle(info.title)

        self._stage_label.set_label(info.title)
        hint = self._idle_hint() if self._stage is Stage.IDLE else info.subtitle
        self._stage_hint.set_label(hint)
        self._stage_hint.set_visible(bool(hint))
        waiting = self._stage in _WAITING_STAGES
        self._stage_icon.set_from_icon_name(info.icon_name)
        self._stage_picture.set_visible_child_name("spinner" if waiting else "icon")
        self._spinner.set_spinning(waiting)
        _set_class(self._stage_picture, "mic-on", info.mic_on)
        _set_class(self._stage_picture, "hearing", info.mic_on and self._speech_detected)

        wake_word = not active and self._wake_word_status is WakeWordStatus.LISTENING
        if info.mic_on:
            icon, text = "audio-input-microphone-symbolic", "Microphone on"
        elif self._muted:
            icon, text = f"{config.APP_ID}-muted-symbolic", "Microphone muted"
        elif wake_word:
            icon = f"{config.APP_ID}-wakeword-symbolic"
            text = "Listening for “Hey Nextcloud” (on this device)"
        else:
            icon, text = "microphone-sensitivity-muted-symbolic", "Microphone off"
        self._mic_icon.set_from_icon_name(icon)
        self._mic_label.set_label(text)
        _set_class(self._mic_pill, "mic-on", info.mic_on)
        _set_class(self._mic_pill, "wake-word", wake_word)

        self._start_button.set_label("Try Again" if self._stage is Stage.ERROR else "Start")
        self._start_button.set_visible(not active)
        self._unmute_button.set_visible(self._stage is Stage.MUTED)
        self._mute_button.set_visible(self.page == "conversation")
        self._stop_button.set_visible(active and self._stage is not Stage.CONFIRMING)

    def _idle_hint(self) -> str:
        if self._shortcut:
            return f"Press {self._shortcut} to start talking."
        return "Press Start to talk. You can set up a keyboard shortcut in Settings."

    def _set_compact(self, compact: bool) -> None:
        """Large and centred on an empty page, a slim row above a transcript."""
        self._scroller.set_visible(compact)
        self._stage_box.set_vexpand(not compact)
        self._stage_box.set_spacing(12 if compact else 18)
        self._stage_box.set_orientation(
            Gtk.Orientation.HORIZONTAL if compact else Gtk.Orientation.VERTICAL
        )
        _set_class(self._stage_box, "ncv-compact", compact)
        self._stage_icon.set_pixel_size(24 if compact else 40)
        size = 20 if compact else 36
        self._spinner.set_size_request(size, size)
        self._stage_label.set_css_classes(["title-3" if compact else "title-1"])
        for label in (self._stage_label, self._stage_hint):
            label.set_xalign(0 if compact else 0.5)
            label.set_justify(Gtk.Justification.LEFT if compact else Gtk.Justification.CENTER)

    # ---- transcript --------------------------------------------------------
    def _add_message(self, text: str, who: str) -> None:
        mine = who == "user"
        label = Gtk.Label(
            label=text, wrap=True, wrap_mode=Pango.WrapMode.WORD_CHAR, xalign=0, selectable=True,
            css_classes=["ncv-bubble", who],
            halign=Gtk.Align.END if mine else Gtk.Align.START,
            margin_start=40 if mine else 0, margin_end=0 if mine else 40,
        )
        speaker = "You" if mine else "Assistant"
        row = Gtk.ListBoxRow(child=label, activatable=False, focusable=False)
        row.update_property([Gtk.AccessibleProperty.LABEL], [f"{speaker}: {text}"])
        self._transcript.append(row)
        self._message_count += 1
        self._set_compact(True)

    def _transcript_grew(self, *_args: object) -> None:
        GLib.idle_add(self._scroll_to_latest)

    def _scroll_to_latest(self) -> bool:
        """Show the newest message from its first line."""
        row = self._transcript.get_last_child()
        if row is not None:
            ok, bounds = row.compute_bounds(self._transcript)
            if ok:
                self._scroller.get_vadjustment().set_value(bounds.get_y())
        return GLib.SOURCE_REMOVE

    # ---- ConversationObserver ----------------------------------------------
    def conversation_started(self, source: StartSource) -> None:
        for dialog in list(self.get_dialogs()):  # they would cover the microphone indicator
            dialog.force_close()
        self._transcript.remove_all()
        self._message_count = 0
        self._set_compact(False)
        self._banner.set_revealed(False)
        self.confirmation_hidden()
        self.show_conversation()

    def stage_changed(self, stage: Stage, speech_detected: bool) -> None:
        changed = stage is not self._stage
        self._stage = stage
        self._speech_detected = speech_detected
        self._refresh()
        if changed:
            # A held or repeated Enter key must not press the button that appears next.
            self.set_focus(None)
            if stage not in _SILENT_STAGES:
                self._say(config.STAGES[stage].title, Gtk.AccessibleAnnouncementPriority.MEDIUM)

    def user_text(self, text: str) -> None:
        self._add_message(text, "user")

    def assistant_text(self, text: str) -> None:
        self._add_message(readable(text), "assistant")

    def confirmation_requested(self, prompt: str, actions: tuple[PendingAction, ...]) -> None:
        self._confirm_prompt.set_label(prompt)
        self._confirm_actions.remove_all()
        for action in actions:
            self._confirm_actions.append(Adw.ActionRow(
                use_markup=False, activatable=False,
                title=action_title(action.name),
                subtitle=_describe_arguments(action),
            ))
        self._confirmation.set_visible(True)
        self._confirm_action.set_enabled(True)
        self.set_default_widget(self._confirm_button)
        self._confirm_button.grab_focus()
        self._say(prompt, Gtk.AccessibleAnnouncementPriority.HIGH)

    def confirmation_hidden(self) -> None:
        self._confirm_action.set_enabled(False)
        self.set_default_widget(None)
        self._confirmation.set_visible(False)

    def error(self, error: AppError) -> None:
        self._banner.set_title(error.message)
        can_log_in = error.kind in (ErrorKind.AUTH, ErrorKind.NOT_LOGGED_IN)
        self._banner.set_button_label("Log in" if can_log_in else None)
        self._banner.set_revealed(True)
        self._say(error.message, Gtk.AccessibleAnnouncementPriority.HIGH)

    def conversation_ended(self, reason: EndReason, error: AppError | None) -> None:
        self.confirmation_hidden()

    def _say(self, text: str, priority: Gtk.AccessibleAnnouncementPriority) -> None:
        a11y.announce(self, text, priority)

    # ---- keys and closing --------------------------------------------------
    def _escape(self) -> None:
        """Esc always stops a running conversation. Otherwise a dialog closes first."""
        dialog = self.get_visible_dialog()
        if dialog is not None and self._stage not in _ACTIVE_STAGES:
            dialog.close()
            return
        if self.page == "login":
            self._login.cancel()
        self._on_stop(StopSource.ESCAPE)
        if self._stage is Stage.ERROR:
            self._banner.set_revealed(False)
            self.stage_changed(Stage.IDLE, False)

    def _enter(self) -> None:
        """Enter confirms, unless the keyboard focus is on another button."""
        focus = self.get_focus()
        if isinstance(focus, Gtk.Button) and focus is not self._confirm_button:
            focus.emit("clicked")
            return
        self._on_confirm(True)

    def _close_requested(self, _window: Gtk.Window) -> bool:
        if self._stage is not Stage.IDLE:  # after an error, a phrase may still be playing
            self._on_stop(StopSource.WINDOW_CLOSE)
        self.set_visible(False)
        return True
