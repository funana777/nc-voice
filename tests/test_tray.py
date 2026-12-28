# SPDX-License-Identifier: AGPL-3.0-or-later
"""The tray icon, seen from the side of the desktop: a fake watcher on a second connection."""

from __future__ import annotations

import time
from types import SimpleNamespace

import pytest
from gi.repository import Gio, GLib

from nc_voice import config
from nc_voice.tray import ITEM_IFACE, ITEM_PATH, MENU_IFACE, MENU_PATH, TrayIcon, TrayMenuItem
from nc_voice.types import TrayState

pytestmark = pytest.mark.dbus

WATCHER = "org.kde.StatusNotifierWatcher"
WATCHER_XML = f"""<node><interface name="{WATCHER}">
<method name="RegisterStatusNotifierItem"><arg name="service" type="s" direction="in"/></method>
</interface></node>"""


def connect() -> Gio.DBusConnection:
    """A private connection, so the desktop side and the app side are separate peers."""
    address = Gio.dbus_address_get_for_bus_sync(Gio.BusType.SESSION, None)
    flags = (
        Gio.DBusConnectionFlags.AUTHENTICATION_CLIENT
        | Gio.DBusConnectionFlags.MESSAGE_BUS_CONNECTION
    )
    return Gio.DBusConnection.new_for_address_sync(address, flags, None, None)


def wait_for(condition, timeout: float = 5.0) -> None:
    end = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < end, "timed out"
        GLib.MainContext.default().iteration(False)
        time.sleep(0.002)


class Desktop:
    """What gnome-shell's tray extension does."""

    def __init__(self) -> None:
        self.conn = connect()
        self.items: list[tuple[str, str]] = []
        self.signals: list[tuple[str, tuple]] = []
        self._object = 0
        self.conn.signal_subscribe(
            None, None, None, None, None, Gio.DBusSignalFlags.NONE,
            lambda _c, _s, _p, _i, name, args: self.signals.append((name, args.unpack())),
        )

    def _register(self, _conn, sender, _path, _iface, _method, args, invocation) -> None:
        self.items.append((sender, args.unpack()[0]))
        invocation.return_value(None)

    def start_watcher(self) -> None:
        interface = Gio.DBusNodeInfo.new_for_xml(WATCHER_XML).interfaces[0]
        self._object = self.conn.register_object(
            "/StatusNotifierWatcher", interface, self._register, None, None
        )
        self._bus("RequestName", GLib.Variant("(su)", (WATCHER, 0)))

    def stop_watcher(self) -> None:
        self._bus("ReleaseName", GLib.Variant("(s)", (WATCHER,)))
        self.conn.unregister_object(self._object)

    def _bus(self, method: str, args: GLib.Variant) -> None:
        self.call("org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus",
                  method, args)

    def call(self, bus: str, path: str, iface: str, method: str, args: GLib.Variant | None):
        """Call without blocking the main loop: the tray answers from the same thread."""
        done: list = []

        def finished(conn, result):
            try:
                done.append(conn.call_finish(result).unpack())
            except GLib.Error as error:
                done.append(error)

        self.conn.call(bus, path, iface, method, args, None, Gio.DBusCallFlags.NONE, 5000, None,
                       finished)
        wait_for(lambda: done)
        if isinstance(done[0], GLib.Error):
            raise done[0]
        return done[0]


@pytest.fixture
def desk():
    desktop = Desktop()
    app = connect()
    log: list = []
    tray = TrayIcon(
        app, icon_theme_path="/icons",
        items=[
            TrayMenuItem(1, "Start conversation", lambda: log.append("toggle")),
            TrayMenuItem(2, "Show window", lambda: log.append("show")),
            TrayMenuItem(3, "", None, separator=True),
            TrayMenuItem(4, "Settings", lambda: log.append("settings")),
            TrayMenuItem(5, "Quit", lambda: log.append("quit")),
        ],
        on_activate=lambda token: log.append(("activate", token)),
        on_registered_changed=lambda on: log.append(("registered", on)),
    )
    bus = app.get_unique_name()
    yield SimpleNamespace(
        desktop=desktop, tray=tray, log=log, bus=bus,
        item=lambda method, args=None: desktop.call(bus, ITEM_PATH, ITEM_IFACE, method, args),
        menu=lambda method, args=None: desktop.call(bus, MENU_PATH, MENU_IFACE, method, args),
        properties=lambda: desktop.call(
            bus, ITEM_PATH, "org.freedesktop.DBus.Properties", "GetAll",
            GLib.Variant("(s)", (ITEM_IFACE,)),
        )[0],
    )
    tray.stop()
    app.close_sync(None)
    desktop.conn.close_sync(None)


def test_works_without_a_watcher(desk):
    desk.tray.start()
    desk.tray.set_state(TrayState.MIC_ON)
    desk.tray.set_item_label(1, "Stop conversation")
    assert desk.properties()["Status"] == "NeedsAttention"
    assert not desk.tray.registered and desk.log == []


def test_registers_and_registers_again_after_a_shell_restart(desk):
    desk.tray.start()
    desk.desktop.start_watcher()
    wait_for(lambda: desk.tray.registered)
    assert desk.desktop.items == [(desk.bus, ITEM_PATH)]
    desk.desktop.stop_watcher()
    wait_for(lambda: not desk.tray.registered)
    desk.desktop.start_watcher()
    wait_for(lambda: desk.tray.registered)
    assert desk.desktop.items == [(desk.bus, ITEM_PATH)] * 2
    assert desk.log == [("registered", True), ("registered", False), ("registered", True)]


def test_menu_layout_and_clicks(desk):
    desk.tray.start()
    _revision, (root, _props, children) = desk.menu(
        "GetLayout", GLib.Variant("(iias)", (0, -1, []))
    )
    assert root == 0
    assert [(i, p.get("label", p.get("type"))) for i, p, _ in children] == [
        (1, "Start conversation"), (2, "Show window"), (3, "separator"), (4, "Settings"),
        (5, "Quit"),
    ]
    for item in (1, 3, 5):
        desk.menu("Event", GLib.Variant("(isvu)", (item, "clicked", GLib.Variant("i", 0), 0)))
    desk.menu("Event", GLib.Variant("(isvu)", (4, "hovered", GLib.Variant("i", 0), 0)))
    wait_for(lambda: "quit" in desk.log)
    assert desk.log == ["toggle", "quit"]


def test_event_group_reports_unknown_items(desk):
    desk.tray.start()
    nothing = GLib.Variant("i", 0)
    events = [(2, "clicked", nothing, 0), (99, "clicked", nothing, 0)]
    assert desk.menu("EventGroup", GLib.Variant("(a(isvu))", (events,))) == ([99],)
    wait_for(lambda: desk.log)
    assert desk.log == ["show"]


def test_unknown_menu_item_is_an_error(desk):
    desk.tray.start()
    with pytest.raises(GLib.Error):
        desk.menu("GetLayout", GLib.Variant("(iias)", (99, -1, [])))


def test_new_label_reaches_the_desktop(desk):
    desk.tray.start()
    desk.tray.set_item_label(1, "Stop conversation")
    wait_for(lambda: any(n == "ItemsPropertiesUpdated" for n, _ in desk.desktop.signals))
    assert desk.menu("GetProperty", GLib.Variant("(is)", (1, "label"))) == ("Stop conversation",)


def test_activate_passes_the_token_once(desk):
    desk.tray.start()
    position = GLib.Variant("(ii)", (10, 10))
    desk.item("ProvideXdgActivationToken", GLib.Variant("(s)", ("token-1",)))
    desk.item("Activate", position)
    desk.item("Activate", position)
    wait_for(lambda: len(desk.log) == 2)
    assert desk.log == [("activate", "token-1"), ("activate", None)]


def test_menu_click_can_use_the_token(desk):
    desk.tray.start()
    desk.item("ProvideXdgActivationToken", GLib.Variant("(s)", ("token-2",)))
    assert desk.tray.take_activation_token() == "token-2"
    assert desk.tray.take_activation_token() is None


@pytest.mark.parametrize("state", [TrayState.WAKE_WORD, TrayState.MIC_ON, TrayState.BUSY, TrayState.MUTED])
def test_state_changes_icon_status_and_tooltip(desk, state):
    desk.tray.start()
    desk.tray.set_state(state)
    icon, status, tooltip = config.TRAY[state]
    wait_for(lambda: ("NewStatus", (status,)) in desk.desktop.signals)
    names = [name for name, _ in desk.desktop.signals]
    assert "NewIcon" in names and "NewToolTip" in names
    properties = desk.properties()
    assert properties["IconName"] == properties["AttentionIconName"] == icon
    assert properties["Status"] == status
    assert properties["ToolTip"][2] == tooltip
    assert properties["IconThemePath"] == "/icons"


def test_microphone_states_look_different():
    icons = [config.TRAY[s][0] for s in (TrayState.IDLE, TrayState.WAKE_WORD, TrayState.MIC_ON, TrayState.MUTED)]
    assert len(set(icons)) == 4


def test_stop_removes_the_objects(desk):
    desk.tray.start()
    desk.tray.stop()
    with pytest.raises(GLib.Error):
        desk.properties()
