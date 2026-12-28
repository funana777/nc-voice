# SPDX-License-Identifier: AGPL-3.0-or-later
"""The GNOME shortcut, against minimal schemas and a keyfile settings backend.

GSettings picks its backend once per process, so every test runs in a fresh one.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from nc_voice import config

SCHEMAS = Path(__file__).parent / "data" / "schemas"
SRC = Path(__file__).parent.parent / "src"

PRELUDE = """
import json
from gi.repository import Gio
from nc_voice import config, hotkey
BASE = "/org/gnome/settings-daemon/plugins/media-keys/custom-keybindings/"
def media():
    return Gio.Settings.new(hotkey.MEDIA_KEYS)
def entry(path):
    s = Gio.Settings.new_with_path(hotkey.CUSTOM, path)
    return [s.get_string(k) for k in ("name", "command", "binding")]
def add_user_shortcut(binding):
    s = Gio.Settings.new_with_path(hotkey.CUSTOM, BASE + "custom0/")
    s.set_string("name", "Terminal"); s.set_string("command", "gnome-terminal")
    s.set_string("binding", binding)
    media().set_strv("custom-keybindings", [BASE + "custom0/"])
def paths():
    return media().get_strv("custom-keybindings")
"""

pytestmark = pytest.mark.skipif(
    shutil.which("glib-compile-schemas") is None, reason="needs glib-compile-schemas"
)


@pytest.fixture
def run(tmp_path: Path):
    """Run a snippet that ends with ``print(json.dumps(...))`` and return the value."""
    compiled = tmp_path / "schemas"
    compiled.mkdir()
    subprocess.run(["glib-compile-schemas", f"--targetdir={compiled}", str(SCHEMAS)], check=True)
    env = {
        **os.environ,
        "GSETTINGS_BACKEND": "keyfile",
        "GSETTINGS_SCHEMA_DIR": str(compiled),
        "XDG_DATA_DIRS": str(tmp_path / "no-system-schemas"),
        "PYTHONPATH": str(SRC),
    }

    def run_snippet(code: str, **extra: str):
        result = subprocess.run(
            [sys.executable, "-c", PRELUDE + code], env={**env, **extra},
            capture_output=True, text=True, timeout=30,
        )
        assert result.returncode == 0, result.stderr
        return json.loads(result.stdout.splitlines()[-1])

    return run_snippet


def test_conflict_with_gnome_input_switcher(run):
    hits = run("print(json.dumps(hotkey.find_conflicts('<Super>space')))")
    assert hits == ["org.gnome.desktop.wm.keybindings switch-input-source '<Super>space'"]


def test_both_offered_shortcuts_are_free(run):
    assert run(
        "print(json.dumps([hotkey.find_conflicts(b) for b in"
        " (config.HOTKEY_DEFAULT, config.HOTKEY_ALTERNATIVE)]))"
    ) == [[], []]


def test_spelling_of_the_modifier_does_not_hide_a_conflict(run):
    hits = run(
        "add_user_shortcut('<Primary><Super>space')\n"
        "print(json.dumps(hotkey.find_conflicts('<Control><Super>space')))"
    )
    assert len(hits) == 1 and "Terminal" in hits[0]


def test_invalid_binding_is_refused(run):
    assert run(
        "try:\n    hotkey.find_conflicts('nonsense key')\n"
        "except ValueError:\n    print(json.dumps('refused'))"
    ) == "refused"


def test_install_twice_keeps_the_users_shortcut(run):
    result = run(
        "add_user_shortcut('<Super>t')\n"
        "first = hotkey.install('/opt/nc-voice --toggle')\n"
        "second = hotkey.install('/opt/nc-voice --toggle')\n"
        "print(json.dumps([first, second, paths(), entry(BASE + 'custom0/'),"
        " entry(config.HOTKEY_DCONF_PATH), hotkey.current()]))"
    )
    base = "/org/gnome/settings-daemon/plugins/media-keys/custom-keybindings/"
    assert result == [
        [], [], [base + "custom0/", config.HOTKEY_DCONF_PATH],
        ["Terminal", "gnome-terminal", "<Super>t"],
        [config.HOTKEY_NAME, "/opt/nc-voice --toggle", config.HOTKEY_DEFAULT],
        config.HOTKEY_DEFAULT,
    ]


def test_uninstall_leaves_only_the_users_shortcut(run):
    result = run(
        "add_user_shortcut('<Super>t')\n"
        "hotkey.install('/opt/nc-voice --toggle')\n"
        "hotkey.uninstall()\n"
        "print(json.dumps([paths(), entry(BASE + 'custom0/'),"
        " entry(config.HOTKEY_DCONF_PATH), hotkey.current()]))"
    )
    assert len(result[0]) == 1 and result[0][0].endswith("custom0/")
    assert result[1] == ["Terminal", "gnome-terminal", "<Super>t"]
    assert result[2:] == [["", "", ""], None]


def test_install_on_a_used_shortcut_changes_nothing(run):
    result = run(
        "add_user_shortcut('<Super><Alt>space')\n"
        "conflicts = hotkey.install('/opt/nc-voice --toggle')\n"
        "print(json.dumps([conflicts, paths(), entry(BASE + 'custom0/'), hotkey.current()]))"
    )
    assert len(result[0]) == 1 and "Terminal" in result[0][0]
    assert len(result[1]) == 1 and result[1][0].endswith("custom0/")
    assert result[2] == ["Terminal", "gnome-terminal", "<Super><Alt>space"]
    assert result[3] is None


def test_failed_change_keeps_our_working_shortcut(run):
    assert run(
        "hotkey.install('/opt/nc-voice --toggle')\n"
        "conflicts = hotkey.install('/opt/nc-voice --toggle', '<Super>space')\n"
        "print(json.dumps([len(conflicts), hotkey.current()]))"
    ) == [1, config.HOTKEY_DEFAULT]


def test_unavailable_without_gnome(run, tmp_path):
    (tmp_path / "empty").mkdir()
    assert run(
        "print(json.dumps([hotkey.available(), hotkey.current()]))",
        GSETTINGS_SCHEMA_DIR=str(tmp_path / "empty"),
    ) == [False, None]


def test_damaged_paths_of_other_shortcuts_do_not_end_the_app(run):
    """GLib aborts the process for such a path."""
    damaged = ["", "custom0", "/a//b/", "/no/end"]
    assert run(
        f"damaged = {damaged!r}\n"
        "media().set_strv('custom-keybindings', damaged)\n"
        "conflicts = hotkey.install('/opt/nc-voice --toggle')\n"
        "print(json.dumps([conflicts, paths(), hotkey.current()]))"
    ) == [[], [*damaged, config.HOTKEY_DCONF_PATH], config.HOTKEY_DEFAULT]


def test_update_command_changes_only_an_installed_shortcut(run):
    assert run(
        "hotkey.update_command('/new --toggle')\n"
        "before = [paths(), entry(config.HOTKEY_DCONF_PATH)]\n"
        "hotkey.install('/old --toggle', config.HOTKEY_ALTERNATIVE)\n"
        "hotkey.update_command('/new --toggle')\n"
        "print(json.dumps([before, entry(config.HOTKEY_DCONF_PATH)]))"
    ) == [[[], ["", "", ""]], [config.HOTKEY_NAME, "/new --toggle", config.HOTKEY_ALTERNATIVE]]


def test_mute_shortcut_is_a_second_one_of_its_own(run):
    result = run(
        "hotkey.install('/opt/nc-voice --toggle')\n"
        "free = [hotkey.find_conflicts(b, hotkey.MUTE) for b in hotkey.MUTE.bindings]\n"
        "taken = hotkey.install('/opt/nc-voice --toggle-mute', config.HOTKEY_DEFAULT, hotkey.MUTE)\n"
        "done = hotkey.install('/opt/nc-voice --toggle-mute', shortcut=hotkey.MUTE)\n"
        "hotkey.update_command('/new --toggle-mute', hotkey.MUTE)\n"
        "both = [paths(), entry(hotkey.MUTE.path), hotkey.current(), hotkey.current(hotkey.MUTE)]\n"
        "hotkey.uninstall()\n"
        "print(json.dumps([free, len(taken), done, both, hotkey.current(), hotkey.current(hotkey.MUTE)]))"
    )
    assert result == [
        [[], []], 1, [],
        [[config.HOTKEY_DCONF_PATH, config.MUTE_HOTKEY_DCONF_PATH],
         [config.MUTE_HOTKEY_NAME, "/new --toggle-mute", config.MUTE_HOTKEY_DEFAULT],
         config.HOTKEY_DEFAULT, config.MUTE_HOTKEY_DEFAULT],
        None, config.MUTE_HOTKEY_DEFAULT,
    ]
