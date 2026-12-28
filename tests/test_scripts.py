# SPDX-License-Identifier: AGPL-3.0-or-later
"""Tests for scripts/ and the packaging files.

The scripts are copied into a small throw-away checkout and run with a
temporary HOME, so nothing outside pytest's tmp_path is ever written.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tomllib
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ("nc-voice", "install.sh", "install-wakeword.sh", "run-tests.sh")
APP_ID = "io.github.funana777.NCVoice"
ICONS = (
    f"scalable/apps/{APP_ID}.svg",
    f"symbolic/apps/{APP_ID}-symbolic.svg",
)
DESKTOP = """[Desktop Entry]
Type=Application
Name=NC Voice
Exec=nc-voice
Icon=io.github.funana777.NCVoice
Actions=toggle;

[Desktop Action toggle]
Name=Start or Stop Conversation
Exec=nc-voice --toggle
"""
# Prints what the launcher set up, one item per line.
FAKE_MAIN = """import os, sys
print("args", sys.argv[1:])
print("python", sys.version_info[:2] >= (3, 12))
for name in ("PYTHONPATH", "NC_VOICE_LAUNCHER", "NC_VOICE_DATA_DIR"):
    print(name, os.environ[name])
"""


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """A checkout in a folder with a space, with the real scripts and fake content."""
    repo = tmp_path / "my code" / "nc-voice"
    (repo / "scripts").mkdir(parents=True)
    for name in SCRIPTS:
        shutil.copy2(ROOT / "scripts" / name, repo / "scripts" / name)
    package = repo / "src" / "nc_voice"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("")
    (package / "__main__.py").write_text(FAKE_MAIN)
    (repo / "data").mkdir()
    (repo / "data" / f"{APP_ID}.desktop").write_text(DESKTOP)
    for icon in ICONS:
        path = repo / "data" / "icons" / "hicolor" / icon
        path.parent.mkdir(parents=True)
        path.write_text(f"<svg xmlns='http://www.w3.org/2000/svg'><!-- {icon} --></svg>")
    return repo


@pytest.fixture
def home(tmp_path: Path) -> Path:
    home = tmp_path / "home"
    home.mkdir()
    return home


def run(script: Path, *args: str, home: Path, cwd: Path | None = None,
        **env: str) -> subprocess.CompletedProcess[str]:
    base = {k: v for k, v in os.environ.items()
            if not k.startswith(("XDG_", "NC_VOICE_", "PIP_")) and k not in ("SUDO_USER", "PYTHONPATH")}
    base.update(HOME=str(home), **env)
    return subprocess.run([str(script), *args], env=base, cwd=cwd or home, text=True,
                          stdin=subprocess.DEVNULL, capture_output=True, timeout=60)


def install(repo: Path, home: Path, *args: str, **env: str) -> subprocess.CompletedProcess[str]:
    return run(repo / "scripts" / "install.sh", *args, home=home, **env)


def snapshot(root: Path) -> dict[str, str]:
    """Every path below root with its content, link target or 'dir'."""
    out = {}
    for path in sorted(root.rglob("*")):
        key = str(path.relative_to(root))
        if path.is_symlink():
            out[key] = f"-> {os.readlink(path)}"
        else:
            out[key] = "dir" if path.is_dir() else path.read_bytes().hex()
    return out


def make_stub_python(home: Path, body: str) -> Path:
    python = home / ".local/share/nc-voice/venv/bin/python"
    python.parent.mkdir(parents=True)
    python.write_text(f"#!/bin/bash\n{body}\n")
    python.chmod(0o755)
    return python


# --- all scripts ---------------------------------------------------------------


@pytest.mark.parametrize("name", SCRIPTS)
def test_script_is_valid_strict_and_without_sudo(name: str) -> None:
    path = ROOT / "scripts" / name
    assert os.access(path, os.X_OK)
    result = subprocess.run(["bash", "-n", str(path)], capture_output=True, text=True)
    assert (result.returncode, result.stderr) == (0, "")
    text = path.read_text()
    assert text.splitlines()[0] == "#!/usr/bin/env bash"
    assert text.splitlines()[1] == "# SPDX-License-Identifier: AGPL-3.0-or-later"
    assert "\nset -euo pipefail\n" in text
    # sudo may appear only in comments and in text shown to the user.
    for line in text.splitlines():
        assert not re.match(r"\s*(exec\s+)?sudo\s", line) or line.strip() == "sudo apt install python3-venv\""


@pytest.mark.parametrize("name", ["install.sh", "install-wakeword.sh"])
def test_unknown_option_and_sudo_change_nothing(name: str, repo: Path, home: Path) -> None:
    result = run(repo / "scripts" / name, "--remove-all", home=home)
    assert result.returncode == 1
    assert "unknown option: --remove-all" in result.stderr
    if os.geteuid() == 0:
        result = run(repo / "scripts" / name, home=home, SUDO_USER="alice")
        assert result.returncode == 1
        assert "without sudo" in result.stderr
    assert snapshot(home) == {}


# --- launcher --------------------------------------------------------------------


def test_launcher_without_venv_uses_system_python(repo: Path, home: Path) -> None:
    result = run(repo / "scripts/nc-voice", "--toggle", "a b", home=home, PYTHONPATH="/extra")
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [
        "args ['--toggle', 'a b']",
        "python True",
        f"PYTHONPATH {repo}/src:/extra",
        f"NC_VOICE_LAUNCHER {repo}/scripts/nc-voice",
        f"NC_VOICE_DATA_DIR {repo}/data",
    ]


def test_launcher_prefers_venv_and_resolves_symlink(repo: Path, home: Path) -> None:
    make_stub_python(home, 'printf "%s\\n" stub "$@" "$PYTHONPATH" "$NC_VOICE_LAUNCHER"; exit 7')
    link = home / "link"
    link.symlink_to(repo / "scripts/nc-voice")
    result = run(link, "--background", home=home)
    assert result.returncode == 7  # the app's exit code is passed on
    assert result.stdout.splitlines() == [
        "stub", "-P", "-m", "nc_voice", "--background", f"{repo}/src", f"{repo}/scripts/nc-voice"]


def test_launcher_ignores_modules_in_current_directory(repo: Path, home: Path) -> None:
    planted = home / "nc_voice"
    planted.mkdir()
    (planted / "__init__.py").write_text("")
    (planted / "__main__.py").write_text("print('planted')")
    result = run(repo / "scripts/nc-voice", home=home, cwd=home)
    assert result.returncode == 0, result.stderr
    assert "planted" not in result.stdout


# --- install.sh --------------------------------------------------------------------


def test_dry_run_lists_targets_and_writes_nothing(repo: Path, home: Path) -> None:
    result = install(repo, home, "--dry-run")
    assert result.returncode == 0, result.stderr
    assert f"{home}/.local/bin/nc-voice -> {repo}/scripts/nc-voice" in result.stdout
    assert f"{home}/.local/share/applications/{APP_ID}.desktop" in result.stdout
    for icon in ICONS:
        assert f"{home}/.local/share/icons/hicolor/{icon}" in result.stdout
    assert snapshot(home) == {}


def test_install_puts_working_files_in_place(repo: Path, home: Path) -> None:
    result = install(repo, home)
    assert result.returncode == 0, result.stderr
    link = home / ".local/bin/nc-voice"
    assert os.readlink(link) == str(repo / "scripts/nc-voice")
    assert run(link, home=home).stdout.startswith("args []")
    for icon in ICONS:
        installed = home / ".local/share/icons/hicolor" / icon
        assert installed.read_bytes() == (repo / "data/icons/hicolor" / icon).read_bytes()
        assert installed.stat().st_mode & 0o777 == 0o644
    desktop = (home / f".local/share/applications/{APP_ID}.desktop").read_text()
    assert desktop == DESKTOP.replace("Exec=nc-voice", f'Exec="{link}"')


def test_install_honours_xdg_data_home(repo: Path, home: Path, tmp_path: Path) -> None:
    data = tmp_path / "other data"
    assert install(repo, home, XDG_DATA_HOME=str(data)).returncode == 0
    assert (data / f"applications/{APP_ID}.desktop").is_file()
    assert not (home / ".local/share").exists()
    assert install(repo, home, "--uninstall", XDG_DATA_HOME=str(data)).returncode == 0
    assert not data.exists()
    result = install(repo, home, XDG_DATA_HOME="relative")
    assert result.returncode == 1 and "not an absolute path" in result.stderr


def test_install_twice_changes_nothing(repo: Path, home: Path) -> None:
    def state() -> dict[str, str]:
        # The icon cache contains timestamps of the folders.
        return {k: v for k, v in snapshot(home).items() if not k.endswith("icon-theme.cache")}

    assert install(repo, home).returncode == 0
    first = state()
    assert install(repo, home).returncode == 0
    assert state() == first


def test_exec_line_is_parsed_back_to_the_same_path(repo: Path, tmp_path: Path) -> None:
    gi = pytest.importorskip("gi")
    gi.require_version("Gio", "2.0")
    from gi.repository import GLib

    home = tmp_path / 'ho me $x "q" `b` \\ &'
    home.mkdir()
    result = install(repo, home)
    assert result.returncode == 0, result.stderr
    keyfile = GLib.KeyFile()
    keyfile.load_from_file(str(home / f".local/share/applications/{APP_ID}.desktop"), GLib.KeyFileFlags.NONE)
    launcher = str(home / ".local/bin/nc-voice")
    main = GLib.shell_parse_argv(keyfile.get_string("Desktop Entry", "Exec"))[1]
    toggle = GLib.shell_parse_argv(keyfile.get_string("Desktop Action toggle", "Exec"))[1]
    assert (main, toggle) == ([launcher], [launcher, "--toggle"])
    assert install(repo, home, "--uninstall").returncode == 0
    assert snapshot(home) == {}


def test_icons_of_other_apps_stay_visible(repo: Path, home: Path) -> None:
    """Other installers do not refresh an icon cache in the home folder, so there must be none."""
    icons = home / ".local/share/icons/hicolor"
    assert install(repo, home).returncode == 0
    assert not (icons / "icon-theme.cache").exists()

    # An older version of this script made one: the update removes it.
    manifest = home / ".local/share/nc-voice/install-manifest"
    (icons / "icon-theme.cache").write_text("old")
    with manifest.open("a") as file:
        file.write(f"cache\t{icons}/icon-theme.cache\t-\n")
    assert install(repo, home).returncode == 0
    assert not (icons / "icon-theme.cache").exists()
    assert "icon-theme.cache" not in manifest.read_text()
    assert install(repo, home, "--uninstall").returncode == 0
    assert snapshot(home) == {}


def test_uninstall_removes_the_icon_cache_of_an_older_version(repo: Path, home: Path) -> None:
    assert install(repo, home).returncode == 0
    cache = home / ".local/share/icons/hicolor/icon-theme.cache"
    cache.write_text("old")
    other = cache.parent / "scalable/apps/other.svg"
    other.write_text("<svg/>")
    with (home / ".local/share/nc-voice/install-manifest").open("a") as file:
        file.write(f"cache\t{cache}\t-\n")
    assert install(repo, home, "--uninstall").returncode == 0
    assert not cache.exists() and other.exists()


@pytest.mark.skipif(shutil.which("gtk-update-icon-cache") is None, reason="needs gtk-update-icon-cache")
def test_foreign_icon_cache_is_refreshed_and_kept(repo: Path, home: Path) -> None:
    cache = home / ".local/share/icons/hicolor/icon-theme.cache"
    cache.parent.mkdir(parents=True)
    cache.write_text("old")
    other = cache.parent / "scalable/apps/other.svg"
    other.parent.mkdir(parents=True)
    other.write_text("<svg xmlns='http://www.w3.org/2000/svg'/>")
    assert install(repo, home).returncode == 0
    assert APP_ID.encode() in cache.read_bytes()
    assert install(repo, home, "--uninstall").returncode == 0
    assert cache.exists() and APP_ID.encode() not in cache.read_bytes()


def test_uninstall_restores_an_empty_home(repo: Path, home: Path) -> None:
    assert install(repo, home).returncode == 0
    installed = snapshot(home)
    dry = install(repo, home, "--uninstall", "--dry-run")
    assert dry.returncode == 0 and f"Would remove {home}/.local/bin/nc-voice" in dry.stdout
    assert snapshot(home) == installed
    result = install(repo, home, "--uninstall")
    assert result.returncode == 0, result.stderr
    assert snapshot(home) == {}
    again = install(repo, home, "--uninstall")
    assert again.returncode == 0 and "Nothing to remove" in again.stdout


def test_uninstall_keeps_everything_it_did_not_create(repo: Path, home: Path) -> None:
    other = {
        ".local/bin/other-tool": "tool",
        ".local/share/applications/other.desktop": "[Desktop Entry]\nType=Application\nName=O\nExec=true\n",
        ".local/share/icons/hicolor/scalable/apps/other.svg": "<svg/>",
        ".local/share/nc-voice/models/model/data": "model",
        ".local/share/nc-voice/engine/abi/vosk.py": "engine",
        ".config/nc-voice/settings.json": "{}",
    }
    for name, text in other.items():
        (home / name).parent.mkdir(parents=True, exist_ok=True)
        (home / name).write_text(text)
    empty = home / ".local/share/icons/hicolor/symbolic"
    empty.mkdir()  # empty, but not ours
    before = snapshot(home)
    assert install(repo, home).returncode == 0
    result = install(repo, home, "--uninstall")
    assert result.returncode == 0, result.stderr
    after = {k: v for k, v in snapshot(home).items() if not k.endswith((".cache",))}
    assert after == before
    assert f"{home}/.config/nc-voice" in result.stdout
    assert f"{home}/.local/share/nc-voice/models" in result.stdout
    assert f"{home}/.local/share/nc-voice/engine" in result.stdout


def test_uninstall_keeps_a_file_the_user_edited(repo: Path, home: Path) -> None:
    assert install(repo, home).returncode == 0
    desktop = home / f".local/share/applications/{APP_ID}.desktop"
    desktop.write_text("mine")
    result = install(repo, home, "--uninstall")
    assert result.returncode == 0, result.stderr
    assert desktop.read_text() == "mine"
    assert f"Kept {desktop}" in result.stdout
    assert not (home / ".local/bin").exists()


@pytest.mark.parametrize("target", [
    ".local/bin/nc-voice",
    f".local/share/applications/{APP_ID}.desktop",
    f".local/share/icons/hicolor/{ICONS[1]}",
])
def test_install_refuses_to_overwrite_foreign_files(target: str, repo: Path, home: Path) -> None:
    (home / target).parent.mkdir(parents=True)
    (home / target).write_text("someone else's")
    before = snapshot(home)
    result = install(repo, home)
    assert result.returncode == 1
    assert target in result.stderr and "Nothing was changed" in result.stderr
    assert snapshot(home) == before


def test_identical_foreign_file_survives_uninstall(repo: Path, home: Path) -> None:
    icon = home / ".local/share/icons/hicolor" / ICONS[0]
    icon.parent.mkdir(parents=True)
    shutil.copy(repo / "data/icons/hicolor" / ICONS[0], icon)
    assert install(repo, home).returncode == 0
    assert install(repo, home, "--uninstall").returncode == 0
    assert icon.is_file()
    assert not (home / ".local/bin").exists()


def test_update_after_moving_the_checkout_and_changing_an_icon(repo: Path, home: Path) -> None:
    assert install(repo, home).returncode == 0
    moved = repo.parent / "moved"
    repo.rename(moved)
    (moved / "data/icons/hicolor" / ICONS[0]).write_text("<svg>new</svg>")
    result = install(moved, home)
    assert result.returncode == 0, result.stderr
    assert os.readlink(home / ".local/bin/nc-voice") == str(moved / "scripts/nc-voice")
    assert (home / ".local/share/icons/hicolor" / ICONS[0]).read_text() == "<svg>new</svg>"
    assert install(moved, home, "--uninstall").returncode == 0
    assert snapshot(home) == {}


def test_incomplete_checkout_is_refused(repo: Path, home: Path) -> None:
    (repo / "data" / f"{APP_ID}.desktop").unlink()
    result = install(repo, home)
    assert result.returncode == 1 and "is missing" in result.stderr
    assert snapshot(home) == {}


@pytest.mark.parametrize("exit_code, shown", [(0, False), (1, True)])
def test_missing_system_packages_are_reported(exit_code: int, shown: bool, repo: Path, home: Path) -> None:
    make_stub_python(home, f"cat >/dev/null; exit {exit_code}")
    result = install(repo, home)
    assert result.returncode == 0, result.stderr
    assert ("sudo apt install python3-gi" in result.stdout) is shown


def test_apt_line_is_the_same_in_readme_and_installer() -> None:
    line = re.search(r'^APT_LINE="(.+)"$', (ROOT / "scripts/install.sh").read_text(), re.M)
    assert line is not None
    assert line[1] in (ROOT / "README.md").read_text()


def test_real_data_files_can_be_installed(home: Path) -> None:
    if not (ROOT / "data" / f"{APP_ID}.desktop").is_file():
        pytest.skip("data/ is not there yet")
    result = install(ROOT, home)
    assert result.returncode == 0, result.stderr
    icons = {p.relative_to(ROOT / "data/icons/hicolor") for p in (ROOT / "data/icons/hicolor").rglob("*.svg")}
    assert len(icons) == 4
    for icon in icons:
        assert (home / ".local/share/icons/hicolor" / icon).is_file()
    desktop = (home / f".local/share/applications/{APP_ID}.desktop").read_text()
    assert f'Exec="{home}/.local/bin/nc-voice" --toggle' in desktop
    assert install(ROOT, home, "--uninstall").returncode == 0
    assert snapshot(home) == {}


# --- install-wakeword.sh ---------------------------------------------------------------


def fake_vosk_wheel(folder: Path) -> None:
    """A tiny wheel named vosk 0.3.45, so the test needs no network."""
    folder.mkdir()
    info = "vosk-0.3.45.dist-info"
    with zipfile.ZipFile(folder / "vosk-0.3.45-py3-none-any.whl", "w") as wheel:
        wheel.writestr("vosk.py", "FAKE = True\n")
        wheel.writestr(f"{info}/METADATA", "Metadata-Version: 2.1\nName: vosk\nVersion: 0.3.45\n")
        wheel.writestr(f"{info}/WHEEL", "Wheel-Version: 1.0\nGenerator: test\nRoot-Is-Purelib: true\nTag: py3-none-any\n")
        wheel.writestr(f"{info}/RECORD", f"vosk.py,,\n{info}/METADATA,,\n{info}/WHEEL,,\n{info}/RECORD,,\n")


def test_wakeword_install_repeat_and_uninstall(repo: Path, home: Path, tmp_path: Path) -> None:
    system = "/usr/bin/python3.12" if Path("/usr/bin/python3.12").exists() else "/usr/bin/python3"
    if subprocess.run([system, "-c", "import ensurepip, gi"], capture_output=True).returncode:
        pytest.skip("needs python3-venv and python3-gi")
    fake_vosk_wheel(tmp_path / "wheels")
    script = repo / "scripts/install-wakeword.sh"
    env = {"PIP_NO_INDEX": "1", "PIP_FIND_LINKS": str(tmp_path / "wheels")}
    venv = home / ".local/share/nc-voice/venv"
    for _ in range(2):  # the second run must work on the existing venv
        result = run(script, home=home, **env)
        assert result.returncode == 0, result.stdout + result.stderr
        check = subprocess.run([venv / "bin/python", "-c", "import gi, vosk; print(vosk.FAKE)"],
                               capture_output=True, text=True)
        assert check.stdout == "True\n", check.stderr
    # Both installers share one folder; whichever is removed last cleans it up.
    assert install(repo, home).returncode == 0
    assert run(script, "--uninstall", home=home).returncode == 0
    assert install(repo, home, "--uninstall").returncode == 0
    assert not (home / ".local/share/nc-voice").exists()
    assert run(script, home=home, **env).returncode == 0
    model = home / ".local/share/nc-voice/models/m"
    model.mkdir(parents=True)
    result = run(script, "--uninstall", home=home)
    assert result.returncode == 0, result.stderr
    assert not venv.exists() and model.is_dir()
    assert "Kept the speech model" in result.stdout and "Kept the speech engine" not in result.stdout
    assert run(script, home=home, **env).returncode == 0
    model.rmdir()
    model.parent.joinpath("..", "engine").mkdir()
    assert run(script, "--uninstall", home=home).returncode == 0
    assert not (home / ".local/share/nc-voice").exists()  # only empty folders were left
    model.mkdir(parents=True)
    engine = home / ".local/share/nc-voice/engine/abi"
    engine.mkdir(parents=True)
    result = run(script, "--uninstall", home=home)
    assert engine.is_dir() and "Kept the speech engine" in result.stdout and str(engine.parent) in result.stdout
    assert "Nothing to remove" in run(script, "--uninstall", home=home).stdout


def test_empty_download_folders_are_not_reported(repo: Path, home: Path) -> None:
    """A download that was cancelled or failed may have left them."""
    data = home / ".local/share/nc-voice"

    def leftovers() -> None:
        for name in ("engine", "models"):
            (data / name).mkdir(parents=True, exist_ok=True)

    leftovers()
    result = run(repo / "scripts/install-wakeword.sh", "--uninstall", home=home)
    assert result.returncode == 0 and "Kept" not in result.stdout, result.stdout + result.stderr
    result = install(repo, home, "--uninstall")  # was never installed
    assert result.returncode == 0 and str(data) not in result.stdout, result.stdout + result.stderr
    assert install(repo, home).returncode == 0
    leftovers()
    result = install(repo, home, "--uninstall")
    assert result.returncode == 0 and str(data / "engine") not in result.stdout, result.stdout + result.stderr
    assert not data.exists()
    (data / "engine/abi").mkdir(parents=True)  # a real one is kept and named
    result = install(repo, home, "--uninstall")
    assert str(data / "engine") in result.stdout and str(data / "models") not in result.stdout


def test_wakeword_reports_a_failed_download(repo: Path, home: Path, tmp_path: Path) -> None:
    (tmp_path / "none").mkdir()
    result = run(repo / "scripts/install-wakeword.sh", home=home,
                 PIP_NO_INDEX="1", PIP_FIND_LINKS=str(tmp_path / "none"))
    assert result.returncode == 1
    assert "Error:" in result.stderr
    assert "is installed" not in result.stdout


@pytest.mark.parametrize("args", [(), ("--uninstall",)])
def test_wakeword_leaves_a_foreign_venv_alone(args: tuple[str, ...], repo: Path, home: Path) -> None:
    make_stub_python(home, "exit 0")
    before = snapshot(home)
    result = run(repo / "scripts/install-wakeword.sh", *args, home=home)
    assert result.returncode == 1
    assert "was not made by this script" in result.stderr
    assert snapshot(home) == before


# --- run-tests.sh -------------------------------------------------------------------------


@pytest.mark.skipif(not (shutil.which("dbus-run-session") and shutil.which("xvfb-run")),
                    reason="needs dbus-run-session and xvfb-run")
def test_run_tests_isolates_the_user_and_passes_the_result_on(repo: Path, home: Path, tmp_path: Path) -> None:
    probe = tmp_path / "test_probe.py"
    probe.write_text(
        "import os\n"
        "def test_env():\n"
        "    e = os.environ\n"
        "    assert e['DISPLAY'] and e['DBUS_SESSION_BUS_ADDRESS'] != 'unix:path=/real/bus'\n"
        "    assert 'WAYLAND_DISPLAY' not in e and e['GSETTINGS_BACKEND'] == 'memory'\n"
        "    for n in ('CONFIG', 'DATA', 'STATE', 'CACHE'):\n"
        "        assert os.path.isdir(e[f'XDG_{n}_HOME']) and not e[f'XDG_{n}_HOME'].startswith(e['HOME'])\n"
        "    print('tmp=' + os.path.dirname(e['XDG_DATA_HOME']))\n"
        "def test_fails():\n"
        "    assert False\n")
    env = {"DBUS_SESSION_BUS_ADDRESS": "unix:path=/real/bus", "WAYLAND_DISPLAY": "wayland-0"}
    script = repo / "scripts/run-tests.sh"
    good = run(script, "-s", "-k", "test_env", str(probe), home=home, **env)
    assert good.returncode == 0, good.stdout + good.stderr
    assert "1 passed" in good.stdout
    folder = re.search(r"tmp=(\S+)", good.stdout)
    assert folder is not None and not Path(folder[1]).exists()  # cleaned up
    bad = run(script, str(probe), home=home, **env)
    assert bad.returncode == 1
    assert "1 failed, 1 passed" in bad.stdout


# --- packaging files ------------------------------------------------------------------------


def test_pyproject_matches_the_package() -> None:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
    version = re.search(r'__version__ = "(.+)"', (ROOT / "src/nc_voice/__init__.py").read_text())
    assert version is not None and project["version"] == version[1]
    assert "dependencies" not in project  # they come from apt
    pin = re.search(r'^VOSK_VERSION="([\d.]+)"', (ROOT / "scripts/install-wakeword.sh").read_text(), re.M)
    assert pin is not None
    assert project["optional-dependencies"]["wakeword"] == [f"vosk=={pin[1]}"]
    config = ROOT / "src/nc_voice/config.py"
    if config.is_file():
        code = "from nc_voice import config; print(config.WAKE_WORD.vosk_version, config.APP_ID)"
        out = subprocess.run([sys.executable, "-c", code], env={**os.environ, "PYTHONPATH": str(ROOT / "src")},
                             capture_output=True, text=True, check=True).stdout.split()
        assert out == [pin[1], APP_ID]


def test_license_is_the_complete_agpl_v3() -> None:
    text = (ROOT / "LICENSE").read_text()
    assert text.lstrip().startswith("GNU AFFERO GENERAL PUBLIC LICENSE\nVersion 3, 19 November 2007")
    assert "13. Remote Network Interaction" in text
    assert "END OF TERMS AND CONDITIONS" in text


def test_readme_success_signs_are_real() -> None:
    """A beginner must not take a failure for success."""
    text = (ROOT / "README.md").read_text()
    install_part = text[text.index("## Install"):text.index("## Your first conversation")]
    assert "Cloning into" not in text  # git prints it also before it fails
    assert install_part.index("sudo apt update") < install_part.index("sudo apt install python3-gi")
    assert "`fatal:`" in install_part and "`Abort.`" in install_part
    # Closing the terminal ends a program that was started in it.
    assert ".local/bin/nc-voice" not in install_part and "**Super**" in install_part


def test_readme_links_and_commands_exist() -> None:
    text = (ROOT / "README.md").read_text()
    for target in re.findall(r"\]\((?!https?://|#)([^)#]+)\)", text):
        assert (ROOT / target).exists(), target
    for name in re.findall(r"scripts/([\w.-]+)", text):
        assert name in SCRIPTS, name
    # One command per code block.
    for block in re.findall(r"^ *```bash\n(.*?)^ *```$", text, re.M | re.S):
        assert len(block.strip().splitlines()) == 1, block
    assert "not affiliated with or endorsed by Nextcloud GmbH" in text


def test_readme_download_errors_lead_to_the_right_step() -> None:
    text = (ROOT / "README.md").read_text()
    rows = [line for line in text.splitlines() if line.startswith("|")]

    def advice(message: str) -> str:
        [row] = [line for line in rows if message in line.split("|")[1]]
        return row.split("|")[2]

    assert "step 4" in advice("already exists")
    assert "internet" in advice("Could not resolve host")
    assert "#the-download-asks-for-a-login" in advice("Username for")
    assert not any("`fatal:`" in line.split("|")[1] for line in rows)  # says nothing about the cause


def test_readme_github_login_explains_the_code() -> None:
    text = (ROOT / "README.md").read_text()
    login = text[text.index("gh auth login"):text.index("gh repo clone")]
    steps = ["code", "Ctrl+Shift+C", "**Enter**", "browser", "Authorize", "Logged in as"]
    assert [login.index(step) for step in steps] == sorted(login.index(step) for step in steps)


def test_readme_status_matches_the_tests() -> None:
    text = (ROOT / "README.md").read_text()
    status = text[text.index("**Status:"):text.index("## What you need")]
    assert "only been tested with a fake server" not in status
    assert "real production server" in status and "real microphone" in status


def test_readme_says_what_the_idle_screen_does() -> None:
    text = (ROOT / "README.md").read_text()
    [row] = [line for line in text.splitlines() if line.startswith('| "Hey Nextcloud" does nothing')]
    assert "Screen Blank" in row
