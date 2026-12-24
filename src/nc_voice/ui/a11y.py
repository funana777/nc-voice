# SPDX-License-Identifier: AGPL-3.0-or-later
"""Screen reader support shared by the window and the login page."""

from __future__ import annotations

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import Gio, Gtk  # noqa: E402

_SCHEMA = "org.gnome.desktop.a11y.applications"
_KEY = "screen-reader-enabled"


def announce(widget: Gtk.Widget, text: str, priority: Gtk.AccessibleAnnouncementPriority) -> None:
    """Tell a screen reader.

    GTK 4.14 crashes in announce() if the desktop has no accessibility bus: its
    fallback context does not implement announcements. So only the real one is used.
    """
    context = widget.get_at_context()
    if context is not None and context.__gtype__.name == "GtkAtSpiContext":
        widget.announce(text, priority)


def screen_reader_on() -> bool:
    """True if the user switched on the GNOME screen reader."""
    source = Gio.SettingsSchemaSource.get_default()
    schema = source.lookup(_SCHEMA, True) if source else None
    return schema is not None and schema.has_key(_KEY) and Gio.Settings.new(_SCHEMA).get_boolean(_KEY)
