# SPDX-License-Identifier: AGPL-3.0-or-later
"""Wake word: rules, model download, service states, and the real Vosk model."""

from __future__ import annotations

import array
import dataclasses
import errno
import gc
import hashlib
import io
import random
import shutil
import subprocess
import sys
import tarfile
import threading
import time
import wave
import weakref
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest
import requests

gi = pytest.importorskip("gi")
gi.require_version("Gst", "1.0")

from gi.repository import GLib, Gst  # noqa: E402

from fakes import FakeScheduler  # noqa: E402
from nc_voice import config, vosk_engine, wakeword  # noqa: E402
from nc_voice.types import Download, ErrorKind, WakeWordStatus as S  # noqa: E402
from nc_voice.wakeword import (  # noqa: E402
    Downloader, WakeWordListener, WakeWordService, engine_installed, engine_path, model_installed, model_path,
    phrase_detected,
)
from nc_voice.worker import Worker  # noqa: E402

RATE = 16_000
LIVE_SILENCE = "audiotestsrc is-live=true wave=silence"


def wait_until(condition, timeout_s=10.0) -> bool:
    context, end = GLib.MainContext.default(), time.monotonic() + timeout_s
    while not condition() and time.monotonic() < end:
        context.iteration(False)
        time.sleep(0.001)
    return condition()


def spin(ms: int) -> None:
    end = time.monotonic() + ms / 1000
    wait_until(lambda: time.monotonic() >= end)


class ManualRunner:
    """Runs a job only when the test says so."""

    def __init__(self):
        self.jobs = []

    def submit(self, fn, on_done, on_error):
        self.jobs.append((fn, on_done, on_error))

    def run(self):
        fn, on_done, on_error = self.jobs.pop(0)
        try:
            result = fn()
        except Exception as e:
            on_error(e)
        else:
            on_done(result)


# -- rules -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("hey next cloud", True), ("[unk] hey next cloud", True), ("hey next cloud [unk]", True),
        ("hey hey next cloud", True),
        ("next cloud [unk]", False), ("hey next [unk]", False), ("[unk]", False), ("", False),
        ("hey next [unk] cloud", False), ("hey next clouds", False), ("they next cloud", False),
        ("cloud next hey", False),
    ],
)
def test_phrase_detected(text, expected):
    assert phrase_detected(text) is expected


def words(*items):
    return [{"word": w, "start": a, "end": b} for w, a, b in items]


def test_a_hole_before_the_last_word_is_not_the_phrase():
    phrase = config.WAKE_WORD.phrase
    spoken = words(("hey", 0.1, 0.3), ("next", 0.6, 0.9), ("cloud", 0.95, 1.3))
    hole = words(("hey", 0.1, 0.3), ("next", 0.3, 0.6), ("cloud", 0.9, 1.3))
    assert wakeword._phrase_in_words(spoken, phrase)
    assert not wakeword._phrase_in_words(hole, phrase)
    assert not wakeword._phrase_in_words(spoken[1:], phrase)
    assert not wakeword._phrase_in_words([], phrase)


def install_fake_model() -> None:
    for name in ("am/final.mdl", "conf/model.conf"):
        path = model_path() / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x")


def test_model_installed(xdg_dirs):
    assert model_path() == xdg_dirs["XDG_DATA_HOME"] / "nc-voice" / "models" / config.WAKE_WORD.model_name
    assert not model_installed()
    install_fake_model()
    assert model_installed()
    (model_path() / "am" / "final.mdl").unlink()
    assert not model_installed()


# -- download --------------------------------------------------------------


NAME = config.WAKE_WORD.model_name
MODEL = {f"{NAME}/am/final.mdl": bytes(300_000), f"{NAME}/conf/model.conf": b"--x=1"}
# Like the real package: it imports a module that the system does not have.
VOSK = b"""
import only_ours, os, requests
WHERE = os.path.dirname(__file__), only_ours.__file__, requests.__file__
def SetLogLevel(level): pass
class Model:
    def __init__(self, path):
        assert os.path.isfile(path + "/am/final.mdl")
class KaldiRecognizer:
    def __init__(self, model, rate, grammar=None): pass
    def SetWords(self, on): pass
    def AcceptWaveform(self, data): return False
    def PartialResult(self): return '{"partial": ""}'
    def FinalResult(self): return '{"text": ""}'
"""
# "requests" stands for a system module that must not be replaced.
WHEEL = {"vosk/__init__.py": VOSK, "requests/__init__.py": b"raise ImportError('shadowed')"}
CRASH = {"vosk/__init__.py": b"import os; os.abort()"}


def make_zip(files: dict[str, bytes]) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        for name, content in files.items():
            z.writestr(name, content)
    return out.getvalue()


def make_tar(files: dict[str, bytes]) -> bytes:
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w:gz") as t:
        for name, content in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(content)
            t.addfile(info, io.BytesIO(content))
    return out.getvalue()


SDIST = {"ours-1/only_ours.py": b"", "ours-1/setup.py": b"raise SystemExit('never run')"}


@pytest.fixture
def serve():
    """serve(...) -> (design whose downloads come from a local server, server).

    server.paths lists the requests. ``status``, ``sha`` and ``before_end`` are about the model."""
    servers = []

    def start(*, wheel=None, sdist=None, model=None, status=200, sha=None, before_end=None):
        bodies = {
            "/vosk.whl": wheel or make_zip(WHEEL), "/ours.tar.gz": sdist or make_tar(SDIST),
            "/m.zip": model if model is not None else make_zip(MODEL),
        }

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                server.paths.append(self.path)
                server.agents.add(self.headers["User-Agent"])
                body, is_model = bodies[self.path], self.path == "/m.zip"
                self.send_response(status if is_model else 200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                try:
                    self.wfile.write(body[: len(body) // 2])
                    self.wfile.flush()
                    if before_end is not None and is_model:
                        before_end.wait(5)
                    self.wfile.write(body[len(body) // 2:])
                except OSError:
                    pass  # the client cancelled

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        server.paths, server.agents = [], set()
        threading.Thread(target=server.serve_forever, daemon=True).start()
        servers.append(server)

        def item(path, **kw):
            return Download(f"http://127.0.0.1:{server.server_port}{path}",
                            hashlib.sha256(bodies[path]).hexdigest(), len(bodies[path]), **kw)

        model_item = item("/m.zip")
        design = dataclasses.replace(
            config.WAKE_WORD, model=dataclasses.replace(model_item, sha256=sha or model_item.sha256),
            engine={vosk_engine.abi(): (item("/vosk.whl"), item("/ours.tar.gz", module="ours-1/only_ours.py"))},
        )
        return design, server

    yield start
    for server in servers:
        server.shutdown()
        server.server_close()


@pytest.fixture
def worker():
    w = Worker()
    yield w
    w.shutdown()


@pytest.fixture
def no_vosk(monkeypatch):
    """No vosk outside our folder, and none imported, also when the tests have the real one."""
    real = wakeword.importlib.util.find_spec
    monkeypatch.setattr(wakeword.importlib.util, "find_spec", lambda name: None if name == "vosk" else real(name))
    for name in ("vosk", "only_ours"):
        monkeypatch.setitem(sys.modules, name, None)
        del sys.modules[name]


def download(design):
    progress, done = [], []
    main = threading.main_thread()
    Downloader(design).start(
        True, True,
        lambda f: progress.append((f, threading.current_thread() is main)),
        lambda e: done.append(e),
    )
    assert wait_until(lambda: done)
    spin(20)
    assert len(done) == 1
    assert all(on_main and 0 <= f <= 1 for f, on_main in progress)
    return done[0], [f for f, _ in progress]


def nothing_left_behind() -> bool:
    """Only finished parts, if any, are in our folders."""
    found = [*config.models_dir().glob("*"), *config.engine_dir().glob("*")]
    return set(found) <= {model_path(), engine_path()}


def nothing_installed() -> bool:
    """Not even an empty folder: the uninstall scripts would report it."""
    return not config.models_dir().exists() and not config.engine_dir().exists()


def test_download_installs_engine_and_model(serve):
    design, server = serve()
    error, progress = download(design)
    assert error is None
    assert model_installed() and engine_installed() and nothing_left_behind()
    assert (model_path() / "am" / "final.mdl").stat().st_size == 300_000
    assert (engine_path() / "only_ours.py").is_file()
    assert config.engine_dir().stat().st_mode & 0o777 == 0o700
    assert progress == sorted(progress) and progress[-1] == 1.0
    assert server.paths == ["/vosk.whl", "/ours.tar.gz", "/m.zip"]
    assert server.agents == {config.user_agent()}


def test_download_replaces_incomplete_parts(serve):
    install_fake_model()
    (model_path() / "am" / "final.mdl").unlink()
    (engine_path() / "vosk").mkdir(parents=True)
    assert download(serve()[0])[0] is None
    assert model_installed() and engine_installed() and nothing_left_behind()


def test_leftovers_of_a_killed_app_are_removed_at_the_next_start():
    for folder in (config.models_dir(), config.engine_dir()):
        (folder / ".extract-old" / "content").mkdir(parents=True)
    (config.models_dir() / ".download.zip").write_bytes(b"x")
    install_fake_model()
    WakeWordService(ManualRunner(), lambda: None)
    assert nothing_left_behind() and model_installed()


@pytest.mark.parametrize("change", [{"sha": "0" * 64}, {"model": b"no zip file"}, {"model": make_zip({"a/b": b""})},
                                    {"wheel": b"no zip file"}, {"sdist": b"no archive"}])
def test_damaged_download(serve, change):
    error, _ = download(serve(**change)[0])
    assert (error.kind, error.message) == (ErrorKind.PROTOCOL, "The download was damaged. Please try again.")
    assert nothing_installed()


def test_more_bytes_than_expected(serve):
    design, _ = serve()
    design = dataclasses.replace(design, model=dataclasses.replace(design.model, size=1000))
    assert download(design)[0].kind is ErrorKind.PROTOCOL
    assert nothing_installed()


UNSAFE = ["../evil.txt", f"{NAME}/../../evil.txt", "/tmp/ncv-evil.txt"]


@pytest.mark.parametrize(("part", "name"), [
    *((part, name) for part in ("model", "wheel") for name in [*UNSAFE, "..\\evil.txt"]),
    ("sdist", "../evil.txt"), ("sdist", "ours-1/../../evil.txt"),
])
def test_unsafe_paths_in_an_archive(serve, xdg_dirs, part, name):
    make, files = {"model": (make_zip, MODEL), "wheel": (make_zip, WHEEL), "sdist": (make_tar, SDIST)}[part]
    error, _ = download(serve(**{part: make({**files, name: b"evil"})})[0])
    assert error.kind is ErrorKind.PROTOCOL
    assert nothing_installed()
    assert not list(xdg_dirs["XDG_DATA_HOME"].rglob("*evil*")) and not Path("/tmp/ncv-evil.txt").exists()


def test_http_error_and_no_connection(serve):
    design, _ = serve(status=404)
    assert download(design)[0].kind is ErrorKind.NETWORK
    dead = dataclasses.replace(design, model=dataclasses.replace(design.model, url="http://127.0.0.1:1/m.zip"))
    error = download(dead)[0]
    assert error.kind is ErrorKind.NETWORK and "internet" in error.message
    assert nothing_installed()


def test_full_disk(serve, monkeypatch):
    def full(*_args):
        raise OSError(errno.ENOSPC, "No space left on device")

    design, _ = serve()
    with monkeypatch.context() as m:
        m.setattr(zipfile.ZipFile, "extract", full)
        assert "disk is full" in download(design)[0].message
    assert nothing_installed()
    assert download(design)[0] is None  # a new try works


@pytest.mark.parametrize("wheel", [CRASH, {"vosk/__init__.py": b"import missing_module"}])
def test_engine_that_does_not_work_is_not_installed(serve, wheel):
    """A crash ends only the child process: this test process goes on."""
    error, _ = download(serve(wheel=make_zip(wheel))[0])
    assert error.message == "The speech engine does not work on this computer."
    assert nothing_installed()


def test_cancel_and_start_again(worker, serve):
    gate = threading.Event()
    design, server = serve(before_end=gate)
    downloader, done = Downloader(design), []
    downloader.start(True, True, lambda f: None, done.append)
    with pytest.raises(RuntimeError):
        downloader.start(True, True, lambda f: None, done.append)
    assert wait_until(lambda: "/m.zip" in server.paths)
    downloader.cancel()  # while the server is silent: the user does not wait for it
    assert len(done) == 1 and "cancelled" in done[0].message and not downloader.running
    assert nothing_installed()  # at once: when the app quits, nothing waits for the worker
    downloader.start(True, True, lambda f: None, done.append)
    gate.set()
    assert wait_until(lambda: len(done) == 2 and nothing_left_behind())
    spin(50)
    assert done[1:] == [None] and model_installed() and engine_installed()


def test_cancelled_download_leaves_nothing(serve):
    gate = threading.Event()
    design, server = serve(before_end=gate)
    downloader = Downloader(design)
    downloader.start(True, True, lambda f: None, lambda e: None)
    assert wait_until(lambda: "/m.zip" in server.paths)
    downloader.cancel()
    gate.set()
    assert wait_until(nothing_installed)


# -- the pinned files -------------------------------------------------------


def test_every_download_is_pinned():
    design = config.WAKE_WORD
    # Ubuntu 24.04, 25.10 and 26.04
    assert set(design.engine) == {f"cpython-{python}-{machine}-linux-gnu"
                                  for python in (312, 313, 314) for machine in ("x86_64", "aarch64")}
    for abi, engine in design.engine.items():
        python, machine = abi.split("-")[1:3]
        names = [item.url.rsplit("/", 1)[1] for item in engine]
        assert [name.split("-")[0] for name in names] == ["vosk", "cffi", "tqdm", "srt"]
        assert names[0].startswith(f"vosk-{design.vosk_version}-") and names[0].endswith(f"{machine}.whl")
        assert f"-cp{python}-" in names[1] and names[1].endswith(f"{machine}.whl")
        assert all(item.url.startswith("https://files.pythonhosted.org/packages/") for item in engine)
    for item in (design.model, *(item for engine in design.engine.values() for item in engine)):
        assert len(item.sha256) == 64 and set(item.sha256) <= set("0123456789abcdef") and item.size > 0
        assert item.url.startswith("https://") and bool(item.module) == item.url.endswith(".tar.gz")


# -- service (fake Vosk) ---------------------------------------------------


class FakeVosk:
    """Hears the phrase in every chunk that is not silent."""

    def __init__(self):
        self.models = 0
        outer = self

        class Model:
            def __init__(self, path):
                outer.models += 1
                assert path == str(model_path())

        class KaldiRecognizer:
            def __init__(self, model, rate, grammar):
                assert isinstance(model, Model) and rate == RATE
                self.loud = False

            def SetWords(self, _on):
                pass

            def AcceptWaveform(self, data):
                self.loud = any(data)
                return False

            def PartialResult(self):
                return '{"partial": "%s"}' % ("hey next cloud" if self.loud else "")

            def FinalResult(self):
                run = '{"word": "hey", "start": 0, "end": 1}, {"word": "next", "start": 1, "end": 2}, ' \
                      '{"word": "cloud", "start": 2, "end": 3}'
                return '{"result": [%s]}' % (run if self.loud else "")

            def Reset(self):
                pass

        self.module = SimpleNamespace(Model=Model, KaldiRecognizer=KaldiRecognizer, SetLogLevel=lambda n: None)


@pytest.fixture
def fake_vosk(monkeypatch):
    fake = FakeVosk()
    real_import, real_find = wakeword.importlib.import_module, wakeword.importlib.util.find_spec
    monkeypatch.setattr(wakeword.importlib, "import_module",
                        lambda name: fake.module if name == "vosk" else real_import(name))
    monkeypatch.setattr(wakeword.importlib.util, "find_spec",
                        lambda name: object() if name == "vosk" else real_find(name))
    monkeypatch.setattr(vosk_engine, "check", lambda *_args: None)
    install_fake_model()
    return fake


def service(runner, source=LIVE_SILENCE, clock=time.monotonic):
    heard, seen = [], []
    s = WakeWordService(runner, lambda: heard.append(1), source_desc=source, clock=clock)
    s.connect_status(seen.append)
    return s, heard, seen


def mic(s):
    """The running source element, or None."""
    return s._listener._pipeline.iterate_sources().next()[1] if s._listener is not None else None


def test_enable_without_vosk_downloads_nothing(no_vosk):
    runner = ManualRunner()
    s, _, seen = service(runner)
    assert s.enable() is S.NOT_DOWNLOADED
    assert seen == [S.NOT_DOWNLOADED] and runner.jobs == []
    assert list(s.missing()) == ["speech engine", "speech model"]


def test_enable_on_another_kind_of_computer(no_vosk, monkeypatch):
    monkeypatch.setattr(vosk_engine, "abi", lambda: "cpython-399-riscv64-linux-gnu")
    s, _, _ = service(ManualRunner())
    assert s.enable() is S.UNSUPPORTED


@pytest.mark.parametrize("content", ["raise ImportError('broken')", "import os; os.abort()"])
def test_a_broken_installed_vosk_does_not_count(monkeypatch, tmp_path, content):
    (tmp_path / "vosk.py").write_text(content)
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.delitem(sys.modules, "vosk", raising=False)
    install_fake_model()
    s, _, _ = service(ManualRunner())
    assert s.enable() is S.NOT_DOWNLOADED and list(s.missing()) == ["speech engine"]


def test_an_installed_vosk_is_not_downloaded_again(monkeypatch, tmp_path):
    """For example from scripts/install-wakeword.sh."""
    (tmp_path / "vosk.py").write_text(VOSK.decode().replace("only_ours, ", "").replace(", only_ours.__file__", ""))
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.delitem(sys.modules, "vosk", raising=False)
    runner = ManualRunner()
    s, _, _ = service(runner)
    assert s.enable() is S.NOT_DOWNLOADED and list(s.missing()) == ["speech model"]
    install_fake_model()
    assert s.enable() is S.LOADING
    runner.run()
    assert s.status is S.LISTENING
    s.disable()
    del sys.modules["vosk"]


def test_engine_that_starts_to_crash_does_not_end_the_app(no_vosk, serve, worker):
    """For example a file that was damaged later. Switching on again offers a new download."""
    install_fake_model()
    (engine_path() / "vosk").mkdir(parents=True)
    (engine_path() / "vosk" / "__init__.py").write_bytes(CRASH["vosk/__init__.py"])
    s = WakeWordService(worker, lambda: None, design=serve()[0], source_desc=LIVE_SILENCE)
    assert s.enable() is S.LOADING
    assert wait_until(lambda: s.status is not S.LOADING)
    assert s.status is S.NOT_DOWNLOADED and list(s.missing()) == ["speech engine"]
    done = []
    s.download(lambda f: None, done.append)
    assert wait_until(lambda: done) and done == [None]
    s.enable()
    assert wait_until(lambda: s.status is S.LISTENING)
    s.disable()


def test_enable_without_model_downloads_nothing(fake_vosk):
    shutil.rmtree(model_path())
    runner = ManualRunner()
    s, _, _ = service(runner)
    assert s.enable() is S.NOT_DOWNLOADED and list(s.missing()) == ["speech model"]
    assert runner.jobs == []
    s.pause()
    s.resume()
    assert s.status is S.NOT_DOWNLOADED and mic(s) is None


@pytest.mark.gst
def test_listen_pause_resume_disable(fake_vosk):
    runner = ManualRunner()
    s, _, seen = service(runner)
    assert s.enable() is S.LOADING and mic(s) is None
    runner.run()
    assert s.status is S.LISTENING
    source = mic(s)
    s.pause()
    assert source.get_state(0)[1] == Gst.State.NULL
    assert s.status is S.PAUSED and mic(s) is None
    s.resume()
    assert s.status is S.LISTENING and mic(s) is not None
    assert s.enable() is S.LISTENING
    source = mic(s)
    s.disable()
    assert source.get_state(0)[1] == Gst.State.NULL
    assert seen == [S.LOADING, S.LISTENING, S.PAUSED, S.LISTENING, S.OFF]
    assert fake_vosk.models == 1 and runner.jobs == []
    s.resume()
    s.pause()
    assert s.status is S.OFF


@pytest.mark.gst
def test_pause_while_the_model_is_loading(fake_vosk):
    runner = ManualRunner()
    s, _, seen = service(runner)
    s.enable()
    s.pause()
    assert s.status is S.PAUSED
    runner.run()
    assert s.status is S.PAUSED and mic(s) is None
    s.resume()
    assert s.status is S.LISTENING
    s.disable()
    assert seen == [S.LOADING, S.PAUSED, S.LISTENING, S.OFF]


@pytest.mark.gst
def test_pause_and_resume_while_the_model_is_loading(fake_vosk):
    runner = ManualRunner()
    s, _, _ = service(runner)
    s.enable()
    s.pause()
    s.resume()
    assert s.status is S.LOADING and len(runner.jobs) == 1
    runner.run()
    assert s.status is S.LISTENING
    s.disable()


@pytest.mark.gst
def test_enable_paused_never_opens_the_microphone(fake_vosk):
    """Switched on during a conversation or a sound, with and without a loaded model."""
    runner = ManualRunner()
    s, _, seen = service(runner)
    assert s.enable(paused=True) is S.PAUSED
    runner.run()
    assert s.enable(paused=True) is S.PAUSED and runner.jobs == []
    assert mic(s) is None and S.LISTENING not in seen
    s.resume()
    assert s.status is S.LISTENING
    source = mic(s)
    assert s.enable(paused=True) is S.PAUSED
    assert source.get_state(0)[1] == Gst.State.NULL
    s.disable()


@pytest.mark.gst
def test_disable_while_the_model_is_loading(fake_vosk):
    runner = ManualRunner()
    s, _, _ = service(runner)
    s.enable()
    s.disable()
    runner.run()
    assert s.status is S.OFF and mic(s) is None
    s.enable()
    runner.run()
    assert s.status is S.LISTENING
    s.disable()


def test_model_that_cannot_be_loaded(fake_vosk):
    def broken(_path):
        raise Exception("Failed to create a model")

    fake_vosk.module.Model = broken
    runner = ManualRunner()
    s, _, _ = service(runner)
    s.enable()
    runner.run()
    assert s.status is S.ERROR and mic(s) is None


@pytest.mark.gst
def test_microphone_error_and_recovery(fake_vosk):
    runner = ManualRunner()
    s, _, _ = service(runner, source="filesrc location=/nonexistent/x.wav ! wavparse")
    s.enable()
    runner.run()
    assert s.status is S.ERROR and mic(s) is None
    s._source_desc = f"{LIVE_SILENCE} ! identity error-after=5"
    s.pause()
    s.resume()  # the next conversation has ended: try again
    assert s.status is S.LISTENING
    assert wait_until(lambda: s.status is S.ERROR)
    assert mic(s) is None
    s.disable()  # else it tries again during a later test


@pytest.fixture
def retry_clock(monkeypatch):
    clock = FakeScheduler()
    monkeypatch.setattr(wakeword, "GLibScheduler", lambda: clock, raising=False)
    return clock


BROKEN_MIC = "filesrc location=/nonexistent/x.wav ! wavparse"


@pytest.mark.gst
def test_microphone_is_tried_again_after_an_error(fake_vosk, retry_clock, caplog):
    """For example a microphone that was unplugged, or a sound server that restarted."""
    runner = ManualRunner()
    s, _, _ = service(runner, source=BROKEN_MIC)
    s.enable()
    runner.run()
    assert s.status is S.ERROR
    tries = [retry_clock.now_ms]
    real_start = WakeWordListener.start

    def start(self):
        tries.append(retry_clock.now_ms)
        real_start(self)

    WakeWordListener.start = start
    try:
        retry_clock.advance(140_000)
    finally:
        WakeWordListener.start = real_start
    assert tries == [0, 5_000, 20_000, 80_000, 140_000]
    assert len([r for r in caplog.records if r.levelname == "ERROR"]) == 1  # not one line per try

    s._source_desc = LIVE_SILENCE
    retry_clock.advance(60_000)
    assert s.status is S.LISTENING and mic(s) is not None and retry_clock.pending == 0

    # After a while with sound the waits are short again.
    assert wait_until(lambda: s._listener.got_audio)
    s._source_desc = BROKEN_MIC
    s._listener._fail(ErrorKind.MIC_UNAVAILABLE, "unplugged")
    s._source_desc = LIVE_SILENCE
    retry_clock.advance(5_000)
    assert s.status is S.LISTENING
    s.disable()


@pytest.mark.gst
@pytest.mark.parametrize("stop", ["pause", "disable"])
def test_no_retry_while_paused_or_off(fake_vosk, retry_clock, stop):
    runner = ManualRunner()
    s, _, _ = service(runner, source=BROKEN_MIC)
    s.enable()
    runner.run()
    assert retry_clock.pending == 1
    s._source_desc = LIVE_SILENCE
    getattr(s, stop)()
    assert retry_clock.pending == 0
    retry_clock.advance(120_000)
    assert mic(s) is None


@pytest.mark.gst
def test_cooldown_after_resume(fake_vosk):
    now = [100.0]
    runner = ManualRunner()
    s, heard, _ = service(runner, source="audiotestsrc is-live=true volume=0.5", clock=lambda: now[0])
    s.enable()
    runner.run()
    assert wait_until(lambda: heard)
    s.pause()
    heard.clear()
    s.resume()
    spin(700)
    assert not heard
    now[0] += config.WAKE_WORD.cooldown_ms / 1000 + 0.01
    assert wait_until(lambda: heard)
    s.disable()


@pytest.mark.gst
def test_pause_from_the_detection_callback(fake_vosk):
    """What the app does: only one detection arrives and the microphone is closed."""
    runner, heard = ManualRunner(), []
    s = WakeWordService(runner, lambda: (heard.append(1), s.pause()), source_desc="audiotestsrc is-live=true")
    s.enable()
    runner.run()
    assert wait_until(lambda: heard)
    assert s.status is S.PAUSED and mic(s) is None
    spin(500)
    assert heard == [1]
    s.disable()


@pytest.mark.gst
def test_stopped_listeners_are_freed(fake_vosk):
    model = fake_vosk.module.Model(str(model_path()))
    listener = WakeWordListener(model, lambda: None, lambda e: None, source_desc=LIVE_SILENCE)
    listener.start()
    pipeline = listener._pipeline
    watched = weakref.ref(pipeline)
    spin(150)
    listener.stop()
    del pipeline
    gc.collect()
    assert watched() is None


def test_download_through_the_service(no_vosk, worker, serve):
    """From nothing to listening, in one go and without a restart."""
    before = list(sys.path)
    design, server = serve()
    s = WakeWordService(worker, lambda: None, design=design, source_desc=LIVE_SILENCE)
    seen, done = [], []
    s.connect_status(seen.append)
    assert s.enable() is S.NOT_DOWNLOADED
    s.download(lambda f: None, done.append)
    assert s.enable() is S.DOWNLOADING
    assert wait_until(lambda: done)
    assert done == [None] and seen == [S.NOT_DOWNLOADED, S.DOWNLOADING, S.OFF]
    s.enable()
    assert wait_until(lambda: s.status is S.LISTENING)
    s.disable()
    # Our folder has a "requests" too, but the one of the system stays in use.
    ours, helper, system = sys.modules["vosk"].WHERE
    assert ours == str(engine_path() / "vosk") and helper == str(engine_path() / "only_ours.py")
    assert system == requests.__file__ and sys.path == before

    # The next start of the app downloads nothing.
    count = len(server.paths)
    again = WakeWordService(worker, lambda: None, design=design, source_desc=LIVE_SILENCE)
    assert again.missing() == {} and again.enable() is S.LOADING
    assert wait_until(lambda: again.status is S.LISTENING)
    again.disable()
    assert len(server.paths) == count


def test_only_the_missing_part_is_downloaded(no_vosk, worker, serve):
    install_fake_model()
    design, server = serve()
    s, done = WakeWordService(worker, lambda: None, design=design), []
    s.download(lambda f: None, done.append)
    assert wait_until(lambda: done)
    assert done == [None] and server.paths == ["/vosk.whl", "/ours.tar.gz"] and s.missing() == {}


def test_cancel_through_the_service(no_vosk, worker, serve):
    gate = threading.Event()
    s, done = WakeWordService(worker, lambda: None, design=serve(before_end=gate)[0]), []
    s.download(lambda f: None, done.append)
    s.disable()
    assert len(done) == 1 and "cancelled" in done[0].message and s.status is S.OFF
    gate.set()
    assert wait_until(nothing_installed)


def test_failed_download_through_the_service(no_vosk, worker, serve):
    design, _ = serve(sha="0" * 64)
    s, done = WakeWordService(worker, lambda: None, design=design), []
    s.download(lambda f: None, done.append)
    assert wait_until(lambda: done)
    assert done[0].kind is ErrorKind.PROTOCOL and s.status is S.NOT_DOWNLOADED


# -- damaged parts ---------------------------------------------------------


def picky_wheel(damage: str) -> dict[str, bytes]:
    """An engine that cannot open the model of install_fake_model(), only the downloaded one."""
    check = f"""        if open(path + "/am/final.mdl", "rb").read() == b"x":
            {damage}
"""
    return {**WHEEL, "vosk/__init__.py": VOSK.replace(b"class KaldiRecognizer", check.encode() + b"class KaldiRecognizer")}


@pytest.mark.parametrize("damage", ["os.abort()", "raise Exception('Failed to create a model')"])
@pytest.mark.parametrize("engine_there", [True, False])
def test_a_damaged_model_is_replaced_and_the_engine_is_kept(no_vosk, worker, serve, damage, engine_there):
    wheel = picky_wheel(damage)
    design, server = serve(wheel=make_zip(wheel))
    s, done = WakeWordService(worker, lambda: None, design=design, source_desc=LIVE_SILENCE), []
    s.download(lambda f: None, done.append)
    assert wait_until(lambda: done) and done == [None]
    install_fake_model()  # overwrites the good files
    server.paths.clear()
    if not engine_there:
        shutil.rmtree(engine_path())
        assert s.enable() is S.NOT_DOWNLOADED and list(s.missing()) == ["speech engine"]
        s.download(lambda f: None, done.append)
        assert wait_until(lambda: len(done) == 2)
        assert done[1] is None and engine_installed()  # the engine works: it stays
        assert server.paths == ["/vosk.whl", "/ours.tar.gz"]
        server.paths.clear()
    assert s.enable() is S.LOADING
    assert wait_until(lambda: s.status is not S.LOADING)
    assert s.status is S.NOT_DOWNLOADED and list(s.missing()) == ["speech model"]
    assert s.enable() is S.NOT_DOWNLOADED  # the damage is remembered
    s.download(lambda f: None, done.append)
    assert wait_until(lambda: done[-1] is None and s.status is S.OFF)
    assert server.paths == ["/m.zip"] and s.missing() == {}
    s.enable()
    assert wait_until(lambda: s.status is S.LISTENING)
    s.disable()


def test_an_engine_that_fails_with_a_fresh_model_is_downloaded_again(no_vosk, worker, serve):
    """It can still be imported, so at first the model looks damaged."""
    install_fake_model()
    (engine_path() / "vosk").mkdir(parents=True)
    (engine_path() / "vosk" / "__init__.py").write_bytes(
        VOSK.replace(b"import only_ours, ", b"import ").replace(b"only_ours.__file__, ", b"")
        .replace(b"assert os", b"os.abort() or os"))
    design, server = serve()
    s, done = WakeWordService(worker, lambda: None, design=design, source_desc=LIVE_SILENCE), []
    s.enable()
    assert wait_until(lambda: s.status is S.NOT_DOWNLOADED)
    assert list(s.missing()) == ["speech model"]
    s.download(lambda f: None, done.append)
    assert wait_until(lambda: done)
    assert "speech engine is damaged" in done[0].message
    assert list(s.missing()) == ["speech engine"] and model_installed()  # not the model once more
    s.download(lambda f: None, done.append)
    assert wait_until(lambda: len(done) == 2) and done[1] is None
    s.enable()
    assert wait_until(lambda: s.status is S.LISTENING)
    s.disable()


# -- cancel at a bad moment ------------------------------------------------


def test_cancel_during_the_final_move_leaves_whole_parts(no_vosk, worker, serve, monkeypatch):
    s, done = WakeWordService(worker, lambda: None, design=serve()[0]), []
    moving, cancelled, real_rename = threading.Event(), threading.Event(), Path.rename

    def slow_rename(path, target):
        if target == engine_path():
            moving.set()
            cancelled.wait(0.5)  # time for a cancel that does not wait for the move
        return real_rename(path, target)

    monkeypatch.setattr(Path, "rename", slow_rename)
    s.download(lambda f: None, done.append)
    assert wait_until(moving.is_set)
    s.disable()
    cancelled.set()
    assert wait_until(nothing_left_behind)
    assert len(done) == 1 and "cancelled" in done[0].message
    assert model_installed() and engine_installed() and s.missing() == {}
    for name, content in MODEL.items():
        assert (config.models_dir() / name).read_bytes() == content


def test_cancelled_tries_on_a_hanging_network_do_not_block_the_next_one(no_vosk, worker, serve, monkeypatch):
    network_is_back, waiting, real_get = threading.Event(), [], requests.get

    def hang(*_args, **_kw):
        waiting.append(1)
        network_is_back.wait(20)
        raise requests.ConnectionError("timed out")

    s, done = WakeWordService(worker, lambda: None, design=serve()[0]), []
    monkeypatch.setattr(requests, "get", hang)
    for count in range(1, 6):
        s.download(lambda f: None, done.append)
        assert wait_until(lambda: len(waiting) == count, 3)
        s.disable()
    try:
        monkeypatch.setattr(requests, "get", real_get)
        s.download(lambda f: None, done.append)
        assert wait_until(lambda: len(done) == 6, 5) and done[-1] is None
        jobs = []
        worker.submit(lambda: None, jobs.append, jobs.append)  # the rest of the app goes on too
        assert wait_until(lambda: jobs, 3)
    finally:
        network_is_back.set()
    assert wait_until(nothing_left_behind)
    assert model_installed() and engine_installed()


# -- the real model --------------------------------------------------------


@pytest.fixture(scope="module")
def real_model():
    vosk = pytest.importorskip("vosk")
    from conftest import VOSK_MODEL

    vosk.SetLogLevel(-1)
    return vosk.Model(VOSK_MODEL)


def speak(tmp_path, text, voice="en-us", speed=160, repeat=1) -> tuple[Path, float]:
    """16 kHz WAV: 0.5 s silence, speech, 1.5 s silence (repeated). Also the end of the
    first phrase in seconds."""
    raw = tmp_path / "raw.wav"
    subprocess.run(["espeak-ng", "-v", voice, "-s", str(speed), "-w", str(raw), text], check=True)
    pipeline = Gst.parse_launch(
        f"filesrc location={raw} ! wavparse ! audioconvert ! audioresample ! "
        f"audio/x-raw,format=S16LE,rate={RATE},channels=1 ! filesink location={tmp_path / 'raw.pcm'}"
    )
    pipeline.set_state(Gst.State.PLAYING)
    pipeline.get_bus().timed_pop_filtered(10 * Gst.SECOND, Gst.MessageType.EOS | Gst.MessageType.ERROR)
    pipeline.set_state(Gst.State.NULL)
    pcm = array.array("h", (tmp_path / "raw.pcm").read_bytes())
    end = max(i for i, x in enumerate(pcm) if abs(x) > 160)
    out = tmp_path / "speech.wav"
    with wave.open(str(out), "wb") as w:
        w.setparams((1, 2, RATE, 0, "NONE", ""))
        w.writeframes((bytes(RATE) + pcm.tobytes() + bytes(3 * RATE)) * repeat)
    return out, 0.5 + end / RATE


def listen(model, wav, *, live=False) -> tuple[int, float | None]:
    """Run the real listener over a file: number of detections, and when the first one
    arrived on the main thread (seconds since the audio started; only with live)."""
    times, ended = [], []
    source = f"filesrc location={wav} ! wavparse" + (" ! identity sync=true" if live else "")
    listener = WakeWordListener(model, lambda: times.append(time.monotonic()), ended.append, source_desc=source)
    start = time.monotonic()
    listener.start()
    assert wait_until(lambda: ended, 30)
    assert ended[0].detail == "the microphone stream ended"
    assert not listener.running
    return len(times), times[0] - start if times else None


@pytest.mark.parametrize("voice", ["en-us", "en-gb", "en-us+m7", "en-gb-x-rp+f2"])
@pytest.mark.parametrize("text", ["hey nextcloud", "Hey Nextcloud, what is the weather tomorrow?"])
@pytest.mark.gst
@pytest.mark.vosk
@pytest.mark.espeak
def test_real_phrase_is_heard_once(real_model, tmp_path, text, voice):
    wav, _ = speak(tmp_path, text, voice)
    assert listen(real_model, wav)[0] == 1


@pytest.mark.gst
@pytest.mark.vosk
@pytest.mark.espeak
def test_real_phrase_three_times(real_model, tmp_path):
    wav, _ = speak(tmp_path, "hey nextcloud", repeat=3)
    assert listen(real_model, wav)[0] == 3


@pytest.mark.parametrize("voice", ["en-us", "en-gb"])
@pytest.mark.gst
@pytest.mark.vosk
@pytest.mark.espeak
def test_real_phrase_in_background_noise(real_model, tmp_path, voice):
    """White noise about 20 dB below the voice."""
    wav, _ = speak(tmp_path, "hey nextcloud", voice)
    with wave.open(str(wav)) as w:
        pcm = array.array("h", w.readframes(w.getnframes()))
    voiced = [x for x in pcm if abs(x) > 160]
    sigma = (sum(x * x for x in voiced) / len(voiced)) ** 0.5 / 10
    rnd = random.Random(5)
    noisy = array.array("h", (int(0.7 * max(-32768, min(32767, x + rnd.gauss(0, sigma)))) for x in pcm))
    with wave.open(str(wav), "wb") as w:
        w.setparams((1, 2, RATE, 0, "NONE", ""))
        w.writeframes(noisy.tobytes())
    assert listen(real_model, wav)[0] == 1


@pytest.mark.parametrize(
    "text",
    [
        "next cloud", "hey next", "hey", "hey next week", "nextcloud is great", "open nextcloud files please",
        "I moved it to nextcloud yesterday", "we use nextcloud at work", "hey next to the cloud",
        "hey max, how loud", "hey next door", "hey text loud", "hey Nick, loud music", "hey what's next",
        "hey, what about the cloud", "hey there, how are you", "play next loud song", "OK Google",
        "the next cloud is dark",
    ],
)
@pytest.mark.gst
@pytest.mark.vosk
@pytest.mark.espeak
def test_real_other_speech_is_ignored(real_model, tmp_path, text):
    for voice in ("en-us", "en-gb"):
        wav, _ = speak(tmp_path, text, voice)
        assert listen(real_model, wav)[0] == 0, voice


@pytest.mark.gst
@pytest.mark.vosk
@pytest.mark.espeak
@pytest.mark.parametrize("voice", ["en-us", "en-gb", "en-us+f4"])
def test_real_detection_feels_immediate(real_model, tmp_path, voice, record_property):
    """Audio in real time; from the end of the phrase to the callback on the main thread."""
    wav, phrase_end = speak(tmp_path, "hey nextcloud", voice)
    count, at = listen(real_model, wav, live=True)
    assert count == 1
    delay = at - phrase_end
    record_property("delay_ms", round(delay * 1000))
    print(f"{voice}: detected {delay * 1000:.0f} ms after the phrase")
    assert delay < 0.6


@pytest.mark.gst
@pytest.mark.vosk
@pytest.mark.espeak
def test_real_service_from_enable_to_pause(tmp_path, worker, vosk_paths):
    wav, _ = speak(tmp_path, "hey nextcloud")
    config.models_dir().mkdir(parents=True)
    model_path().symlink_to(vosk_paths[1])
    heard = []
    s = WakeWordService(worker, lambda: (heard.append(1), s.pause()),
                        source_desc=f"filesrc location={wav} ! wavparse ! identity sync=true")
    s.enable()
    assert wait_until(lambda: heard)
    assert s.status is S.PAUSED and mic(s) is None
    s.disable()
