# SPDX-License-Identifier: AGPL-3.0-or-later
"""The real program as its own process: start, single instance, tray, quit."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

SRC = Path(__file__).parent.parent / "src"
SMOKE = [pytest.mark.gtk, pytest.mark.dbus, pytest.mark.gst]


def environment(**extra: str) -> dict[str, str]:
    return {**os.environ, "PYTHONPATH": str(SRC), "GSETTINGS_BACKEND": "memory", **extra}


def run(*arguments: str, **extra: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", "nc_voice", *arguments], env=environment(**extra),
        capture_output=True, text=True, timeout=15,
    )


@pytest.fixture
def background(tmp_path):
    """A running ``nc-voice --background --debug``; yields (process, log reader)."""
    log = tmp_path / "log"
    with log.open("w") as output:
        process = subprocess.Popen(
            [sys.executable, "-m", "nc_voice", "--background", "--debug"], env=environment(),
            stdout=output, stderr=subprocess.STDOUT,
        )
    yield process, log.read_text
    if process.poll() is None:
        process.kill()
    process.wait(10)


def wait_for(condition, timeout: float = 10.0) -> None:
    end = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < end, "timed out"
        time.sleep(0.05)


def owns_name() -> bool:
    from gi.repository import Gio, GLib

    bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
    return bus.call_sync(
        "org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus", "NameHasOwner",
        GLib.Variant("(s)", ("io.github.funana777.NCVoice",)), None, Gio.DBusCallFlags.NONE,
        2000, None,
    ).unpack()[0]


def test_version():
    result = run("--version")
    assert (result.returncode, result.stdout) == (0, "nc-voice 0.1.0\n")


@pytest.mark.usefixtures("xdg_dirs")
class TestProcess:
    pytestmark = SMOKE

    def test_starts_and_quits(self):
        result = run(NC_VOICE_SMOKE="1")
        assert result.returncode == 0, result.stderr
        assert "SMOKE OK" in result.stderr
        assert "Traceback" not in result.stderr and "CRITICAL" not in result.stderr

    def test_starts_without_vosk(self, tmp_path):
        (tmp_path / "vosk.py").write_text("raise ImportError('not installed')\n")
        result = run(NC_VOICE_SMOKE="1", PYTHONPATH=f"{tmp_path}:{SRC}")
        assert result.returncode == 0 and "SMOKE OK" in result.stderr, result.stderr

    def test_second_start_reaches_the_first(self, background):
        process, log = background
        wait_for(owns_name)
        assert run("--toggle").returncode == 0
        assert run().returncode == 0
        assert process.poll() is None
        assert subprocess.run(
            ["gapplication", "action", "io.github.funana777.NCVoice", "quit"], timeout=10
        ).returncode == 0
        assert process.wait(10) == 0, log()
        assert "Traceback" not in log()

    # SIGHUP: the terminal that started the app was closed.
    @pytest.mark.parametrize("number", [signal.SIGTERM, signal.SIGHUP])
    def test_signal_quits_cleanly(self, background, number):
        process, log = background
        wait_for(owns_name)
        assert run("--background").returncode == 0  # answered: the first one has started
        process.send_signal(number)
        assert process.wait(10) == 0, log()
        assert "Traceback" not in log()
