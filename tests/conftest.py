# SPDX-License-Identifier: AGPL-3.0-or-later
"""Shared pytest setup (owned by the architect; see docs/architecture.md 6).

* Puts ``src/`` on sys.path so ``import nc_voice`` works without installing.
* Points every XDG directory at a per-test temp dir, so no test touches the
  real ~/.config, ~/.local/state, ~/.cache or ~/.local/share.
* Markers (skip automatically when the resource is missing):
    gtk      needs a display (run under xvfb-run) and Gtk 4 / Adw
    gst      needs GStreamer with plugins-base and plugins-good
    keyring  needs a session bus with an unlocked gnome-keyring (secrets component)
    dbus     needs a session bus (run under dbus-run-session)
    vosk     needs the vosk module and the small English model (see NC_VOICE_VOSK_*)
    espeak   needs espeak-ng (synthetic speech for wake-word tests)
"""

from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

# Wake-word assets; override with the NC_VOICE_VOSK_* variables.
_DATA = os.path.expanduser("~/.local/share/nc-voice")
VOSK_SITE = os.environ.get("NC_VOICE_VOSK_SITE", "")
VOSK_MODEL = os.environ.get(
    "NC_VOICE_VOSK_MODEL", f"{_DATA}/models/vosk-model-small-en-us-0.15"
)


def _have_display() -> bool:
    return bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))


def _have_gtk() -> bool:
    if not _have_display():
        return False
    try:
        import gi

        gi.require_version("Gtk", "4.0")
        gi.require_version("Adw", "1")
        from gi.repository import Adw, Gtk  # noqa: F401
    except Exception:
        return False
    return True


def _have_gst() -> bool:
    try:
        import gi

        gi.require_version("Gst", "1.0")
        from gi.repository import Gst

        Gst.init(None)
        return all(Gst.ElementFactory.find(e) for e in ("level", "wavenc", "playbin", "appsrc"))
    except Exception:
        return False


def _have_dbus() -> bool:
    return bool(os.environ.get("DBUS_SESSION_BUS_ADDRESS"))


def _have_keyring() -> bool:
    if not _have_dbus():
        return False
    try:
        import gi

        gi.require_version("Secret", "1")
        from gi.repository import Gio, GLib

        bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        res = bus.call_sync(
            "org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus",
            "NameHasOwner", GLib.Variant("(s)", ("org.freedesktop.secrets",)),
            None, Gio.DBusCallFlags.NONE, 2000, None,
        )
        return bool(res.unpack()[0])
    except Exception:
        return False


def _have_vosk() -> bool:
    if not Path(VOSK_MODEL).is_dir():
        return False
    try:
        import vosk  # noqa: F401

        return True
    except ImportError:
        if Path(VOSK_SITE).is_dir() and VOSK_SITE not in sys.path:
            sys.path.append(VOSK_SITE)
            try:
                import vosk  # noqa: F401,F811

                return True
            except ImportError:
                return False
        return False


_CHECKS = {
    "gtk": (_have_gtk, "needs a display and Gtk 4 / Adw (run under xvfb-run)"),
    "gst": (_have_gst, "needs GStreamer plugins-base and plugins-good"),
    "dbus": (_have_dbus, "needs a session bus (run under dbus-run-session)"),
    "keyring": (_have_keyring, "needs an unlocked gnome-keyring on the session bus"),
    "vosk": (_have_vosk, "needs vosk and the vosk-model-small-en-us-0.15 model"),
    "espeak": (lambda: shutil.which("espeak-ng") is not None, "needs espeak-ng"),
}
_CACHE: dict[str, bool] = {}


def pytest_configure(config: pytest.Config) -> None:
    for name, (_, why) in _CHECKS.items():
        config.addinivalue_line("markers", f"{name}: {why}")


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    for item in items:
        for name, (check, why) in _CHECKS.items():
            if item.get_closest_marker(name) is None:
                continue
            if name not in _CACHE:
                _CACHE[name] = bool(check())
            if not _CACHE[name]:
                item.add_marker(pytest.mark.skip(reason=why))


@pytest.fixture(autouse=True)
def xdg_dirs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    """Isolated XDG base dirs for every test. config.user_*_dir() reads these."""
    dirs = {}
    for var, sub in (
        ("XDG_CONFIG_HOME", "config"),
        ("XDG_STATE_HOME", "state"),
        ("XDG_CACHE_HOME", "cache"),
        ("XDG_DATA_HOME", "data"),
    ):
        p = tmp_path / "xdg" / sub
        p.mkdir(parents=True)
        monkeypatch.setenv(var, str(p))
        dirs[var] = p
    return dirs


@pytest.fixture
def vosk_paths() -> tuple[str, str]:
    """(site dir or "", model dir) for wake-word tests marked ``vosk``."""
    return (VOSK_SITE if Path(VOSK_SITE).is_dir() else "", VOSK_MODEL)
