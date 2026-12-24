# SPDX-License-Identifier: AGPL-3.0-or-later
"""Tells the app when the GNOME screen lock starts and ends."""

from __future__ import annotations

import logging
from typing import Callable

from gi.repository import Gio, GLib

log = logging.getLogger(__name__)

_NAME = "org.gnome.ScreenSaver"  # bus name and interface
_PATH = "/org/gnome/ScreenSaver"
_TIMEOUT_MS = 5_000


class ScreenLock:
    """Calls ``on_changed(locked)`` for every change. MAIN THREAD.

    A desktop without this service counts as never locked.
    """

    def __init__(self, connection: Gio.DBusConnection, on_changed: Callable[[bool], None]) -> None:
        self._connection = connection
        self._on_changed = on_changed
        self._subscription = 0
        self._signalled = False

    def start(self) -> None:
        """Watch the lock, and ask once for the state now."""
        # No sender: GNOME Shell sends the signal from another name than the service's.
        self._subscription = self._connection.signal_subscribe(
            None, _NAME, "ActiveChanged", _PATH, None, Gio.DBusSignalFlags.NONE, self._changed
        )
        self._connection.call(
            _NAME, _PATH, _NAME, "GetActive", None, GLib.VariantType("(b)"),
            Gio.DBusCallFlags.NONE, _TIMEOUT_MS, None, self._answered,
        )

    def stop(self) -> None:
        """Stop watching."""
        if self._subscription:
            self._connection.signal_unsubscribe(self._subscription)
            self._subscription = 0

    def _changed(self, _connection: object, _sender: str, _path: str, _interface: str, _signal: str,
                 parameters: GLib.Variant) -> None:
        if parameters.get_type_string() == "(b)":
            self._signalled = True
            self._on_changed(parameters.unpack()[0])

    def _answered(self, connection: Gio.DBusConnection, result: Gio.AsyncResult) -> None:
        try:
            locked = connection.call_finish(result).unpack()[0]
        except GLib.Error as error:
            log.info("the screen lock is not known: %s", error.message)
            return
        if locked and self._subscription and not self._signalled:  # a signal is newer
            self._on_changed(True)
