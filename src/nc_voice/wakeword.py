# SPDX-License-Identifier: AGPL-3.0-or-later
"""Optional wake word "Hey Nextcloud", recognised on this device with Vosk.

The module works without Vosk installed: ``vosk`` is imported only when the
listener is really used. Audio stays in memory (the last three seconds) and
never leaves the device. The speech model is downloaded only when
``download_model`` is called, which the app does after the user agreed.

How the phrase is recognised:

1. A recogniser that only knows the phrase and "unknown" follows the audio. Its
   final results arrive most of a second after the phrase, too late to feel
   immediate, and it hears the phrase in many similar sentences.
2. So as soon as its *partial* result has shown the whole phrase for a moment, the
   last seconds are decoded once more by a second recogniser that also knows
   common neighbours ("week", "there", "crowd"...). Only when that one also hears
   exactly the phrase, without a hole between "next" and "cloud", it counts.
"""

from __future__ import annotations

import hashlib
import importlib
import importlib.util
import json
import logging
import shutil
import threading
import time
import uuid
import zipfile
from pathlib import Path, PurePosixPath
from typing import Any, Callable

import gi
import requests

gi.require_version("Gst", "1.0")
from gi.repository import GLib, Gst  # noqa: E402

from . import config  # noqa: E402
from .audio import mic_source_description  # noqa: E402
from .types import AppError, ErrorKind, Scheduler, TaskRunner, WakeWordDesign, WakeWordStatus  # noqa: E402
from .worker import GLibScheduler  # noqa: E402

Gst.init(None)

log = logging.getLogger(__name__)

_DOWNLOAD_BLOCK = 64 * 1024
_PROGRESS_INTERVAL_S = 0.1
_DOWNLOAD_NAME = ".download.zip"
_EXTRACT_PREFIX = ".extract-"
_TEXT_DOWNLOAD_FAILED = "Could not download the speech model."
_TEXT_DOWNLOAD_DAMAGED = "Download damaged"
_TEXT_DOWNLOAD_CANCELLED = "The download was cancelled."
_TEXT_NOT_SAVED = "Could not save the speech model."


def vosk_available() -> bool:
    """True if the Python module ``vosk`` is installed (it is not imported here)."""
    try:
        return importlib.util.find_spec("vosk") is not None
    except (ImportError, ValueError):
        return False


def model_path(design: WakeWordDesign = config.WAKE_WORD) -> Path:
    """Directory of the installed speech model."""
    return config.models_dir() / design.model_name


def _is_model(path: Path) -> bool:
    return (path / "am" / "final.mdl").is_file() and (path / "conf" / "model.conf").is_file()


def model_installed(design: WakeWordDesign = config.WAKE_WORD) -> bool:
    """True if the speech model is complete on disk."""
    return _is_model(model_path(design))


def phrase_detected(result_text: str, phrase: tuple[str, ...] = config.WAKE_WORD.phrase) -> bool:
    """True if ``result_text`` contains all words of ``phrase`` directly after each other."""
    words, n = result_text.split(), len(phrase)
    return n > 0 and any(tuple(words[i:i + n]) == phrase for i in range(len(words) - n + 1))


def _phrase_in_words(words: list[dict[str, Any]], phrase: tuple[str, ...],
                     max_gap_ms: int = config.WAKE_WORD.max_word_gap_ms) -> bool:
    """Like phrase_detected, for a result with word times: no hole before the last word."""
    n = len(phrase)
    for i in range(len(words) - n + 1):
        run = words[i:i + n]
        if tuple(w["word"] for w in run) == phrase:
            if n < 2 or run[-1]["start"] - run[-2]["end"] <= max_gap_ms / 1000:
                return True
    return False


# ---------------------------------------------------------------------------
# Model download
# ---------------------------------------------------------------------------


class _DownloadError(Exception):
    def __init__(self, kind: ErrorKind, message: str, detail: str = "") -> None:
        super().__init__(detail or message)
        self.error = AppError(kind, message, detail)


class ModelDownloader:
    """Downloads, checks and installs the speech model in a worker thread."""

    def __init__(self, runner: TaskRunner, design: WakeWordDesign = config.WAKE_WORD) -> None:
        self._runner = runner
        self._design = design
        self._cancel: threading.Event | None = None

    @property
    def running(self) -> bool:
        """True until ``on_done`` of the last ``start`` was called."""
        return self._cancel is not None

    def start(self, on_progress: Callable[[float], None], on_done: Callable[[AppError | None], None]) -> None:
        """Start the download. ``on_done(None)`` means that the model is installed."""
        if self._cancel is not None:
            raise RuntimeError("a download is already running")
        cancel = self._cancel = threading.Event()

        def report(fraction: float) -> None:
            def deliver() -> bool:
                if self._cancel is cancel and not cancel.is_set():
                    on_progress(fraction)
                return GLib.SOURCE_REMOVE

            GLib.idle_add(deliver)

        def finish(error: AppError | None) -> None:
            self._cancel = None
            on_done(error)

        def failed(exc: BaseException) -> None:
            if isinstance(exc, _DownloadError):
                error = exc.error
            elif isinstance(exc, OSError):
                error = AppError(ErrorKind.INTERNAL, _TEXT_NOT_SAVED, repr(exc))
            else:
                error = AppError(ErrorKind.INTERNAL, _TEXT_DOWNLOAD_FAILED, repr(exc))
            if not cancel.is_set():
                log.error("Speech model: %s", error.detail or error.message)
            finish(error)

        # The paths are fixed here: the worker must not depend on later changes.
        target = model_path(self._design)
        self._runner.submit(lambda: self._install(target, cancel, report), lambda _none: finish(None), failed)

    def cancel(self) -> None:
        """Stop the download; ``on_done`` still follows, with an error."""
        if self._cancel is not None:
            self._cancel.set()

    # -- worker thread ----------------------------------------------------

    def _install(self, target: Path, cancel: threading.Event, report: Callable[[float], None]) -> None:
        folder = target.parent
        folder.mkdir(parents=True, exist_ok=True)
        for leftover in folder.glob(f"{_EXTRACT_PREFIX}*"):  # from a crash
            shutil.rmtree(leftover, ignore_errors=True)
        archive = folder / _DOWNLOAD_NAME
        extract = folder / f"{_EXTRACT_PREFIX}{uuid.uuid4().hex}"
        try:
            self._download(archive, cancel, report)
            self._extract(archive, extract, cancel)
            model = extract / self._design.model_name
            if not _is_model(model):
                raise _DownloadError(ErrorKind.PROTOCOL, _TEXT_DOWNLOAD_DAMAGED, "the archive holds no model")
            self._check_cancel(cancel)
            if target.exists():  # an incomplete model
                target.rename(extract / "replaced")
            model.rename(target)
        finally:
            archive.unlink(missing_ok=True)
            shutil.rmtree(extract, ignore_errors=True)

    def _download(self, archive: Path, cancel: threading.Event, report: Callable[[float], None]) -> None:
        expected = self._design.model_size_mb * 1_000_000
        digest, received, last_report = hashlib.sha256(), 0, 0.0
        self._check_cancel(cancel)
        try:
            with requests.get(
                self._design.model_url,
                stream=True,
                verify=True,
                headers={"User-Agent": config.user_agent()},
                timeout=(config.NETWORK.connect_timeout_s, config.NETWORK.read_timeout_s),
            ) as response:
                response.raise_for_status()
                length = response.headers.get("Content-Length", "")
                total = int(length) if length.isdigit() and int(length) > 0 else expected
                with archive.open("wb") as f:
                    for block in response.iter_content(_DOWNLOAD_BLOCK):
                        self._check_cancel(cancel)
                        f.write(block)
                        digest.update(block)
                        received += len(block)
                        if received > 4 * max(expected, _DOWNLOAD_BLOCK):
                            raise _DownloadError(ErrorKind.PROTOCOL, _TEXT_DOWNLOAD_DAMAGED, "far too large")
                        now = time.monotonic()
                        if now - last_report >= _PROGRESS_INTERVAL_S:
                            last_report = now
                            report(min(1.0, received / total))
        except requests.RequestException as e:
            raise _DownloadError(ErrorKind.NETWORK, _TEXT_DOWNLOAD_FAILED, repr(e)) from e
        if digest.hexdigest() != self._design.model_sha256.lower():
            raise _DownloadError(ErrorKind.PROTOCOL, _TEXT_DOWNLOAD_DAMAGED, "sha256 does not match")
        report(1.0)

    def _extract(self, archive: Path, extract: Path, cancel: threading.Event) -> None:
        try:
            with zipfile.ZipFile(archive) as z:
                members = z.infolist()
                for member in members:
                    name = PurePosixPath(member.filename)
                    if name.is_absolute() or ".." in name.parts or "\\" in member.orig_filename:
                        raise _DownloadError(ErrorKind.PROTOCOL, _TEXT_DOWNLOAD_DAMAGED, "unsafe path in the archive")
                extract.mkdir(mode=0o700)
                for member in members:
                    self._check_cancel(cancel)
                    z.extract(member, extract)
        except (zipfile.BadZipFile, zipfile.LargeZipFile, EOFError, NotImplementedError) as e:
            raise _DownloadError(ErrorKind.PROTOCOL, _TEXT_DOWNLOAD_DAMAGED, repr(e)) from e

    @staticmethod
    def _check_cancel(cancel: threading.Event) -> None:
        if cancel.is_set():
            raise _DownloadError(ErrorKind.INTERNAL, _TEXT_DOWNLOAD_CANCELLED)


# ---------------------------------------------------------------------------
# Detection
# ---------------------------------------------------------------------------


class _PhraseSpotter:
    """Finds the phrase in a stream of PCM chunks (no GStreamer use, any one thread)."""

    def __init__(self, model: Any, design: WakeWordDesign) -> None:
        self._vosk = importlib.import_module("vosk")
        self._model = model
        self._design = design
        self._chunk_bytes = design.sample_rate * design.chunk_ms // 1000 * 2
        self._window_bytes = design.sample_rate * design.check_window_ms // 1000 * 2
        self._check_grammar = json.dumps([*design.phrase, *design.neighbour_words, "[unk]"])
        self._recognizer = self._vosk.KaldiRecognizer(model, design.sample_rate, json.dumps(list(design.grammar)))
        self._pending = bytearray()  # less than one chunk
        self._window = bytearray()
        self._chunks_seen = 0  # chunks in a row whose partial result had the phrase

    def feed(self, pcm: bytes) -> bool:
        """Take S16LE mono audio; True when the phrase was just spoken."""
        self._pending += pcm
        detected = False
        while len(self._pending) >= self._chunk_bytes:
            chunk = bytes(self._pending[:self._chunk_bytes])
            del self._pending[:self._chunk_bytes]
            detected = self._feed_chunk(chunk) or detected
        return detected

    def _feed_chunk(self, chunk: bytes) -> bool:
        self._window += chunk
        del self._window[:-self._window_bytes]
        if self._recognizer.AcceptWaveform(chunk):
            self._chunks_seen = 0
            candidate = phrase_detected(json.loads(self._recognizer.Result())["text"], self._design.phrase)
        else:
            partial = json.loads(self._recognizer.PartialResult())["partial"]
            self._chunks_seen = self._chunks_seen + 1 if phrase_detected(partial, self._design.phrase) else 0
            candidate = self._chunks_seen in self._design.check_after_chunks
        if not candidate or not self._confirm():
            return False
        # Start afresh, so that the same words cannot count twice.
        self._recognizer.Reset()
        self._window.clear()
        self._chunks_seen = 0
        return True

    def _confirm(self) -> bool:
        checker = self._vosk.KaldiRecognizer(self._model, self._design.sample_rate, self._check_grammar)
        checker.SetWords(True)
        checker.AcceptWaveform(bytes(self._window))
        words = json.loads(checker.FinalResult()).get("result", [])
        return _phrase_in_words(words, self._design.phrase, self._design.max_word_gap_ms)


class WakeWordListener:
    """Microphone to phrase detection. Methods and callbacks: MAIN THREAD.

    Only the ``new-sample`` handler runs on the GStreamer streaming thread; it
    feeds the recogniser and hands a detection to the main loop.
    """

    def __init__(
        self,
        model: object,
        on_detected: Callable[[], None],
        on_error: Callable[[AppError], None],
        *,
        design: WakeWordDesign = config.WAKE_WORD,
        source_desc: str | None = None,
    ) -> None:
        self._model = model
        self._on_detected = on_detected
        self._on_error = on_error
        self._design = design
        self._source_desc = source_desc
        self._pipeline: Gst.Element | None = None
        self._bus: Gst.Bus | None = None
        self._sample_handler = 0
        self.got_audio = False  # the microphone really worked

    @property
    def running(self) -> bool:
        """True while the microphone may be open."""
        return self._pipeline is not None

    def start(self) -> None:
        """Open the microphone. A failure is reported with ``on_error`` before this returns."""
        if self._pipeline is not None:
            return
        try:
            spotter = _PhraseSpotter(self._model, self._design)
            pipeline = Gst.parse_launch(
                f"{self._source_desc or mic_source_description()} ! queue ! audioconvert ! audioresample ! "
                f"audio/x-raw,format=S16LE,rate={self._design.sample_rate},channels=1 ! "
                "appsink name=ncv_sink emit-signals=true sync=false max-buffers=50 drop=true"
            )
        except Exception as e:  # GLib.Error, or whatever Vosk raises
            self._fail(ErrorKind.INTERNAL, repr(e))
            return
        self._pipeline = pipeline
        sink = pipeline.get_by_name("ncv_sink")
        self._sample_handler = sink.connect("new-sample", self._on_sample, pipeline, spotter)
        self._bus = pipeline.get_bus()
        self._bus.add_signal_watch()
        self._bus.connect("message", self._on_message)
        if pipeline.set_state(Gst.State.PLAYING) == Gst.StateChangeReturn.FAILURE:
            self._fail(ErrorKind.MIC_UNAVAILABLE, "cannot open the microphone")

    def stop(self) -> None:
        """Close the microphone; it is released when this returns. No-op when stopped."""
        if self._bus is not None:
            self._bus.remove_signal_watch()
            self._bus = None
        pipeline, self._pipeline = self._pipeline, None
        if pipeline is not None:
            pipeline.set_state(Gst.State.NULL)
            # The handler holds the pipeline and the recogniser: without this they leak.
            pipeline.get_by_name("ncv_sink").disconnect(self._sample_handler)

    # -- internals --------------------------------------------------------

    def _on_sample(self, sink: Gst.Element, pipeline: Gst.Element, spotter: _PhraseSpotter) -> Gst.FlowReturn:
        """STREAMING THREAD."""
        sample = sink.emit("pull-sample")
        if sample is None or self._pipeline is not pipeline:
            return Gst.FlowReturn.OK
        buffer = sample.get_buffer()
        self.got_audio = True
        try:
            if spotter.feed(buffer.extract_dup(0, buffer.get_size())):
                self._to_main(pipeline, self._on_detected)
        except Exception as e:
            detail = repr(e)
            self._to_main(pipeline, lambda: self._fail(ErrorKind.INTERNAL, detail))
            return Gst.FlowReturn.EOS
        return Gst.FlowReturn.OK

    def _to_main(self, pipeline: Gst.Element, fn: Callable[[], None]) -> None:
        def deliver() -> bool:
            if self._pipeline is pipeline:  # not stopped in the meantime
                fn()
            return GLib.SOURCE_REMOVE

        GLib.idle_add(deliver, priority=GLib.PRIORITY_DEFAULT)

    def _on_message(self, _bus: Gst.Bus, msg: Gst.Message) -> None:
        if msg.type == Gst.MessageType.ERROR:
            self._fail(ErrorKind.MIC_UNAVAILABLE, msg.parse_error()[0].message)
        elif msg.type == Gst.MessageType.EOS:
            self._fail(ErrorKind.MIC_UNAVAILABLE, "the microphone stream ended")

    def _fail(self, kind: ErrorKind, detail: str) -> None:
        self.stop()
        self._on_error(AppError(kind, config.ERROR_MESSAGES[kind], detail))


class WakeWordService:
    """The wake word as the app and the preferences see it. MAIN THREAD.

    ``status`` is LISTENING only while the microphone is open. While the model is
    loading the status is LOADING, or PAUSED if ``pause`` was called. After a microphone
    error the status is ERROR, and the microphone is tried again (``mic_retry_s``).
    """

    def __init__(
        self,
        runner: TaskRunner,
        on_detected: Callable[[], None],
        *,
        design: WakeWordDesign = config.WAKE_WORD,
        source_desc: str | None = None,
        clock: Callable[[], float] = time.monotonic,
        scheduler: Scheduler | None = None,
    ) -> None:
        self._runner = runner
        self._scheduler = scheduler or GLibScheduler()
        self._on_detected = on_detected
        self._design = design
        self._source_desc = source_desc
        self._clock = clock
        self._downloader = ModelDownloader(runner, design)
        self._status = WakeWordStatus.OFF
        self._status_callbacks: list[Callable[[WakeWordStatus], None]] = []
        self._enabled = False
        self._paused = False
        self._loading = False
        self._model: Any = None
        self._listener: WakeWordListener | None = None
        self._ignore_until = float("-inf")
        self._retry: int | None = None  # timer after a microphone error
        self._failures = 0  # microphone errors without any audio in between

    @property
    def status(self) -> WakeWordStatus:
        """What the wake word is doing now."""
        return self._status

    def connect_status(self, cb: Callable[[WakeWordStatus], None]) -> None:
        """Call ``cb`` with every new status."""
        self._status_callbacks.append(cb)

    def enable(self, *, paused: bool = False) -> WakeWordStatus:
        """Listen for the phrase. Returns NO_VOSK or NO_MODEL if something is missing.

        The first call loads the model in the background (LOADING); LISTENING follows
        later. With ``paused`` the microphone stays closed until ``resume``.
        Never downloads anything.
        """
        if self._status is WakeWordStatus.DOWNLOADING:
            return self._status
        self._paused = False
        self._failures = 0
        if self._model is None and not self._loading:
            missing = None
            if not vosk_available():
                missing = WakeWordStatus.NO_VOSK
            elif not model_installed(self._design):
                missing = WakeWordStatus.NO_MODEL
            if missing is not None:
                self._enabled = False
                self._set_status(missing)
                return self._status
        self._enabled = True
        if paused:
            self.pause()
            self._load()
        else:
            self._listen()
        return self._status

    def download_model(self, on_progress: Callable[[float], None], on_done: Callable[[AppError | None], None]) -> None:
        """Download the model. Call this only after the user agreed."""
        if self._downloader.running:  # also while a cancelled download is ending
            on_done(AppError(ErrorKind.INTERNAL, "Another download is still running."))
            return

        def done(error: AppError | None) -> None:
            if self._status is WakeWordStatus.DOWNLOADING:
                self._set_status(WakeWordStatus.OFF if error is None else WakeWordStatus.NO_MODEL)
            on_done(error)

        self._halt()
        self._enabled = False
        self._set_status(WakeWordStatus.DOWNLOADING)
        self._downloader.start(on_progress, done)

    def disable(self) -> None:
        """Close the microphone, stop a download and free the model."""
        self._enabled = False
        self._paused = False
        self._halt()
        self._model = None
        self._downloader.cancel()
        self._set_status(WakeWordStatus.OFF)

    def pause(self) -> None:
        """Close the microphone before this returns. Valid at any time, also while loading."""
        if not self._enabled:
            return
        self._paused = True
        self._halt()
        self._set_status(WakeWordStatus.PAUSED)

    def resume(self) -> None:
        """Listen again after ``pause``; ignore the phrase for ``cooldown_ms``.
        No-op unless enabled and paused."""
        if not self._enabled or not self._paused:
            return
        self._paused = False
        self._ignore_until = self._clock() + self._design.cooldown_ms / 1000
        self._listen()

    # -- internals --------------------------------------------------------

    def _listen(self) -> None:
        self._cancel_retry()
        if self._listener is not None:
            return
        if self._model is None:
            self._set_status(WakeWordStatus.LOADING)
            self._load()
            return
        listener = WakeWordListener(
            self._model, self._heard, self._listener_failed, design=self._design, source_desc=self._source_desc
        )
        self._listener = listener
        listener.start()
        if listener.running:
            self._set_status(WakeWordStatus.LISTENING)

    def _halt(self) -> None:
        self._cancel_retry()
        listener, self._listener = self._listener, None
        if listener is not None:
            listener.stop()

    def _cancel_retry(self) -> None:
        if self._retry is not None:
            self._scheduler.cancel(self._retry)
            self._retry = None

    def _load(self) -> None:
        if self._loading or self._model is not None:
            return
        self._loading = True
        path = str(model_path(self._design))

        def load() -> Any:
            vosk = importlib.import_module("vosk")
            vosk.SetLogLevel(-1)
            return vosk.Model(path)

        self._runner.submit(load, self._loaded, self._load_failed)

    def _loaded(self, model: Any) -> None:
        self._loading = False
        if not self._enabled:
            return
        self._model = model
        if not self._paused:
            self._listen()

    def _load_failed(self, exc: BaseException) -> None:
        self._loading = False
        log.error("Cannot load the speech model: %r", exc)
        if self._enabled:
            self._enabled = False
            self._set_status(WakeWordStatus.ERROR)

    def _heard(self) -> None:
        if self._clock() < self._ignore_until:
            return
        log.info("Wake word heard")
        self._on_detected()

    def _listener_failed(self, error: AppError) -> None:
        listener, self._listener = self._listener, None
        if listener is not None and listener.got_audio:
            self._failures = 0
        log.log(logging.DEBUG if self._failures else logging.ERROR, "Wake word stopped: %s", error.detail)
        if error.kind is ErrorKind.MIC_UNAVAILABLE:
            # Often short: a microphone was unplugged, or the sound server restarts.
            waits = self._design.mic_retry_s
            wait_s = waits[min(self._failures, len(waits) - 1)]
            self._failures += 1
            self._retry = self._scheduler.call_later(wait_s * 1000, self._listen)
        self._set_status(WakeWordStatus.ERROR)

    def _set_status(self, status: WakeWordStatus) -> None:
        if status is self._status:
            return
        self._status = status
        for cb in list(self._status_callbacks):
            cb(status)
