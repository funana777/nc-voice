# SPDX-License-Identifier: AGPL-3.0-or-later
"""Recording with voice activity detection, playback and earcons (GStreamer).

Everything here belongs to the MAIN THREAD. Bus messages arrive through
``bus.add_signal_watch()``, so every callback runs on the main thread too. The
microphone is open only while a :class:`Recorder` pipeline exists; each
utterance has its own pipeline, which is set to NULL and dropped before
``on_done`` is called.
"""

from __future__ import annotations

import array
import logging
import math
import struct
import sys
import time
from collections import deque
from pathlib import Path
from typing import Callable

import gi

gi.require_version("Gst", "1.0")
from gi.repository import GLib, Gst  # noqa: E402

from . import config  # noqa: E402
from .types import (  # noqa: E402
    AudioFormat, Earcon, EarconDesign, EarconSpec, PlaybackResult, RecordResult, VadEvent, VoiceDesign,
)

Gst.init(None)

log = logging.getLogger(__name__)

# Technical safety limits (not behaviour: they only matter when a device or
# a plugin misbehaves).
EOS_TIMEOUT_MS = 2_000  # finalising a file must not take longer
STALL_TIMEOUT_MS = 5_000  # a microphone that delivers no audio at all is broken
MIN_SOUND_MS = 50  # a file with less than this has no sound in it, for example only a header
EARCON_GRACE_MS = 2_000  # extra time an earcon gets before it is closed by force

# Voice activity detection: how the level frames are read. Every threshold and time is in
# config.VOICE. Speech rises and falls by 15 dB or more within a second, a fan does not.
SILENCE_DB = -120.0  # stands for digital silence (-inf)
STEADY_OUTLIERS = 2  # loudest and quietest frames ignored in a window (clicks)
ONSET_WINDOW = 5  # speech must fill min_speech_ms within this many times min_speech_ms
CALIBRATION_RANGE_DB = 9.0  # rooms vary less than this while they are measured, speech more
CLICK_FRAMES = 2  # a click during the measurement touches at most this many frames
GAP_FRAMES = 3  # frames in a row that show the room between two words


class LevelVad:
    """Pure voice activity detection on level messages (no GStreamer use).

    * The first ``calibration_ms`` only measure the room (median level).
    * Speech starts when the level was above ``max(start_db, floor + margin)`` for
      ``min_speech_ms``, with short dips between syllables allowed. It goes on
      while the level is above ``max(keep_db, floor + margin / 2)`` and ends after
      ``end_silence_ms`` below. A single loud frame is a click and never counts.
    * Somebody was already talking while the room was measured: as soon as the real,
      much quieter room shows, what was heard since the start counts as speech.
    * Noisy rooms: the floor follows the room down. Steady background noise after speech counts as
      silence even above the keep threshold. A loud steady sound that lasts
      ``steady_noise_ms`` is noise, not speech, and becomes the new floor.
    """

    def __init__(self, design: VoiceDesign = config.VOICE) -> None:
        self._design = design
        self.noise_floor: float | None = None
        self._calibration: list[tuple[float, float]] = []  # time, level
        self._recent: deque[float] = deque(maxlen=GAP_FRAMES)
        interval = max(1, design.level_interval_ms)
        self._quiet_frames = max(1, math.ceil(design.end_silence_ms / interval)) + STEADY_OUTLIERS
        self._noise_frames = max(self._quiet_frames + 1, math.ceil(design.steady_noise_ms / interval))
        self._levels: deque[float] = deque(maxlen=self._noise_frames)  # since the onset
        self._onset_frames = design.min_speech_ms // interval + 1
        self._waiting: deque[tuple[float, float, bool]] = deque(maxlen=self._onset_frames * ONSET_WINDOW)
        self._speech_start_ms: float | None = None
        self._last_loud_ms = 0.0
        self._previous_loud = False
        self._speech_level = SILENCE_DB
        self._varied = False  # the sound since the onset was not steady: real speech
        self._done = False
        self._measured = SILENCE_DB  # the median of the calibration
        self._unjudged: list[tuple[float, float]] = []  # time, level: perhaps speech taken for the room
        self._quiet_since = 0.0  # when the last sound as loud as the calibration ended
        self.first_threshold: float | None = None  # onset_threshold() right after the calibration
        self.loudest = SILENCE_DB  # of all levels, also while the room was measured

    @property
    def speech_seen(self) -> bool:
        """True while an utterance is running or has ended."""
        return self._speech_start_ms is not None

    def onset_threshold(self) -> float:
        """Level that counts as the start of speech (dBFS)."""
        if self.noise_floor is None:
            return self._design.speech_start_db
        return max(self._design.speech_start_db, self.noise_floor + self._design.noise_margin_db)

    def keep_threshold(self) -> float:
        """Level that counts as continued speech (dBFS)."""
        if self.noise_floor is None:
            return self._design.speech_keep_db
        return max(self._design.speech_keep_db, self.noise_floor + self._design.noise_margin_db / 2)

    def feed(self, t_ms: float, rms_db: float) -> VadEvent | None:
        """Take the level of the frame that ended at ``t_ms``; return an event or None.

        After SPEECH_ENDED, MAX_LENGTH or NO_SPEECH every further call returns None.
        """
        if self._done:
            return None
        level = max(rms_db, SILENCE_DB) if math.isfinite(rms_db) else SILENCE_DB
        self._recent.append(level)
        self.loudest = max(self.loudest, level)
        if t_ms <= self._design.calibration_ms:
            self._calibration.append((t_ms, level))
            self._unjudged.append((t_ms, level))
            return None
        if self.noise_floor is None:
            event = self._end_calibration()
            if event is not None:
                self._feed_speech(t_ms, level)  # too early to end anything
                return event
        elif len(self._recent) == GAP_FRAMES:
            self.noise_floor = min(self.noise_floor, max(self._recent))
        if self._unjudged:
            self._unjudged.append((t_ms, level))
            if self._was_speech(t_ms):
                return VadEvent.SPEECH_STARTED
        if self._speech_start_ms is None:
            return self._feed_waiting(t_ms, level)
        return self._feed_speech(t_ms, level)

    def _was_speech(self, t_ms: float) -> bool:
        """Was the calibration a voice and not the room? Then speech has started.

        The question comes up when the room is suddenly much quieter than it was measured. A steady
        noise that stops is no voice, and neither is a sound that ends with the calibration (a door,
        the end of the wake word). After ``end_silence_ms`` of the quiet room it is too late to ask."""
        quiet = self._measured - CALIBRATION_RANGE_DB
        if self._unjudged[-1][1] > quiet:
            self._quiet_since = t_ms
        elif t_ms - self._quiet_since >= self._design.end_silence_ms:
            self._unjudged.clear()
            return False
        if max(self._recent) > quiet:
            return False
        threshold = self.onset_threshold()
        loud = [level >= threshold for _, level in self._unjudged]
        voice = [i for i, is_loud in enumerate(loud)  # without clicks: single loud frames
                 if is_loud and any(loud[max(0, i - 1):i] + loud[i + 1:i + 2])]
        if sum(self._unjudged[i][0] > self._design.calibration_ms for i in voice) < self._onset_frames:
            return False
        if self._is_steady([self._unjudged[i][1] for i in voice]):
            return False
        self._speech_start_ms = self._unjudged[voice[0]][0]
        self._last_loud_ms = self._unjudged[voice[-1]][0]
        self._previous_loud = False
        self._varied = True
        levels = [level for _, level in self._unjudged[voice[0]:]]
        self._speech_level = max(min(levels[i:i + GAP_FRAMES]) for i in range(len(levels)))
        self._levels.clear()
        self._levels.extend(levels)
        self._waiting.clear()
        self._unjudged.clear()
        return True

    def _end_calibration(self) -> VadEvent | None:
        """Set the noise floor; SPEECH_STARTED if the user was talking from the first moment."""
        levels = sorted(level for _, level in self._calibration) or [SILENCE_DB]
        self._measured = levels[len(levels) // 2]
        without_click = levels[:-CLICK_FRAMES] or levels  # for example the key of the shortcut
        if without_click[-1] - levels[0] <= CALIBRATION_RANGE_DB:
            self.noise_floor = min(self._measured, self._design.noise_floor_max_db)
            self.first_threshold = self.onset_threshold()
            return None
        # Not the room, but somebody who talks at once. Taken as noise, those levels would hide
        # the rest of the words. So count them as speech, with the lowest normal thresholds.
        self.noise_floor = min(levels[0], self._design.speech_start_db - self._design.noise_margin_db)
        self.first_threshold = self.onset_threshold()
        self._unjudged.clear()
        for t_ms, level in self._calibration:
            if self._feed_waiting(t_ms, level) is not None:
                return VadEvent.SPEECH_STARTED
        return None

    def _feed_waiting(self, t_ms: float, level: float) -> VadEvent | None:
        loud = level >= self.onset_threshold()
        counts = loud and self._previous_loud
        if counts and not self._waiting[-1][2]:  # second frame of a run: the first counts too
            self._waiting[-1] = (*self._waiting[-1][:2], True)
        self._waiting.append((t_ms, level, counts))
        self._previous_loud = loud
        loud_times = [t for t, _, counted in self._waiting if counted]
        if len(loud_times) >= self._onset_frames:
            self._speech_start_ms = loud_times[0]
            self._last_loud_ms = t_ms
            self._speech_level = min(self._recent)
            self._varied = False
            self._levels.clear()
            self._levels.extend(x for t, x, _ in self._waiting if t >= loud_times[0])
            self._waiting.clear()
            self._unjudged.clear()
            return VadEvent.SPEECH_STARTED
        if t_ms >= self._design.no_speech_timeout_ms:
            self._done = True
            return VadEvent.NO_SPEECH
        return None

    def _feed_speech(self, t_ms: float, level: float) -> VadEvent | None:
        assert self._speech_start_ms is not None
        self._levels.append(level)
        self._speech_level = max(self._speech_level, min(self._recent))
        loud = level >= self.keep_threshold()
        if loud and self._previous_loud:  # one single loud frame is a click
            self._last_loud_ms = t_ms
        self._previous_loud = loud

        if t_ms - self._speech_start_ms >= self._design.max_utterance_ms:
            return self._end(VadEvent.MAX_LENGTH)
        if t_ms - self._last_loud_ms >= self._design.end_silence_ms:
            return self._end(VadEvent.SPEECH_ENDED)

        background = self._steady_level(self._quiet_frames)
        if background is not None and background <= self._speech_level - self._design.speech_above_noise_db:
            return self._end(VadEvent.SPEECH_ENDED)
        if background is None and len(self._levels) >= self._quiet_frames:
            self._varied = True

        noise = self._steady_level(self._noise_frames)
        if noise is None:
            return None
        if self._varied:  # speech, then a noise as loud as the speech
            return self._end(VadEvent.SPEECH_ENDED)
        # Never was speech: learn the noise and wait for the user again.
        self.noise_floor = noise
        self._speech_start_ms = None
        self._previous_loud = False
        self._speech_level = SILENCE_DB
        if t_ms >= self._design.no_speech_timeout_ms:
            return self._end(VadEvent.NO_SPEECH)
        return None

    def _steady_level(self, frames: int) -> float | None:
        """Median of the last ``frames`` levels if they are steady, else None."""
        if len(self._levels) < frames:
            return None
        window = list(self._levels)[-frames:]
        return sorted(window)[len(window) // 2] if self._is_steady(window) else None

    def _is_steady(self, levels: list[float]) -> bool:
        levels = sorted(levels)
        skip = STEADY_OUTLIERS if len(levels) > 4 * STEADY_OUTLIERS else 0
        return levels[-1 - skip] - levels[skip] <= self._design.steady_range_db

    def _end(self, event: VadEvent) -> VadEvent:
        self._done = True
        return event


def mic_source_description() -> str:
    """GStreamer description of the microphone source (PipeWire/PulseAudio first)."""
    if Gst.ElementFactory.find("pulsesrc"):
        return (
            'pulsesrc client-name="NC Voice" '
            'stream-properties="props,media.role=(string)phone,application.name=(string)\\"NC Voice\\""'
        )
    return "autoaudiosrc"


ENCODER_FRAGMENTS: dict[AudioFormat, str] = {
    AudioFormat.WAV: "wavenc",
    AudioFormat.OGG_OPUS: "opusenc bitrate={br} audio-type=voice ! oggmux",
    AudioFormat.WEBM_OPUS: "opusenc bitrate={br} audio-type=voice ! webmmux",
}

_VAD_RESULTS = {
    VadEvent.SPEECH_ENDED: RecordResult.SPEECH_ENDED,
    VadEvent.MAX_LENGTH: RecordResult.MAX_LENGTH,
    VadEvent.NO_SPEECH: RecordResult.NO_SPEECH,
}
_KEEP_FILE = (RecordResult.SPEECH_ENDED, RecordResult.MAX_LENGTH)


def _call_soon(fn: Callable[[], None]) -> None:
    """Run ``fn`` once from the main loop, before ordinary idle work."""

    def run() -> bool:
        fn()
        return GLib.SOURCE_REMOVE

    GLib.idle_add(run, priority=GLib.PRIORITY_DEFAULT)


def _repair_wav(path: Path) -> bool:
    """Write the sizes into a WAV header that was never finalised."""
    try:
        size = path.stat().st_size
        if size <= 44:
            return False
        with path.open("r+b") as f:
            head = f.read(44)
            if head[:4] != b"RIFF" or head[8:16] != b"WAVEfmt " or head[36:40] != b"data":
                return False
            f.seek(4)
            f.write(struct.pack("<I", size - 8))
            f.seek(40)
            f.write(struct.pack("<I", size - 44))
        return True
    except OSError:
        return False


class Recorder:
    """Records one utterance into a file. One recorder = one pipeline = one use.

    ``on_done`` is called exactly once, always after the pipeline reached NULL,
    which closes the microphone.
    """

    def __init__(
        self,
        path: Path,
        *,
        fmt: AudioFormat = config.RECORDING_FORMAT,
        design: VoiceDesign = config.VOICE,
        source_desc: str | None = None,
        on_speech_started: Callable[[], None] | None = None,
        on_done: Callable[[RecordResult, Path | None], None] | None = None,
    ) -> None:
        self._path = Path(path)
        self._fmt = fmt
        self._design = design
        self._source_desc = source_desc
        self._on_speech_started = on_speech_started
        self._on_done = on_done
        self._vad = LevelVad(design)
        self._pipeline: Gst.Element | None = None
        self._bus: Gst.Bus | None = None
        self._result: RecordResult | None = None  # set once the outcome is known
        self._used = False
        self._announced = False
        self._levels_seen = 0
        self._started = 0.0  # time.monotonic() of start()
        self._opened_ms: float | None = None  # from start() to the first sound data
        self._levels_checked = 0
        self._stall_timer = 0
        self._eos_timer = 0

    @property
    def active(self) -> bool:
        """True while the microphone may be open."""
        return self._pipeline is not None

    def start(self) -> None:
        """Open the microphone. If that fails, ``on_done(ERROR, None)`` runs at once."""
        if self._used:
            raise RuntimeError("a Recorder can be started only once")
        self._used = True
        self._started = time.monotonic()
        d = self._design
        encoder = ENCODER_FRAGMENTS[self._fmt].format(br=d.opus_bitrate)
        description = (
            f"{self._source_desc or mic_source_description()} ! queue ! audioconvert ! audioresample ! "
            f"audio/x-raw,format=S16LE,rate={d.sample_rate},channels=1 ! "
            f"level interval={d.level_interval_ms * Gst.MSECOND} post-messages=true ! "
            f"{encoder} ! filesink name=ncv_file"
        )
        try:
            self._pipeline = Gst.parse_launch(description)
        except GLib.Error as e:
            log.error("Cannot build the recording pipeline: %s", e.message)
            self._close(RecordResult.ERROR)
            return
        self._pipeline.get_by_name("ncv_file").set_property("location", str(self._path))
        self._bus = self._pipeline.get_bus()
        self._bus.add_signal_watch()
        self._bus.connect("message", self._on_message)
        if self._pipeline.set_state(Gst.State.PLAYING) == Gst.StateChangeReturn.FAILURE:
            log.error("Cannot open the microphone")
            self._close(RecordResult.ERROR)
            return
        self._stall_timer = GLib.timeout_add(STALL_TIMEOUT_MS, self._check_stall)

    def stop(self) -> None:
        """Close the microphone now and delete the file; ``on_done(CANCELLED, None)``
        follows from the main loop. No-op when the recorder is not active."""
        if self._pipeline is not None:
            self._close(RecordResult.CANCELLED, later=True)

    # -- internals --------------------------------------------------------

    def _on_message(self, _bus: Gst.Bus, msg: Gst.Message) -> None:
        if self._pipeline is None:
            return
        if msg.type == Gst.MessageType.ELEMENT:
            s = msg.get_structure()
            if s is not None and s.get_name() == "level":
                self._on_level(s)
        elif msg.type == Gst.MessageType.EOS:
            if self._result is None:
                # The source ended by itself (only possible when it went away).
                self._result = RecordResult.SPEECH_ENDED if self._vad.speech_seen else RecordResult.ERROR
            self._close(self._result)
        elif msg.type == Gst.MessageType.ERROR:
            err, _debug = msg.parse_error()
            log.error("Recording failed: %s", err.message)
            self._close(RecordResult.ERROR)

    def _on_level(self, s: Gst.Structure) -> None:
        if self._opened_ms is None:
            self._opened_ms = max(0.0, self._elapsed_ms() - self._design.level_interval_ms)
        self._levels_seen += 1
        if self._result is not None:
            return
        _, running = s.get_uint64("running-time")
        _, duration = s.get_uint64("duration")
        event = self._vad.feed((running + duration) / Gst.MSECOND, s.get_value("rms")[0])
        if event is None:
            return
        if event is VadEvent.SPEECH_STARTED:
            if not self._announced:
                self._announced = True
                if self._on_speech_started is not None:
                    self._on_speech_started()
            return
        self._result = _VAD_RESULTS[event]
        if self._result not in _KEEP_FILE:
            self._close(self._result)  # nothing to finalise
            return
        # EOS lets the encoder finish the file; it normally arrives within milliseconds.
        self._eos_timer = GLib.timeout_add(EOS_TIMEOUT_MS, self._on_eos_timeout)
        self._pipeline.send_event(Gst.Event.new_eos())

    def _check_stall(self) -> bool:
        if self._result is None and self._levels_seen == self._levels_checked:
            log.error("The microphone delivers no audio")
            self._stall_timer = 0
            self._close(RecordResult.ERROR)
            return GLib.SOURCE_REMOVE
        self._levels_checked = self._levels_seen
        return GLib.SOURCE_CONTINUE

    def _on_eos_timeout(self) -> bool:
        self._eos_timer = 0
        log.warning("The recording was not finalised in time, closing the microphone")
        self._close(self._result or RecordResult.ERROR, finalised=False)
        return GLib.SOURCE_REMOVE

    def _elapsed_ms(self) -> float:
        return (time.monotonic() - self._started) * 1000

    def _log_summary(self, result: RecordResult) -> None:
        """Why the app heard something or not. Only times and levels, never what was said."""
        opened = "never" if self._opened_ms is None else f"after {self._opened_ms:.0f} ms"
        last = self._vad.onset_threshold()
        first = last if self._vad.first_threshold is None else self._vad.first_threshold
        log.info("Recording: %s after %.1f s; first sound data %s; loudest %.0f dB, "
                 "speech started at %.0f dB at first and %.0f dB at the end",
                 result.value, self._elapsed_ms() / 1000, opened, self._vad.loudest, first, last)

    def _close(self, result: RecordResult, *, finalised: bool = True, later: bool = False) -> None:
        """Release the microphone, settle the file, then report."""
        for timer in (self._stall_timer, self._eos_timer):
            if timer:
                GLib.source_remove(timer)
        self._stall_timer = self._eos_timer = 0
        if self._bus is not None:
            self._bus.remove_signal_watch()
            self._bus = None
        if self._pipeline is not None:
            self._pipeline.set_state(Gst.State.NULL)
            self._pipeline = None
        self._result = result
        if result in _KEEP_FILE and not finalised:
            if self._fmt is not AudioFormat.WAV or not _repair_wav(self._path):
                result = RecordResult.ERROR
        self._log_summary(result)
        path: Path | None = self._path
        if result not in _KEEP_FILE:
            self._path.unlink(missing_ok=True)
            path = None
        callback, self._on_done = self._on_done, None
        self._on_speech_started = None
        if callback is None:
            return
        if later:
            _call_soon(lambda: callback(result, path))
        else:
            callback(result, path)


class Player:
    """Plays one audio file. ``on_done`` is called exactly once."""

    def __init__(
        self,
        path: Path,
        on_done: Callable[[PlaybackResult], None],
        audio_sink: "Gst.Element | None" = None,
    ) -> None:
        self._on_done: Callable[[PlaybackResult], None] | None = on_done
        self._bus: Gst.Bus | None = None
        self._playbin = Gst.ElementFactory.make("playbin", None)
        if self._playbin is None:
            log.error("GStreamer element playbin is missing")
            return
        self._playbin.set_property("uri", Gst.filename_to_uri(str(Path(path).absolute())))
        self._playbin.set_property("flags", 0x2)  # GST_PLAY_FLAG_AUDIO
        self._sink = audio_sink or Gst.ElementFactory.make("autoaudiosink", None)
        if self._sink is not None:
            self._playbin.set_property("audio-sink", self._sink)
        self._bus = self._playbin.get_bus()

    def play(self) -> None:
        """Start. Every result, also a failure to start, comes from the main loop."""
        if self._playbin is None:
            _call_soon(lambda: self._finish(PlaybackResult.OUTPUT_ERROR))
            return
        self._bus.add_signal_watch()
        self._bus.connect("message", self._on_message)
        if self._playbin.set_state(Gst.State.PLAYING) == Gst.StateChangeReturn.FAILURE:
            msg = self._bus.pop_filtered(Gst.MessageType.ERROR)  # says whether the file is the reason
            if msg is None:
                log.error("Cannot play the file")
                _call_soon(lambda: self._finish(PlaybackResult.OUTPUT_ERROR))
            else:
                _call_soon(lambda: self._on_message(self._bus, msg))

    def stop(self) -> None:
        """Stop now; ``on_done(STOPPED)`` runs before this returns. No-op when finished."""
        self._finish(PlaybackResult.STOPPED)

    def _on_message(self, _bus: Gst.Bus | None, msg: Gst.Message) -> None:
        if self._playbin is None:
            return  # already finished
        if msg.type == Gst.MessageType.EOS:
            if self._had_no_sound():
                log.error("Playback failed: no sound in the file")
                self._finish(PlaybackResult.ERROR)
            else:
                self._finish(PlaybackResult.EOS)
        elif msg.type == Gst.MessageType.ERROR:
            err, _debug = msg.parse_error()
            log.error("Playback failed: %s", err.message)
            self._finish(PlaybackResult.OUTPUT_ERROR if self._is_output_error(msg) else PlaybackResult.ERROR)

    def _had_no_sound(self) -> bool:
        """At the end of the file. If GStreamer does not know the times, there was sound."""
        times = (self._playbin.query_position(Gst.Format.TIME), self._playbin.query_duration(Gst.Format.TIME))
        return all(known and 0 <= time < MIN_SOUND_MS * Gst.MSECOND for known, time in times)

    def _is_output_error(self, msg: Gst.Message) -> bool:
        """An element that cannot read the file says so itself. An error with a flow-return
        only passes on that a later element refused the sound, so the file may be good."""
        details = msg.parse_error_details()
        return self._is_output(msg.src) or (details is not None and details.has_field("flow-return"))

    def _is_output(self, element: "Gst.Object | None") -> bool:
        """Does this belong to the sound output, and not to the reading and decoding of the file?"""
        while element is not None:
            if element == self._sink or element.get_name() == "playsink":  # playbin's output part
                return True
            element = element.get_parent()
        return False

    def _finish(self, result: PlaybackResult) -> None:
        callback, self._on_done = self._on_done, None
        if self._bus is not None:
            self._bus.remove_signal_watch()
            self._bus = None
        if self._playbin is not None:
            self._playbin.set_state(Gst.State.NULL)
            self._playbin = None
        if callback is not None:
            callback(result)


def synth_earcon(spec: EarconSpec, design: EarconDesign = config.EARCONS) -> bytes:
    """Return the sound as S16LE mono PCM at ``design.sample_rate``.

    Every note is a sine with a soft second harmonic, a short attack and an
    exponential decay. Its pitch glides evenly to ``spec.glide`` times its start.
    The loudest sample is at ``design.volume_dbfs``.
    """
    rate = design.sample_rate
    attack = max(1, rate * design.attack_ms // 1000)
    wave: list[float] = []
    for frequency, ms in spec.notes:
        n = rate * ms // 1000
        if frequency <= 0:
            wave.extend([0.0] * n)
            continue
        step = 2 * math.pi * frequency / rate
        bend = math.log(spec.glide) / n
        for i in range(n):
            angle = step * (math.expm1(bend * i) / bend if bend else i)
            envelope = min(1.0, i / attack) * math.exp(-4.0 * i / n)
            wave.append(envelope * (math.sin(angle) + design.second_harmonic * math.sin(2 * angle)))
    wave.extend([0.0] * (rate * design.tail_ms // 1000))
    peak = max((abs(x) for x in wave), default=0.0)
    gain = 32767 * 10 ** (design.volume_dbfs / 20) / peak if peak else 0.0
    pcm = array.array("h", (round(gain * x) for x in wave))
    if sys.byteorder == "big":
        pcm.byteswap()
    return pcm.tobytes()


class _EarconPlayback:
    """One running earcon pipeline."""

    def __init__(self, pcm: bytes, rate: int, sink_desc: str, on_end: Callable[["_EarconPlayback"], None]) -> None:
        self._on_end: Callable[[_EarconPlayback], None] | None = on_end
        self._timer = 0
        length_ms = len(pcm) // 2 * 1000 // rate
        self._pipeline = Gst.parse_launch(
            f"appsrc name=ncv_src format=time caps=audio/x-raw,format=S16LE,rate={rate},"
            f"channels=1,layout=interleaved ! audioconvert ! audioresample ! {sink_desc}"
        )
        self._bus = self._pipeline.get_bus()
        self._bus.add_signal_watch()
        self._bus.connect("message", self._on_message)
        buffer = Gst.Buffer.new_wrapped(pcm)
        buffer.pts = 0
        buffer.duration = Gst.util_uint64_scale(len(pcm) // 2, Gst.SECOND, rate)
        if self._pipeline.set_state(Gst.State.PLAYING) == Gst.StateChangeReturn.FAILURE:
            log.warning("Cannot play a sound")
            _call_soon(self.close)
            return
        source = self._pipeline.get_by_name("ncv_src")
        source.emit("push-buffer", buffer)
        source.emit("end-of-stream")
        self._timer = GLib.timeout_add(length_ms + EARCON_GRACE_MS, self._on_timeout)

    def _on_message(self, _bus: Gst.Bus, msg: Gst.Message) -> None:
        if msg.type == Gst.MessageType.ERROR:
            log.warning("Cannot play a sound: %s", msg.parse_error()[0].message)
        if msg.type in (Gst.MessageType.EOS, Gst.MessageType.ERROR):
            self.close()

    def _on_timeout(self) -> bool:
        self._timer = 0
        self.close()
        return GLib.SOURCE_REMOVE

    def close(self) -> None:
        """Release the output; safe to call twice."""
        callback, self._on_end = self._on_end, None
        if callback is None:
            return
        if self._timer:
            GLib.source_remove(self._timer)
            self._timer = 0
        self._bus.remove_signal_watch()
        self._pipeline.set_state(Gst.State.NULL)
        callback(self)


class GstAudioBackend:
    """Implements ``types.AudioBackend``.

    The microphone never opens while an earcon is still playing: a recording
    requested during an earcon starts as soon as that sound has finished.
    """

    def __init__(
        self,
        *,
        voice: VoiceDesign = config.VOICE,
        fmt: AudioFormat = config.RECORDING_FORMAT,
        earcons: EarconDesign = config.EARCONS,
        mic_source_desc: str | None = None,
        audio_sink_factory: Callable[[], "Gst.Element"] | None = None,
        earcon_sink_desc: str = "autoaudiosink",
    ) -> None:
        self._voice = voice
        self._fmt = fmt
        self._earcons = earcons
        self._mic_source_desc = mic_source_desc
        self._audio_sink_factory = audio_sink_factory
        self._earcon_sink_desc = earcon_sink_desc
        self._recorder: Recorder | None = None
        self._recorder_waiting = False  # until the running earcons have finished
        self._cancel_waiting: Callable[[], None] | None = None
        self._player: Player | None = None
        self._playing_earcons: set[_EarconPlayback] = set()
        self._earcon_pcm: dict[Earcon, bytes] = {}
        self._closed = False

    @property
    def mic_open(self) -> bool:
        """True while a recording pipeline exists."""
        return self._recorder is not None and self._recorder.active

    def start_recording(
        self,
        path: Path,
        on_speech_started: Callable[[], None],
        on_done: Callable[[RecordResult, Path | None], None],
    ) -> None:
        """Record one utterance into ``path`` (see ``types.AudioBackend``)."""
        self._check_free()

        def done(result: RecordResult, file: Path | None) -> None:
            if self._recorder is recorder:
                self._recorder = None
            on_done(result, file)

        recorder = Recorder(
            path, fmt=self._fmt, design=self._voice, source_desc=self._mic_source_desc,
            on_speech_started=on_speech_started, on_done=done,
        )
        self._recorder = recorder
        if self._playing_earcons:
            self._recorder_waiting = True
            self._cancel_waiting = lambda: on_done(RecordResult.CANCELLED, None)
        else:
            recorder.start()

    def cancel_recording(self) -> None:
        """Close the microphone now; ``on_done(CANCELLED, None)`` follows. No-op if idle."""
        recorder, self._recorder = self._recorder, None
        if recorder is None:
            return
        if self._recorder_waiting:
            self._recorder_waiting = False
            callback, self._cancel_waiting = self._cancel_waiting, None
            if callback is not None:
                _call_soon(callback)
        else:
            recorder.stop()

    def play_file(self, path: Path, on_done: Callable[[PlaybackResult], None]) -> None:
        """Play an audio file of any format GStreamer can decode."""
        self._check_free()

        def done(result: PlaybackResult) -> None:
            if self._player is player:
                self._player = None
            on_done(result)

        sink = self._audio_sink_factory() if self._audio_sink_factory is not None else None
        player = Player(path, done, sink)
        self._player = player
        player.play()

    def stop_playback(self) -> None:
        """Stop now; ``on_done(STOPPED)`` runs before this returns. No-op if idle."""
        if self._player is not None:
            self._player.stop()

    def play_earcon(self, earcon: Earcon) -> None:
        """Play a short sound without blocking. Ignored while the microphone is open."""
        if self._closed:
            return
        if self.mic_open:
            log.warning("Sound %s skipped: the microphone is open", earcon.value)
            return
        pcm = self._earcon_pcm.get(earcon)
        if pcm is None:
            pcm = self._earcon_pcm[earcon] = synth_earcon(self._earcons.sounds[earcon], self._earcons)
        try:
            playback = _EarconPlayback(pcm, self._earcons.sample_rate, self._earcon_sink_desc, self._earcon_ended)
        except GLib.Error as e:
            log.warning("Cannot play a sound: %s", e.message)
            return
        self._playing_earcons.add(playback)

    def shutdown(self) -> None:
        """Close the microphone and every output. The backend cannot be used afterwards."""
        self._closed = True
        self.cancel_recording()
        self.stop_playback()
        for playback in list(self._playing_earcons):
            playback.close()

    def _check_free(self) -> None:
        if self._closed:
            raise RuntimeError("the audio backend is shut down")
        if self._recorder is not None:
            raise RuntimeError("a recording is already running")
        if self._player is not None:
            raise RuntimeError("a playback is already running")

    def _earcon_ended(self, playback: _EarconPlayback) -> None:
        self._playing_earcons.discard(playback)
        if self._recorder_waiting and not self._playing_earcons:
            self._recorder_waiting = False
            self._cancel_waiting = None
            assert self._recorder is not None
            self._recorder.start()
