# SPDX-License-Identifier: AGPL-3.0-or-later
"""Import the speech engine (the Python package ``vosk``), and try it out safely.

The engine contains compiled code. If that code crashes, it takes the whole process
down. So ``check`` first does everything once in a child process, which runs this
file as a script. Standard library only, because the child imports nothing else.
"""

from __future__ import annotations

import importlib
import importlib.util
import json
import signal
import subprocess
import sys
import sysconfig
from importlib.machinery import PathFinder
from pathlib import Path
from typing import Any

_CHECK_LIMIT_S = 60
_IMPORTED = "imported"


class EngineError(Exception):
    """The engine cannot be imported, or crashes while it is imported."""


class ModelError(Exception):
    """The engine was imported, but it does not work with this model. Usually the model is
    damaged: that can end in an error or in a crash. It can also be the engine."""


def abi() -> str:
    """Python version and processor, for example ``cpython-312-x86_64-linux-gnu``."""
    return sysconfig.get_config_var("SOABI") or ""


def load(folder: Path | None) -> Any:
    """Import vosk from ``folder``, or from the normal places if ``folder`` is None.

    The folder is searched last, and only during this import. So it never replaces
    a module of the system, for this app or for vosk.
    """
    if folder is None or "vosk" in sys.modules:
        return importlib.import_module("vosk")
    entry = str(folder)
    importlib.invalidate_caches()
    spec = PathFinder.find_spec("vosk", [entry])
    if spec is None or spec.loader is None:
        raise ImportError(f"no vosk in {entry}")
    module = importlib.util.module_from_spec(spec)
    sys.path.append(entry)
    sys.modules["vosk"] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        del sys.modules["vosk"]
        raise
    finally:
        sys.path.remove(entry)
    return module


def check(folder: Path | None, model: Path | None = None) -> None:
    """Try the engine in a child process, with ``model`` if given. Blocks up to a minute.

    Raises EngineError or ModelError.
    """
    arguments = json.dumps({"path": sys.path, "folder": folder and str(folder), "model": model and str(model)})
    result = subprocess.run(
        [sys.executable, "-P", __file__, arguments],
        stdin=subprocess.DEVNULL, capture_output=True, text=True, errors="replace",
    )
    if result.returncode == 0:
        return
    detail = f"exit code {result.returncode}: {result.stderr.strip()[-500:]}"
    if model is not None and _IMPORTED in result.stdout:
        raise ModelError(detail)
    raise EngineError(detail)


def _main(arguments: str) -> None:
    signal.alarm(_CHECK_LIMIT_S)  # ends this process, also if the app is gone by then
    options = json.loads(arguments)
    sys.path[:] = options["path"]
    vosk = load(options["folder"] and Path(options["folder"]))
    vosk.SetLogLevel(-1)
    print(_IMPORTED, flush=True)
    if options["model"]:
        recognizer = vosk.KaldiRecognizer(vosk.Model(options["model"]), 16_000)
        recognizer.AcceptWaveform(bytes(16_000))
        recognizer.FinalResult()


if __name__ == "__main__":
    _main(sys.argv[1])
