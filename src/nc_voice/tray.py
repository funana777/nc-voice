# SPDX-License-Identifier: AGPL-3.0-or-later
"""Tray icon: StatusNotifierItem and com.canonical.dbusmenu in plain Gio D-Bus.

GTK 4 has no tray API, so the two small interfaces are exported directly. Without
a tray (no StatusNotifierWatcher on the bus) this stays silent; it registers as
soon as a watcher appears, for example after gnome-shell restarts.

On Ubuntu 24.04 a click opens the menu and a double click calls ``Activate``.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Callable

from gi.repository import Gio, GLib

from . import config
from .types import TrayState

log = logging.getLogger(__name__)

WATCHER_NAME = "org.kde.StatusNotifierWatcher"
WATCHER_PATH = "/StatusNotifierWatcher"
ITEM_IFACE = "org.kde.StatusNotifierItem"
ITEM_PATH = "/StatusNotifierItem"
MENU_IFACE = "com.canonical.dbusmenu"
MENU_PATH = "/MenuBar"

SNI_XML = """
<node>
 <interface name="org.kde.StatusNotifierItem">
  <property name="Category" type="s" access="read"/>
  <property name="Id" type="s" access="read"/>
  <property name="Title" type="s" access="read"/>
  <property name="Status" type="s" access="read"/>
  <property name="WindowId" type="i" access="read"/>
  <property name="IconThemePath" type="s" access="read"/>
  <property name="IconName" type="s" access="read"/>
  <property name="IconPixmap" type="a(iiay)" access="read"/>
  <property name="OverlayIconName" type="s" access="read"/>
  <property name="AttentionIconName" type="s" access="read"/>
  <property name="ToolTip" type="(sa(iiay)ss)" access="read"/>
  <property name="ItemIsMenu" type="b" access="read"/>
  <property name="Menu" type="o" access="read"/>
  <method name="ContextMenu"><arg name="x" type="i" direction="in"/><arg name="y" type="i" direction="in"/></method>
  <method name="Activate"><arg name="x" type="i" direction="in"/><arg name="y" type="i" direction="in"/></method>
  <method name="SecondaryActivate"><arg name="x" type="i" direction="in"/><arg name="y" type="i" direction="in"/></method>
  <method name="Scroll"><arg name="delta" type="i" direction="in"/><arg name="orientation" type="s" direction="in"/></method>
  <method name="ProvideXdgActivationToken"><arg name="token" type="s" direction="in"/></method>
  <signal name="NewTitle"/>
  <signal name="NewIcon"/>
  <signal name="NewAttentionIcon"/>
  <signal name="NewToolTip"/>
  <signal name="NewStatus"><arg name="status" type="s"/></signal>
 </interface>
</node>"""

MENU_XML = """
<node>
 <interface name="com.canonical.dbusmenu">
  <property name="Version" type="u" access="read"/>
  <property name="TextDirection" type="s" access="read"/>
  <property name="Status" type="s" access="read"/>
  <property name="IconThemePath" type="as" access="read"/>
  <method name="GetLayout">
   <arg type="i" name="parentId" direction="in"/><arg type="i" name="recursionDepth" direction="in"/>
   <arg type="as" name="propertyNames" direction="in"/>
   <arg type="u" name="revision" direction="out"/><arg type="(ia{sv}av)" name="layout" direction="out"/>
  </method>
  <method name="GetGroupProperties">
   <arg type="ai" name="ids" direction="in"/><arg type="as" name="propertyNames" direction="in"/>
   <arg type="a(ia{sv})" name="properties" direction="out"/>
  </method>
  <method name="GetProperty">
   <arg type="i" name="id" direction="in"/><arg type="s" name="name" direction="in"/><arg type="v" name="value" direction="out"/>
  </method>
  <method name="Event">
   <arg type="i" name="id" direction="in"/><arg type="s" name="eventId" direction="in"/>
   <arg type="v" name="data" direction="in"/><arg type="u" name="timestamp" direction="in"/>
  </method>
  <method name="EventGroup">
   <arg type="a(isvu)" name="events" direction="in"/><arg type="ai" name="idErrors" direction="out"/>
  </method>
  <method name="AboutToShow"><arg type="i" name="id" direction="in"/><arg type="b" name="needUpdate" direction="out"/></method>
  <method name="AboutToShowGroup">
   <arg type="ai" name="ids" direction="in"/><arg type="ai" name="updatesNeeded" direction="out"/><arg type="ai" name="idErrors" direction="out"/>
  </method>
  <signal name="ItemsPropertiesUpdated">
   <arg type="a(ia{sv})" name="updatedProps"/><arg type="a(ias)" name="removedProps"/>
  </signal>
  <signal name="LayoutUpdated"><arg type="u" name="revision"/><arg type="i" name="parent"/></signal>
 </interface>
</node>"""


@dataclass(frozen=True)
class TrayMenuItem:
    """One menu entry; ``separator=True`` ignores label and callback."""

    id: int
    label: str
    callback: Callable[[], None] | None
    separator: bool = False


class TrayIcon:
    """The tray icon and its menu. Main thread only."""

    def __init__(
        self,
        connection: Gio.DBusConnection,
        *,
        app_id: str = config.APP_ID,
        title: str = config.APP_NAME,
        icon_theme_path: str | None,
        items: list[TrayMenuItem],
        on_activate: Callable[[str | None], None],
        on_registered_changed: Callable[[bool], None] | None = None,
    ) -> None:
        """``on_activate`` gets the XDG activation token, or None.

        ``on_registered_changed`` tells whether a tray currently shows the icon.
        """
        self._conn = connection
        self._app_id = app_id
        self._title = title
        self._icon_theme_path = icon_theme_path or ""
        self._items = {item.id: item for item in items}
        self._labels = {item.id: item.label for item in items}
        self._on_activate = on_activate
        self._on_registered_changed = on_registered_changed
        self._state = TrayState.IDLE
        self._token: str | None = None
        self._revision = 1
        self._registered = False
        self._object_ids: list[int] = []
        self._watch_id = 0

    # ---- lifecycle ---------------------------------------------------------
    @property
    def registered(self) -> bool:
        """True while a tray accepted the icon."""
        return self._registered

    def start(self) -> None:
        """Export the icon and register with the tray whenever there is one."""
        if self._watch_id:
            return
        for path, xml, call, get in (
            (ITEM_PATH, SNI_XML, self._item_call, self._item_get),
            (MENU_PATH, MENU_XML, self._menu_call, self._menu_get),
        ):
            interface = Gio.DBusNodeInfo.new_for_xml(xml).interfaces[0]
            self._object_ids.append(self._conn.register_object(path, interface, call, get, None))
        self._watch_id = Gio.bus_watch_name_on_connection(
            self._conn, WATCHER_NAME, Gio.BusNameWatcherFlags.NONE,
            self._watcher_appeared, self._watcher_vanished,
        )

    def stop(self) -> None:
        """Remove the icon."""
        if self._watch_id:
            Gio.bus_unwatch_name(self._watch_id)
            self._watch_id = 0
        for object_id in self._object_ids:
            self._conn.unregister_object(object_id)
        self._object_ids.clear()
        self._registered = False

    def _watcher_appeared(self, conn: Gio.DBusConnection, _name: str, _owner: str) -> None:
        # With a path as argument the watcher uses the sender's unique bus name.
        conn.call(
            WATCHER_NAME, WATCHER_PATH, WATCHER_NAME, "RegisterStatusNotifierItem",
            GLib.Variant("(s)", (ITEM_PATH,)), None, Gio.DBusCallFlags.NONE, 5000, None,
            self._register_finished,
        )

    def _register_finished(self, conn: Gio.DBusConnection, result: Gio.AsyncResult) -> None:
        try:
            conn.call_finish(result)
        except GLib.Error as error:
            log.warning("tray registration failed: %s", error.message)
            self._set_registered(False)
        else:
            self._set_registered(bool(self._watch_id))

    def _watcher_vanished(self, _conn: Gio.DBusConnection, _name: str) -> None:
        self._set_registered(False)

    def _set_registered(self, registered: bool) -> None:
        if registered == self._registered:
            return
        self._registered = registered
        if self._on_registered_changed:
            self._on_registered_changed(registered)

    # ---- updates -----------------------------------------------------------
    def set_state(self, state: TrayState) -> None:
        """Show icon, status and tooltip of ``state`` (``config.TRAY``)."""
        if state is self._state:
            return
        self._state = state
        self._emit(ITEM_PATH, ITEM_IFACE, "NewIcon", None)
        self._emit(ITEM_PATH, ITEM_IFACE, "NewAttentionIcon", None)
        self._emit(ITEM_PATH, ITEM_IFACE, "NewToolTip", None)
        status = config.TRAY[state][1]
        self._emit(ITEM_PATH, ITEM_IFACE, "NewStatus", GLib.Variant("(s)", (status,)))

    def set_item_label(self, item_id: int, label: str) -> None:
        """Rename a menu entry."""
        if self._labels[item_id] == label:
            return
        self._labels[item_id] = label
        self._revision += 1
        updated = [(item_id, {"label": GLib.Variant("s", label)})]
        self._emit(MENU_PATH, MENU_IFACE, "ItemsPropertiesUpdated",
                   GLib.Variant("(a(ia{sv})a(ias))", (updated, [])))

    def take_activation_token(self) -> str | None:
        """The token the tray sent with the last click, once (Wayland focus)."""
        token, self._token = self._token, None
        return token

    def _emit(self, path: str, interface: str, name: str, parameters: GLib.Variant | None) -> None:
        if not self._object_ids:
            return
        try:
            self._conn.emit_signal(None, path, interface, name, parameters)
        except GLib.Error as error:
            log.warning("tray signal %s failed: %s", name, error.message)

    # ---- org.kde.StatusNotifierItem ----------------------------------------
    def _item_get(self, _conn, _sender, _path, _interface, name: str) -> GLib.Variant | None:
        icon, status, tooltip = config.TRAY[self._state]
        return {
            "Category": GLib.Variant("s", "ApplicationStatus"),
            "Id": GLib.Variant("s", self._app_id),
            "Title": GLib.Variant("s", self._title),
            "Status": GLib.Variant("s", status),
            "WindowId": GLib.Variant("i", 0),
            "IconThemePath": GLib.Variant("s", self._icon_theme_path),
            "IconName": GLib.Variant("s", icon),
            "IconPixmap": GLib.Variant("a(iiay)", []),
            "OverlayIconName": GLib.Variant("s", ""),
            "AttentionIconName": GLib.Variant("s", icon),
            "ToolTip": GLib.Variant("(sa(iiay)ss)", ("", [], tooltip, "")),
            "ItemIsMenu": GLib.Variant("b", False),
            "Menu": GLib.Variant("o", MENU_PATH),
        }.get(name)

    def _item_call(self, _conn, _sender, _path, _interface, method: str,
                   parameters: GLib.Variant, invocation: Gio.DBusMethodInvocation) -> None:
        if method == "ProvideXdgActivationToken":
            self._token = parameters.unpack()[0] or None
        elif method in ("Activate", "SecondaryActivate"):
            token = self.take_activation_token()
            GLib.idle_add(self._run, lambda: self._on_activate(token))
        invocation.return_value(None)

    # ---- com.canonical.dbusmenu --------------------------------------------
    def _properties(self, item_id: int) -> dict[str, GLib.Variant]:
        if item_id == 0:
            return {"children-display": GLib.Variant("s", "submenu")}
        if self._items[item_id].separator:
            return {"type": GLib.Variant("s", "separator")}
        return {
            "label": GLib.Variant("s", self._labels[item_id]),
            "enabled": GLib.Variant("b", True),
            "visible": GLib.Variant("b", True),
        }

    def _known(self, item_id: int) -> bool:
        return item_id == 0 or item_id in self._items

    def _layout(self, item_id: int, depth: int) -> tuple:
        children = []
        if item_id == 0 and depth != 0:
            children = [GLib.Variant("(ia{sv}av)", (i, self._properties(i), []))
                        for i in self._items]
        return item_id, self._properties(item_id), children

    def _menu_get(self, _conn, _sender, _path, _interface, name: str) -> GLib.Variant | None:
        return {
            "Version": GLib.Variant("u", 3),
            "TextDirection": GLib.Variant("s", "ltr"),
            "Status": GLib.Variant("s", "normal"),
            "IconThemePath": GLib.Variant("as", []),
        }.get(name)

    def _menu_call(self, _conn, _sender, _path, _interface, method: str,
                   parameters: GLib.Variant, invocation: Gio.DBusMethodInvocation) -> None:
        arguments = parameters.unpack()
        reply: GLib.Variant | None = None
        if method == "GetLayout":
            parent, depth, _names = arguments
            if not self._known(parent):
                invocation.return_dbus_error(MENU_IFACE + ".Error.UnknownId", str(parent))
                return
            reply = GLib.Variant("(u(ia{sv}av))", (self._revision, self._layout(parent, depth)))
        elif method == "GetGroupProperties":
            ids = arguments[0] or [0, *self._items]
            found = [(i, self._properties(i)) for i in ids if self._known(i)]
            reply = GLib.Variant("(a(ia{sv}))", (found,))
        elif method == "GetProperty":
            item_id, name = arguments
            value = self._properties(item_id).get(name) if self._known(item_id) else None
            if value is None:
                invocation.return_dbus_error(MENU_IFACE + ".Error.UnknownProperty", name)
                return
            reply = GLib.Variant("(v)", (value,))
        elif method == "Event":
            self._event(arguments[0], arguments[1])
        elif method == "EventGroup":
            errors = [e[0] for e in arguments[0] if not self._event(e[0], e[1])]
            reply = GLib.Variant("(ai)", (errors,))
        elif method == "AboutToShow":
            reply = GLib.Variant("(b)", (False,))
        elif method == "AboutToShowGroup":
            reply = GLib.Variant("(aiai)", ([], []))
        invocation.return_value(reply)

    def _event(self, item_id: int, event: str) -> bool:
        if not self._known(item_id):
            return False
        callback = self._items[item_id].callback if item_id else None
        if event == "clicked" and callback:
            GLib.idle_add(self._run, callback)
        return True

    @staticmethod
    def _run(callback: Callable[[], None]) -> bool:
        callback()
        return GLib.SOURCE_REMOVE
