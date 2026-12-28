# SPDX-License-Identifier: AGPL-3.0-or-later
"""The conversation window and the login page, with real key presses where keys matter."""

from __future__ import annotations

import ctypes
import ctypes.util
import time
from types import SimpleNamespace

import pytest

from nc_voice import config
from nc_voice.types import (
    AppError,
    Credentials,
    EndReason,
    ErrorKind,
    PendingAction,
    ServerPart,
    Stage,
    StartSource,
    StopSource,
    WakeWordStatus,
)

pytestmark = pytest.mark.gtk

LOGIN_URL = "https://cloud.example.com/login/v2/flow/abc"
CREDENTIALS = Credentials("https://cloud.example.com", "alice@example.com", "secret", "alice")
ACTIONS = (
    PendingAction("Send Talk message", None, {"to": "Eva", "message": "Hello <b>Eva</b>"}, {}),
    PendingAction(" ", None, {}, {}),
)


def iterate(condition=lambda: False, timeout: float = 5.0) -> bool:
    """Run the main loop until ``condition`` holds."""
    from gi.repository import GLib

    end = time.monotonic() + timeout
    while not condition():
        if time.monotonic() > end:
            return False
        GLib.MainContext.default().iteration(False)
        time.sleep(0.002)
    return True


class FakeAccount:
    """Records logins; the test plays the server and the user."""

    def __init__(self) -> None:
        self.logins: list[SimpleNamespace] = []

    def begin_login(self, server, on_open_url, on_done):
        login = SimpleNamespace(
            server=server, open_url=on_open_url, done=on_done, cancelled=False
        )

        def cancel():
            login.cancelled = True
            on_done(None, None)

        login.cancel = cancel
        self.logins.append(login)
        return login


@pytest.fixture(scope="module")
def application():
    from gi.repository import Adw, Gio

    app = Adw.Application(
        application_id="io.github.funana777.NCVoice.Test", flags=Gio.ApplicationFlags.NON_UNIQUE
    )
    app.register(None)
    app.set_accels_for_action("win.stop", ["Escape"])
    app.set_accels_for_action("win.confirm", ["Return", "KP_Enter"])
    return app


@pytest.fixture
def ui(application, monkeypatch):
    from gi.repository import Gtk

    from nc_voice.ui.window import ConversationWindow

    # Never start a real browser from a test.
    monkeypatch.setattr(Gtk.UriLauncher, "launch", lambda *_args: None)
    log: list = []
    account = FakeAccount()
    window = ConversationWindow(
        application, account=account,
        on_logged_in=lambda credentials: log.append(("logged_in", credentials)),
        on_confirm=lambda yes: log.append(("confirm", yes)),
        on_start=lambda: log.append("start"),
        on_stop=lambda source: log.append(("stop", source)),
    )
    yield SimpleNamespace(window=window, log=log, account=account)
    window.destroy()
    iterate(timeout=0.05)


def walk(widget):
    yield widget
    child = widget.get_first_child()
    while child:
        yield from walk(child)
        child = child.get_next_sibling()


def shown_texts(widget) -> list[str]:
    from gi.repository import Gtk

    return [w.get_label() for w in walk(widget) if isinstance(w, Gtk.Label) and w.get_mapped()]


def button(widget, label: str):
    from gi.repository import Gtk

    return next(
        w for w in walk(widget)
        if isinstance(w, Gtk.Button) and w.get_label() == label and w.get_mapped()
    )


def present(window) -> None:
    window.present()
    assert iterate(window.get_mapped)
    iterate(timeout=0.1)


# ---- stages ----------------------------------------------------------------
def test_every_stage_shows_its_name(ui):
    present(ui.window)
    for stage, info in config.STAGES.items():
        ui.window.stage_changed(stage, False)
        texts = shown_texts(ui.window)
        assert texts.count(info.title) >= 2, stage  # header and stage label
        assert ui.window.get_title().startswith(f"NC Voice – {info.title}")


def test_microphone_indicator_only_while_listening(ui):
    present(ui.window)
    for stage in Stage:
        ui.window.stage_changed(stage, False)
        on = stage is Stage.LISTENING
        assert ("Microphone on" in shown_texts(ui.window)) == on
        assert ("Microphone off" in shown_texts(ui.window)) == (not on)
        assert ui.window.get_title().endswith("(microphone on)") == on


def test_wake_word_is_never_shown_as_microphone_off(ui):
    present(ui.window)
    text = "Listening for “Hey Nextcloud” (on this device)"
    ui.window.set_wake_word_status(WakeWordStatus.LISTENING)
    assert text in shown_texts(ui.window)
    assert "Microphone off" not in shown_texts(ui.window)
    ui.window.set_wake_word_status(WakeWordStatus.PAUSED)
    assert text not in shown_texts(ui.window)
    assert "Microphone off" in shown_texts(ui.window)


def test_start_and_stop_buttons(ui):
    present(ui.window)
    button(ui.window, "Start").emit("clicked")
    ui.window.stage_changed(Stage.SPEAKING, False)
    assert "Start" not in shown_texts(ui.window)
    button(ui.window, "Stop (Esc)").emit("clicked")
    assert ui.log == ["start", ("stop", StopSource.WINDOW_BUTTON)]
    ui.window.stage_changed(Stage.ERROR, False)
    assert "Try Again" in shown_texts(ui.window)


def test_idle_hint_names_only_an_installed_shortcut(ui):
    present(ui.window)
    assert any("set up a keyboard shortcut" in t for t in shown_texts(ui.window))
    ui.window.set_shortcut("<Control><Super>space")
    assert "Press Ctrl+Super+Space to start talking." in shown_texts(ui.window)
    ui.window.set_shortcut(None)
    assert not any("Super" in t for t in shown_texts(ui.window))


# ---- transcript ------------------------------------------------------------
def test_transcript_shows_plain_text_and_is_cleared_by_a_new_conversation(ui):
    present(ui.window)
    ui.window.conversation_started(StartSource.HOTKEY)
    ui.window.user_text("Is 1 < 2 & true?")
    ui.window.assistant_text("<b>Yes</b>")
    iterate(timeout=0.05)
    texts = shown_texts(ui.window)
    assert texts.index("Is 1 < 2 & true?") < texts.index("<b>Yes</b>")
    ui.window.conversation_started(StartSource.HOTKEY)
    iterate(timeout=0.05)
    assert "<b>Yes</b>" not in shown_texts(ui.window)


def test_answers_are_shown_without_markdown(ui):
    present(ui.window)
    ui.window.conversation_started(StartSource.HOTKEY)
    ui.window.user_text("Say **hi**")
    ui.window.assistant_text("**Documents** & `<i>x</i>`: [open](https://cloud.example.com/f/1)")
    iterate(timeout=0.05)
    texts = shown_texts(ui.window)
    assert "Documents & <i>x</i>: open (https://cloud.example.com/f/1)" in texts
    assert "Say **hi**" in texts  # the user's own words stay


def test_newest_message_is_scrolled_into_view(ui):
    from gi.repository import Gtk

    present(ui.window)
    for number in range(15):
        ui.window.assistant_text(f"Answer {number}. " + "word " * 40)
    listbox = next(w for w in walk(ui.window) if isinstance(w, Gtk.ListBox) and w.get_mapped())
    scroller = listbox.get_ancestor(Gtk.ScrolledWindow)
    adjustment = scroller.get_vadjustment()

    def at_last() -> bool:
        top = listbox.get_last_child().compute_bounds(listbox)[1].get_y()
        bottom = adjustment.get_upper() - adjustment.get_page_size()
        return top > 0 and abs(adjustment.get_value() - min(top, bottom)) < 2

    assert iterate(at_last)


# ---- confirmation ----------------------------------------------------------
def ask(window) -> None:
    window.conversation_started(StartSource.HOTKEY)
    window.stage_changed(Stage.CONFIRMING, False)
    window.confirmation_requested("The Assistant wants to: x. Confirm?", ACTIONS)
    iterate(timeout=0.05)


def test_confirmation_shows_what_will_happen(ui):
    present(ui.window)
    ask(ui.window)
    texts = shown_texts(ui.window)
    assert "The Assistant wants to: x. Confirm?" in texts
    assert "Send Talk message" in texts and config.CONFIRM_ACTION_FALLBACK in texts
    assert "to: Eva\nmessage: Hello <b>Eva</b>" in texts
    button(ui.window, "Cancel").emit("clicked")
    button(ui.window, "Confirm").emit("clicked")
    assert ui.log == [("confirm", False), ("confirm", True)]
    ui.window.confirmation_hidden()
    assert "Send Talk message" not in shown_texts(ui.window)


def test_raw_tool_name_is_readable(ui):
    present(ui.window)
    ui.window.confirmation_requested("Confirm?", (PendingAction("create_public_sharing_link", None, {}, {}),))
    iterate(timeout=0.05)
    assert "Create public sharing link" in shown_texts(ui.window)


def test_confirm_action_only_while_asked(ui):
    present(ui.window)
    action = ui.window.lookup_action("confirm")
    assert not action.get_enabled()
    ask(ui.window)
    assert action.get_enabled()
    ui.window.confirmation_hidden()
    assert not action.get_enabled()
    ask(ui.window)
    ui.window.conversation_ended(EndReason.CONFIRM_TIMEOUT, None)
    assert not action.get_enabled()


# ---- errors ----------------------------------------------------------------
def test_missing_parts_are_named_without_a_button(ui):
    present(ui.window)
    message = config.missing_parts_message((ServerPart.TEXT_TO_SPEECH,))
    ui.window.error(AppError(ErrorKind.MISSING_PARTS, message))
    iterate(timeout=0.4)
    assert "Text to speech is not set up on your server." in shown_texts(ui.window)
    assert "Log in" not in shown_texts(ui.window)


def test_auth_error_leads_to_the_login_page(ui):
    present(ui.window)
    ui.window.error(AppError(ErrorKind.AUTH, "Your login is no longer valid."))
    iterate(timeout=0.4)
    ui.window._banner.emit("button-clicked")
    assert ui.window.page == "login"
    ui.window.conversation_started(StartSource.HOTKEY)
    assert ui.window.page == "conversation"


# ---- closing ---------------------------------------------------------------
@pytest.mark.parametrize("stage", list(Stage))
def test_closing_hides_the_window_and_ends_a_running_conversation(ui, stage):
    present(ui.window)
    ui.window.stage_changed(stage, False)
    ui.window.close()
    assert not ui.window.get_visible()
    running = stage is not Stage.IDLE  # after an error, a phrase may still be playing
    assert ui.log == ([("stop", StopSource.WINDOW_CLOSE)] if running else [])
    ui.window.present()  # the same window can be shown again
    assert ui.window.get_visible()


# ---- login page ------------------------------------------------------------
def test_login_needs_a_server_address(ui):
    ui.window.show_login()
    present(ui.window)
    login_button = button(ui.window, "Log in with browser")
    assert not login_button.get_sensitive()
    ui.window._login._server.set_text("  ")
    assert not login_button.get_sensitive()
    ui.window._login._server.set_text(" cloud.example.com ")
    assert login_button.get_sensitive()
    login_button.emit("clicked")
    assert [login.server for login in ui.account.logins] == ["cloud.example.com"]


def start_login(ui):
    ui.window.show_login("https://cloud.example.com")
    present(ui.window)
    button(ui.window, "Log in with browser").emit("clicked")
    login = ui.account.logins[-1]
    login.open_url(LOGIN_URL)
    iterate(timeout=0.3)
    return login


def test_login_link_is_always_visible_and_success_is_reported(ui):
    login = start_login(ui)
    assert LOGIN_URL in shown_texts(ui.window)
    assert "Copy link" in shown_texts(ui.window)
    login.done(CREDENTIALS, None)
    assert ui.log == [("logged_in", CREDENTIALS)]


def test_login_error_is_shown_with_a_certificate_hint(ui):
    login = start_login(ui)
    login.done(None, AppError(ErrorKind.TLS, config.ERROR_MESSAGES[ErrorKind.TLS]))
    iterate(timeout=0.3)
    assert any(
        config.ERROR_MESSAGES[ErrorKind.TLS] in t and "certificate file in Settings" in t
        for t in shown_texts(ui.window)
    )
    assert ui.log == []


def test_late_result_of_a_cancelled_login_is_ignored(ui):
    login = start_login(ui)
    button(ui.window, "Cancel").emit("clicked")
    assert login.cancelled and not ui.window._login.waiting
    login.done(CREDENTIALS, None)
    login.open_url(LOGIN_URL)
    assert ui.log == [] and not ui.window._login.waiting


# ---- real keys -------------------------------------------------------------
class Keyboard:
    """Types into the window through the X server (XTEST), like a person does."""

    KEYS = {"Escape": 0xFF1B, "Return": 0xFF0D, "Tab": 0xFF09, "F10": 0xFFC7}

    def __init__(self, window) -> None:
        names = [ctypes.util.find_library(n) for n in ("X11", "Xtst")]
        if None in names:
            pytest.skip("needs libX11 and libXtst")
        try:
            import gi

            gi.require_version("GdkX11", "4.0")
            from gi.repository import GdkX11
        except (ImportError, ValueError):
            pytest.skip("needs the GdkX11 typelib")
        surface = window.get_surface()
        if not isinstance(surface, GdkX11.X11Surface):
            pytest.skip("needs X11")
        self.x11, self.xtst = (ctypes.CDLL(n) for n in names)
        self.x11.XOpenDisplay.restype = ctypes.c_void_p
        self.display = ctypes.c_void_p(self.x11.XOpenDisplay(None))
        self.x11.XSetInputFocus(self.display, ctypes.c_ulong(surface.get_xid()), 1, 0)
        self.x11.XSync(self.display, 0)
        assert iterate(window.is_active), "the window did not get the keyboard focus"

    def press(self, name: str) -> None:
        code = self.x11.XKeysymToKeycode(self.display, ctypes.c_ulong(self.KEYS[name]))
        for down in (1, 0):
            self.xtst.XTestFakeKeyEvent(self.display, code, down, 0)
        self.x11.XSync(self.display, 0)
        iterate(timeout=0.15)

    def close(self) -> None:
        self.x11.XCloseDisplay(self.display)


@pytest.fixture
def keyboard(ui):
    present(ui.window)
    keys = Keyboard(ui.window)
    yield keys
    keys.close()


@pytest.mark.parametrize("stage", list(Stage))
def test_escape_stops_in_every_stage(ui, keyboard, stage):
    ui.window.conversation_started(StartSource.HOTKEY)
    ui.window.assistant_text("An answer")
    ui.window.stage_changed(stage, False)
    if stage is Stage.CONFIRMING:
        ui.window.confirmation_requested("Confirm?", ACTIONS)
    keyboard.press("Escape")
    assert ui.log == [("stop", StopSource.ESCAPE)]


def test_escape_closes_the_menu_then_stops(ui, keyboard):
    ui.window.stage_changed(Stage.LISTENING, False)
    keyboard.press("F10")
    assert "Quit" in shown_texts(ui.window)
    keyboard.press("Escape")
    iterate(timeout=0.3)
    assert "Quit" not in shown_texts(ui.window)
    keyboard.press("Escape")
    assert ui.log == [("stop", StopSource.ESCAPE)]


def test_escape_clears_an_error(ui, keyboard):
    ui.window.stage_changed(Stage.ERROR, False)
    ui.window.error(AppError(ErrorKind.NETWORK, "Cannot reach your Nextcloud server."))
    keyboard.press("Escape")
    iterate(timeout=0.4)
    assert "Ready" in shown_texts(ui.window)
    assert "Cannot reach your Nextcloud server." not in shown_texts(ui.window)


def test_escape_cancels_a_waiting_login(ui, keyboard):
    login = start_login(ui)
    keyboard.press("Escape")
    assert login.cancelled


def test_escape_closes_a_dialog_first(ui, keyboard):
    from gi.repository import Adw

    dialog = Adw.AlertDialog(heading="Question?")
    dialog.add_response("cancel", "Cancel")
    dialog.present(ui.window)
    iterate(timeout=0.3)
    keyboard.press("Escape")
    assert iterate(lambda: ui.window.get_visible_dialog() is None)
    assert ui.log == []


def test_enter_confirms_only_while_asked(ui, keyboard):
    ui.window.stage_changed(Stage.LISTENING, False)
    keyboard.press("Return")
    assert ui.log == []
    ask(ui.window)
    keyboard.press("Return")
    assert ui.log == [("confirm", True)]


def test_enter_on_cancel_does_not_confirm(ui, keyboard):
    ask(ui.window)
    button(ui.window, "Cancel").grab_focus()
    keyboard.press("Return")
    iterate(lambda: ui.log, 1)
    assert ui.log == [("confirm", False)]


def test_second_enter_after_confirming_does_not_stop(ui, keyboard):
    ask(ui.window)
    keyboard.press("Return")
    ui.window.confirmation_hidden()
    ui.window.stage_changed(Stage.THINKING, False)
    keyboard.press("Return")
    assert ui.log == [("confirm", True)]


# ---- a new conversation and open dialogs -----------------------------------
def test_a_new_conversation_closes_a_dialog_over_the_microphone_state(ui):
    from gi.repository import Adw, Gtk

    present(ui.window)
    Adw.Dialog(child=Gtk.Label(label="Settings")).present(ui.window)
    iterate(timeout=0.2)
    assert ui.window.get_visible_dialog() is not None
    ui.window.conversation_started(StartSource.WAKE_WORD)
    assert iterate(lambda: ui.window.get_visible_dialog() is None)


def test_a_new_conversation_closes_every_dialog(ui):
    from gi.repository import Adw, Gtk

    present(ui.window)
    for text in ("Settings", "Question"):
        Adw.Dialog(child=Gtk.Label(label=text)).present(ui.window)
        iterate(timeout=0.2)
    ui.window.conversation_started(StartSource.WAKE_WORD)
    assert iterate(lambda: ui.window.get_visible_dialog() is None)


def test_escape_stops_a_conversation_also_under_a_dialog(ui):
    from gi.repository import Adw, Gtk

    present(ui.window)
    ui.window.stage_changed(Stage.LISTENING, False)
    Adw.Dialog(child=Gtk.Label(label="Late question")).present(ui.window)
    iterate(timeout=0.2)
    ui.window.activate_action("win.stop", None)
    assert ui.log == [("stop", StopSource.ESCAPE)]


# ---- screen reader ---------------------------------------------------------
@pytest.fixture
def spoken(monkeypatch):
    """What a screen reader would say. Checked at GTK's own function."""
    from gi.repository import Gtk

    said = []
    real_context = SimpleNamespace(__gtype__=SimpleNamespace(name="GtkAtSpiContext"))
    monkeypatch.setattr(Gtk.Accessible, "get_at_context", lambda _self: real_context)
    monkeypatch.setattr(Gtk.Accessible, "announce", lambda _self, text, _priority: said.append(text))
    return said


def test_nothing_is_spoken_into_the_microphone(ui, spoken):
    ui.window.stage_changed(Stage.STARTING, False)
    ui.window.set_muted(True)
    ui.window.set_muted(False)
    ui.window.stage_changed(Stage.LISTENING, False)
    ui.window.stage_changed(Stage.LISTENING, True)
    ui.window.set_muted(True)
    assert spoken == []
    ui.window.stage_changed(Stage.THINKING, False)
    assert spoken == ["Thinking"]


def test_mute_is_spoken_when_nothing_records(ui, spoken):
    ui.window.set_muted(True)
    ui.window.set_muted(False)
    ui.window.stage_changed(Stage.MUTED, False)
    assert spoken == ["Microphone muted", "Microphone no longer muted", "Muted"]


def test_mute_button_is_crossed_out_only_while_muted(ui):
    button = ui.window._mute_button
    looks = []
    for muted in (False, True, False):
        ui.window.set_muted(muted)
        looks.append((button.get_icon_name(), button.get_tooltip_text()))
    assert looks[0] == looks[2] == ("audio-input-microphone-symbolic", "Mute microphone (Ctrl+M)")
    assert looks[1] == (f"{config.APP_ID}-muted-symbolic", "Unmute microphone (Ctrl+M)")


def test_a_held_key_mutes_only_once(ui):
    from gi.repository import Gdk, Gio

    application = ui.window.get_application()
    application.add_action(Gio.SimpleAction.new("mute", None))  # without it, the button is off
    present(ui.window)
    ctrl, none = Gdk.ModifierType.CONTROL_MASK, Gdk.ModifierType(0)

    def press(state):
        return ui.window._keys.emit("key-pressed", Gdk.KEY_m, 58, state)

    ui.window._held_keys.clear()
    assert [press(ctrl) for _ in range(3)] == [False, True, True]
    ui.window._keys.emit("key-released", Gdk.KEY_m, 58, ctrl)
    assert not press(ctrl)
    assert not press(none)  # other held keys repeat as usual
    ui.window._mute_button.grab_focus()
    assert press(none)
    application.remove_action("mute")


def test_mute_button_never_gets_the_focus_by_itself(ui):
    present(ui.window)
    ui.window._start_button.grab_focus()
    ui.window.stage_changed(Stage.STARTING, False)
    iterate(timeout=0.4)
    assert ui.window.get_focus() not in (ui.window._mute_button, ui.window._unmute_button)
    assert not ui.window._mute_button.get_focus_on_click()


def test_login_steps_and_errors_are_spoken(ui, spoken):
    login = start_login(ui)
    assert spoken == ["Continue in your browser…"]
    login.done(None, AppError(ErrorKind.NETWORK, "Cannot reach your Nextcloud server."))
    assert spoken[1:] == ["Cannot reach your Nextcloud server."]


def test_screen_reader_setting_is_optional(monkeypatch):
    from nc_voice.ui import a11y

    monkeypatch.setattr(a11y, "_SCHEMA", "org.example.missing")
    assert a11y.screen_reader_on() is False
