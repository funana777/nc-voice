# SPDX-License-Identifier: AGPL-3.0-or-later
"""Set the virtual monitor to 200 %, so that the pictures are sharp."""
import gi
from gi.repository import Gio, GLib
bus = Gio.bus_get_sync(Gio.BusType.SESSION)
call = lambda method, args: bus.call_sync("org.gnome.Mutter.DisplayConfig", "/org/gnome/Mutter/DisplayConfig",
                                          "org.gnome.Mutter.DisplayConfig", method, args, None, 0, -1, None)
serial, monitors, _logical, _props = call("GetCurrentState", None).unpack()
(connector, *_), modes, _ = monitors[0]
call("ApplyMonitorsConfig", GLib.Variant("(uua(iiduba(ssa{sv}))a{sv})", (
    serial, 1, [(0, 0, 2.0, 0, True, [(connector, modes[0][0], {})])], {})))
