# SPDX-License-Identifier: AGPL-3.0-or-later
"""Start NC Voice in the background at login (XDG autostart entry)."""

from __future__ import annotations

import logging
import os
import shlex
from pathlib import Path

from gi.repository import GLib

from . import config

log = logging.getLogger(__name__)

_GROUP = "Desktop Entry"
_RESERVED = set(" \t\n\"'\\><~|&;$*?#()`")


def _path() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    return Path(base) / "autostart" / f"{config.APP_ID}.desktop"


def _exec_quote(argument: str) -> str:
    """Quote one argument as the Desktop Entry Specification asks ("The Exec key")."""
    argument = argument.replace("%", "%%")
    if argument and not _RESERVED.intersection(argument):
        return argument
    return '"' + "".join("\\" + c if c in '"`$\\' else c for c in argument) + '"'


def is_enabled() -> bool:
    """True if the session will start NC Voice at login."""
    entry = GLib.KeyFile()
    try:
        entry.load_from_file(str(_path()), GLib.KeyFileFlags.NONE)
    except GLib.Error:
        return False

    def flag(key: str, default: bool) -> bool:
        try:
            return entry.get_boolean(_GROUP, key)
        except GLib.Error:
            return default

    return not flag("Hidden", False) and flag("X-GNOME-Autostart-enabled", True)


def _exec_line(launcher: str) -> str:
    return " ".join(_exec_quote(a) for a in [*shlex.split(launcher), "--background"])


def update_command(launcher: str) -> None:
    """Let an existing entry start ``launcher``. Never adds an entry or turns one on."""
    path = str(_path())
    entry = GLib.KeyFile()
    try:
        entry.load_from_file(path, GLib.KeyFileFlags.KEEP_COMMENTS | GLib.KeyFileFlags.KEEP_TRANSLATIONS)
        if entry.get_string(_GROUP, "Exec") == _exec_line(launcher):
            return
        entry.set_string(_GROUP, "Exec", _exec_line(launcher))
        entry.save_to_file(path)
    except GLib.Error as error:
        log.debug("autostart entry not updated: %s", error.message)


def set_enabled(on: bool, launcher: str) -> None:
    """Write or remove the autostart entry.

    ``launcher`` is a shell-quoted command line, as ``app.launcher_command()``
    returns it. An absolute path matters: ~/.local/bin may not be on PATH yet
    when the session starts.
    """
    path = _path()
    if not on:
        path.unlink(missing_ok=True)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    entry = GLib.KeyFile()
    for key, value in (
        ("Type", "Application"),
        ("Name", config.APP_NAME),
        ("Comment", "Talk hands-free with your Nextcloud Assistant"),
        ("Exec", _exec_line(launcher)),
        ("Icon", config.APP_ID),
        ("Terminal", "false"),
        ("NoDisplay", "true"),
        ("X-GNOME-Autostart-enabled", "true"),
    ):
        entry.set_string(_GROUP, key, value)
    entry.save_to_file(str(path))
