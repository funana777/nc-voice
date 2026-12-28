# SPDX-License-Identifier: AGPL-3.0-or-later
"""Global shortcuts through GNOME's custom keyboard shortcuts (Wayland and X11).

gnome-shell grabs the key and gnome-settings-daemon runs our command. Each entry
lives under its own path (``Shortcut.path``), so it can be found, updated and removed
without ever touching a shortcut the user made.

Only a button in Preferences adds or removes a shortcut. At start the app may
correct the command of a shortcut that exists already.
"""

from __future__ import annotations

import logging
from typing import NamedTuple

import gi

gi.require_version("Gdk", "4.0")
gi.require_version("Gtk", "4.0")
from gi.repository import Gdk, Gio, Gtk  # noqa: E402

from . import config  # noqa: E402

log = logging.getLogger(__name__)

MEDIA_KEYS = "org.gnome.settings-daemon.plugins.media-keys"
CUSTOM = MEDIA_KEYS + ".custom-keybinding"
PATHS_KEY = "custom-keybindings"

# Every installed schema below these prefixes is searched for conflicts: GNOME
# itself, the Ubuntu extensions (dock, tiling) and IBus.
_CONFLICT_PREFIXES = (
    "org.gnome.desktop.wm.keybindings",
    "org.gnome.mutter",
    "org.gnome.shell",
    "org.gnome.settings-daemon.plugins.media-keys",
    "org.freedesktop.ibus.general.hotkey",
)


class Shortcut(NamedTuple):
    """One shortcut that the user can set up."""

    path: str  # of its entry in the GNOME settings
    name: str
    option: str  # of the launcher
    bindings: tuple[str, ...]  # offered in Preferences, the default first


TOGGLE = Shortcut(
    config.HOTKEY_DCONF_PATH, config.HOTKEY_NAME, "--toggle",
    (config.HOTKEY_DEFAULT, config.HOTKEY_ALTERNATIVE),
)
MUTE = Shortcut(
    config.MUTE_HOTKEY_DCONF_PATH, config.MUTE_HOTKEY_NAME, "--toggle-mute",
    (config.MUTE_HOTKEY_DEFAULT, config.MUTE_HOTKEY_ALTERNATIVE),
)


def available() -> bool:
    """True if this desktop has GNOME's custom shortcuts."""
    source = Gio.SettingsSchemaSource.get_default()
    return bool(source and source.lookup(MEDIA_KEYS, True) and source.lookup(CUSTOM, True))


def _normalise(accelerator: str) -> tuple[int, int] | None:
    """(key, modifiers) so that different spellings of one shortcut compare equal."""
    ok, key, modifiers = Gtk.accelerator_parse(accelerator)
    if not ok or key == 0:
        return None
    return Gdk.keyval_to_lower(key), int(modifiers)


def _valid_path(path: str) -> bool:
    """GLib ends the whole process if a settings path breaks these rules."""
    return path.startswith("/") and path.endswith("/") and "//" not in path


def find_conflicts(binding: str, shortcut: Shortcut = TOGGLE) -> list[str]:
    """Everything that already uses ``binding``, as "schema key 'value'" strings.

    The entry of ``shortcut`` itself is not a conflict. Raises ValueError for an invalid binding.
    """
    target = _normalise(binding)
    if target is None:
        raise ValueError(f"not a valid shortcut: {binding!r}")
    source = Gio.SettingsSchemaSource.get_default()
    if source is None:
        return []
    hits: list[str] = []
    fixed_path_schemas, _relocatable = source.list_schemas(True)
    for schema_id in sorted(fixed_path_schemas):
        if not schema_id.startswith(_CONFLICT_PREFIXES):
            continue
        settings = Gio.Settings.new(schema_id)
        for key in source.lookup(schema_id, True).list_keys():
            value = settings.get_value(key)
            if key == PATHS_KEY or value.get_type_string() not in ("s", "as"):
                continue
            unpacked = value.unpack()
            for accelerator in [unpacked] if isinstance(unpacked, str) else unpacked:
                if accelerator and _normalise(accelerator) == target:
                    hits.append(f"{schema_id} {key} '{accelerator}'")
    if available():
        for path in Gio.Settings.new(MEDIA_KEYS).get_strv(PATHS_KEY):
            if path == shortcut.path or not _valid_path(path):
                continue
            entry = Gio.Settings.new_with_path(CUSTOM, path)
            accelerator = entry.get_string("binding")
            if accelerator and _normalise(accelerator) == target:
                name = entry.get_string("name") or path
                hits.append(f"{CUSTOM} {name} '{accelerator}'")
    return hits


def current(shortcut: Shortcut = TOGGLE) -> str | None:
    """The binding of our installed shortcut, or None."""
    if not available():
        return None
    if shortcut.path not in Gio.Settings.new(MEDIA_KEYS).get_strv(PATHS_KEY):
        return None
    entry = Gio.Settings.new_with_path(CUSTOM, shortcut.path)
    return entry.get_string("binding") or None


def install(command: str, binding: str | None = None, shortcut: Shortcut = TOGGLE) -> list[str]:
    """Make ``binding`` run ``command`` (a shell-quoted command line).
    Without ``binding`` it is the default of ``shortcut``.

    Returns the conflicts and changes nothing if the binding is already in use;
    an empty list means the shortcut is installed. Safe to call again.
    """
    binding = binding or shortcut.bindings[0]
    conflicts = find_conflicts(binding, shortcut)
    if conflicts:
        return conflicts
    if not available():
        raise RuntimeError("GNOME custom shortcuts are not available")
    entry = Gio.Settings.new_with_path(CUSTOM, shortcut.path)
    entry.delay()  # write the three keys in one go
    entry.set_string("name", shortcut.name)
    entry.set_string("command", command)
    entry.set_string("binding", binding)
    entry.apply()
    media = Gio.Settings.new(MEDIA_KEYS)
    paths = media.get_strv(PATHS_KEY)
    if shortcut.path not in paths:
        media.set_strv(PATHS_KEY, [*paths, shortcut.path])
    Gio.Settings.sync()
    log.info("shortcut installed: %s", binding)
    return []


def update_command(command: str, shortcut: Shortcut = TOGGLE) -> None:
    """Let our shortcut run ``command``, if it is installed. Never adds a shortcut."""
    if current(shortcut) is None:
        return
    entry = Gio.Settings.new_with_path(CUSTOM, shortcut.path)
    if entry.get_string("command") != command:
        entry.set_string("command", command)
        Gio.Settings.sync()
        log.info("shortcut command updated")


def uninstall(shortcut: Shortcut = TOGGLE) -> None:
    """Remove our shortcut and nothing else."""
    if not available():
        return
    media = Gio.Settings.new(MEDIA_KEYS)
    paths = media.get_strv(PATHS_KEY)
    if shortcut.path in paths:
        media.set_strv(PATHS_KEY, [p for p in paths if p != shortcut.path])
    entry = Gio.Settings.new_with_path(CUSTOM, shortcut.path)
    for key in ("name", "command", "binding"):
        entry.reset(key)
    Gio.Settings.sync()
