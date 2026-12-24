# SPDX-License-Identifier: AGPL-3.0-or-later
"""The autostart entry."""

from __future__ import annotations

import shlex
import stat
from pathlib import Path

import pytest
from gi.repository import Gio, GLib

from nc_voice import autostart, config


@pytest.fixture
def entry(xdg_dirs) -> Path:
    return xdg_dirs["XDG_CONFIG_HOME"] / "autostart" / f"{config.APP_ID}.desktop"


def make_launcher(path: Path) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\n")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return shlex.quote(str(path))


def test_on_and_off_twice(entry, tmp_path):
    launcher = make_launcher(tmp_path / "nc-voice")
    assert not autostart.is_enabled()
    autostart.set_enabled(True, launcher)
    autostart.set_enabled(True, launcher)
    assert autostart.is_enabled() and entry.is_file()
    autostart.set_enabled(False, launcher)
    autostart.set_enabled(False, launcher)
    assert not autostart.is_enabled() and not entry.exists()


@pytest.mark.parametrize("folder", ["plain", "my apps", "a$b", 'quo"te', "it's"])
def test_gio_starts_exactly_our_launcher(entry, tmp_path, folder):
    path = tmp_path / folder / "nc-voice"
    autostart.set_enabled(True, make_launcher(path))
    info = Gio.DesktopAppInfo.new_from_filename(str(entry))
    assert info is not None and info.get_name() == config.APP_NAME
    # The desktop splits Exec with shell-like quoting.
    ok, argv = GLib.shell_parse_argv(info.get_commandline())
    assert ok and argv == [str(path), "--background"]


def test_launcher_with_arguments(entry):
    autostart.set_enabled(True, "/usr/bin/python3 -m nc_voice")
    text = entry.read_text()
    assert "Exec=/usr/bin/python3 -m nc_voice --background\n" in text


def test_disabled_by_the_desktop_counts_as_off(entry):
    autostart.set_enabled(True, "/usr/bin/nc-voice")
    entry.write_text(entry.read_text().replace("enabled=true", "enabled=false"))
    assert not autostart.is_enabled()


def test_update_command_changes_only_an_existing_entry(xdg_dirs):
    path = autostart._path()
    autostart.update_command("/new/nc-voice")
    assert not path.exists()

    autostart.set_enabled(True, "/old/nc-voice")
    key = "X-GNOME-Autostart-enabled"
    path.write_text(path.read_text().replace(f"{key}=true", f"{key}=false\nX-Mine=1"))
    autostart.update_command("'/new place/nc-voice'")
    text = path.read_text()
    assert 'Exec="/new place/nc-voice" --background' in text and "/old/" not in text
    assert "X-Mine=1" in text and not autostart.is_enabled()  # still off
    before = path.stat().st_mtime_ns
    autostart.update_command("'/new place/nc-voice'")
    assert path.stat().st_mtime_ns == before
