# SPDX-License-Identifier: AGPL-3.0-or-later
"""Recorder, Player and GstAudioBackend with real GStreamer pipelines."""

from __future__ import annotations

import array
import dataclasses
import math
import random
import re
import threading
import time
import wave

import pytest

gi = pytest.importorskip("gi")
gi.require_version("Gst", "1.0")

from gi.repository import GLib, Gst  # noqa: E402

from nc_voice import audio, config  # noqa: E402
from nc_voice.audio import GstAudioBackend, Player, Recorder  # noqa: E402
from nc_voice.types import AudioFormat, Earcon, PlaybackResult, RecordResult  # noqa: E402

pytestmark = pytest.mark.gst
RATE = 16_000
FAST = dataclasses.replace(
    config.VOICE, calibration_ms=100, min_speech_ms=100, end_silence_ms=300,
    no_speech_timeout_ms=600, max_utterance_ms=2000,
)
LIVE_VOICE = "audiotestsrc is-live=true wave=sine freq=220 volume=0.3"
LIVE_SILENCE = "audiotestsrc is-live=true wave=silence"


def wait_until(condition, timeout_s=8.0) -> bool:
    context, end = GLib.MainContext.default(), time.monotonic() + timeout_s
    while not condition() and time.monotonic() < end:
        context.iteration(False)
        time.sleep(0.002)
    return condition()


def spin(ms: int) -> None:
    end = time.monotonic() + ms / 1000
    wait_until(lambda: time.monotonic() >= end)


def make_wav(path, parts) -> None:
    """parts: (ms, amplitude 0..1); a syllable rhythm of 4 Hz over quiet noise."""
    rnd, pcm, i = random.Random(3), array.array("h"), 0
    for ms, amplitude in parts:
        for _ in range(RATE * ms // 1000):
            rhythm = 0.55 + 0.45 * math.sin(2 * math.pi * 4 * i / RATE)
            x = amplitude * rhythm * math.sin(2 * math.pi * 220 * i / RATE) + rnd.gauss(0, 0.001)
            pcm.append(int(32767 * max(-1.0, min(1.0, x))))
            i += 1
    with wave.open(str(path), "wb") as w:
        w.setparams((1, 2, RATE, 0, "NONE", ""))
        w.writeframes(pcm.tobytes())


def file_source(path) -> str:
    return f"filesrc location={path} ! wavparse"


class Log:
    """Collects the callbacks and the state the microphone had at that moment."""

    def __init__(self):
        self.calls, self.threads, self.states = [], set(), []
        self.source = None

    def started(self):
        self.threads.add(threading.current_thread())
        self.calls.append("speech")

    def done(self, result, path=None):
        self.threads.add(threading.current_thread())
        if self.source is not None:
            self.states.append(self.source.get_state(0)[1])
        self.calls.append((result, path))

    @property
    def results(self):
        return [c for c in self.calls if c != "speech"]


def first_source(pipeline):
    found = []
    iterator = pipeline.iterate_sources()
    while True:
        status, element = iterator.next()
        if status != Gst.IteratorResult.OK:
            return found[0]
        found.append(element)


def record(tmp_path, source, design=FAST, fmt=AudioFormat.WAV):
    log, out = Log(), tmp_path / "rec out"  # a space in the path must not matter
    recorder = Recorder(out, fmt=fmt, design=design, source_desc=source,
                        on_speech_started=log.started, on_done=log.done)
    recorder.start()
    if recorder.active:
        log.source = first_source(recorder._pipeline)
    assert wait_until(lambda: log.results)
    spin(50)
    assert len(log.results) == 1
    assert not recorder.active
    if log.source is not None:
        assert log.states == [Gst.State.NULL]  # released before the callback
    assert log.threads == {threading.main_thread()}
    return log, out


def test_speech_gives_a_valid_wav(tmp_path):
    make_wav(tmp_path / "in.wav", [(400, 0), (1000, 0.4), (1500, 0)])
    log, out = record(tmp_path, file_source(tmp_path / "in.wav"))
    assert log.calls == ["speech", (RecordResult.SPEECH_ENDED, out)]
    with wave.open(str(out)) as w:
        assert (w.getframerate(), w.getnchannels(), w.getsampwidth()) == (RATE, 1, 2)
        assert 1.6 <= w.getnframes() / RATE <= 3.0
        frames = array.array("h", w.readframes(w.getnframes()))
        assert max(frames) > 8000


@pytest.mark.parametrize("fmt", [AudioFormat.OGG_OPUS, AudioFormat.WEBM_OPUS])
def test_opus_formats(tmp_path, fmt):
    make_wav(tmp_path / "in.wav", [(400, 0), (800, 0.4), (1500, 0)])
    log, out = record(tmp_path, file_source(tmp_path / "in.wav"), fmt=fmt)
    assert log.results == [(RecordResult.SPEECH_ENDED, out)]
    assert out.read_bytes()[:4] == (b"OggS" if fmt is AudioFormat.OGG_OPUS else b"\x1a\x45\xdf\xa3")


def test_no_speech_deletes_the_file(tmp_path):
    make_wav(tmp_path / "in.wav", [(2000, 0)])
    log, out = record(tmp_path, file_source(tmp_path / "in.wav"))
    assert log.calls == [(RecordResult.NO_SPEECH, None)]
    assert not out.exists()


def test_a_recording_that_cannot_be_finalised_is_logged_as_an_error(tmp_path, caplog):
    caplog.set_level("INFO", logger="nc_voice.audio")
    log = Log()
    recorder = Recorder(tmp_path / "x.wav", design=FAST, on_done=log.done)
    recorder._path.write_bytes(b"")
    recorder._result = RecordResult.SPEECH_ENDED
    recorder._on_eos_timeout()
    assert log.results == [(RecordResult.ERROR, None)]
    assert "Recording: error after" in caplog.text and "speech_ended" not in caplog.text


def test_the_log_says_why_nothing_was_heard(tmp_path, caplog):
    caplog.set_level("INFO", logger="nc_voice.audio")
    make_wav(tmp_path / "in.wav", [(300, 0), (2000, 0.004)])  # talking, but far too quiet
    record(tmp_path, file_source(tmp_path / "in.wav"))
    line, = [r.getMessage() for r in caplog.records if r.getMessage().startswith("Recording: ")]
    assert re.fullmatch(r"Recording: no_speech after \d\.\d s; first sound data after \d{1,3} ms; "
                        r"loudest -(4|5)\d dB, speech started at -\d\d dB at first and -\d\d dB at the end", line), line


def test_max_length(tmp_path):
    make_wav(tmp_path / "in.wav", [(300, 0), (4000, 0.4)])
    log, out = record(tmp_path, file_source(tmp_path / "in.wav"))
    assert log.results == [(RecordResult.MAX_LENGTH, out)]
    assert out.exists()


def test_live_source_in_real_time(tmp_path):
    source = f"{LIVE_VOICE} ! volume name=gate mute=true"
    log, out = Log(), tmp_path / "live.wav"
    recorder = Recorder(out, design=FAST, source_desc=source, on_speech_started=log.started, on_done=log.done)
    start = time.monotonic()
    recorder.start()
    log.source = first_source(recorder._pipeline)
    gate = recorder._pipeline.get_by_name("gate")
    spin(300)
    gate.set_property("mute", False)
    spin(600)
    gate.set_property("mute", True)
    assert wait_until(lambda: log.results)
    assert 1.1 <= time.monotonic() - start <= 1.9
    assert log.calls == ["speech", (RecordResult.SPEECH_ENDED, out)]
    assert log.states == [Gst.State.NULL]


def test_stop_releases_the_microphone_before_it_returns(tmp_path):
    log, out = Log(), tmp_path / "x.wav"
    recorder = Recorder(out, design=FAST, source_desc=LIVE_VOICE, on_done=log.done)
    recorder.start()
    log.source = first_source(recorder._pipeline)
    spin(200)
    recorder.stop()
    assert log.source.get_state(0)[1] == Gst.State.NULL
    assert not recorder.active and not out.exists()
    assert log.results == []  # not re-entrant
    recorder.stop()
    spin(100)
    assert log.results == [(RecordResult.CANCELLED, None)]


@pytest.mark.parametrize("source", ["no_such_element", "filesrc location=/nonexistent/a.wav ! wavparse"])
def test_source_that_cannot_open_fails_synchronously(tmp_path, source):
    log, out = Log(), tmp_path / "x.wav"
    recorder = Recorder(out, source_desc=source, on_done=log.done)
    recorder.start()
    assert log.calls == [(RecordResult.ERROR, None)]
    assert not recorder.active and not out.exists()


def test_error_while_recording(tmp_path):
    """The device goes away in the middle of an utterance."""
    log, out = record(tmp_path, f"{LIVE_VOICE} ! identity error-after=20")
    assert log.results == [(RecordResult.ERROR, None)]
    assert not out.exists()


def test_source_that_ends_without_speech_is_an_error(tmp_path):
    log, _ = record(tmp_path, "audiotestsrc wave=silence num-buffers=5")
    assert log.calls == [(RecordResult.ERROR, None)]


def test_microphone_without_data_is_closed(tmp_path, monkeypatch):
    monkeypatch.setattr(audio, "STALL_TIMEOUT_MS", 150)
    log, _ = record(tmp_path, f"{LIVE_VOICE} ! valve drop=true")
    assert log.calls == [(RecordResult.ERROR, None)]


@pytest.mark.parametrize(
    ("fmt", "result"),
    [(AudioFormat.WAV, RecordResult.SPEECH_ENDED), (AudioFormat.OGG_OPUS, RecordResult.ERROR)],
)
def test_file_that_is_not_finalised(tmp_path, monkeypatch, fmt, result):
    """EOS never arrives: the microphone closes anyway, a WAV file is repaired."""
    monkeypatch.setattr(audio, "EOS_TIMEOUT_MS", 200)
    make_wav(tmp_path / "in.wav", [(400, 0), (800, 0.4), (1000, 0)])
    log, out = Log(), tmp_path / "out"
    recorder = Recorder(out, fmt=fmt, design=FAST, source_desc=f"{file_source(tmp_path / 'in.wav')} ! identity name=i",
                        on_done=log.done)
    real_parse = Gst.parse_launch

    def parse(description):
        pipeline = real_parse(description)
        pad = pipeline.get_by_name("i").get_static_pad("src")
        pad.add_probe(
            Gst.PadProbeType.EVENT_DOWNSTREAM,
            lambda _p, info: Gst.PadProbeReturn.DROP
            if info.get_event().type == Gst.EventType.EOS else Gst.PadProbeReturn.OK,
        )
        return pipeline

    monkeypatch.setattr(audio.Gst, "parse_launch", parse)
    recorder.start()
    assert wait_until(lambda: log.results)
    assert log.results[0][0] is result
    assert not recorder.active
    if result is RecordResult.ERROR:
        assert not out.exists()
        return
    with wave.open(str(out)) as w:
        assert w.getnframes() / RATE > 1.4
        assert len(w.readframes(w.getnframes())) == w.getnframes() * 2


def test_recorder_is_used_once(tmp_path):
    log, _ = Log(), None
    recorder = Recorder(tmp_path / "x.wav", source_desc="no_such_element", on_done=log.done)
    recorder.start()
    with pytest.raises(RuntimeError):
        recorder.start()


def test_mic_source_is_a_valid_description():
    pipeline = Gst.parse_launch(f"{audio.mic_source_description()} ! fakesink")
    if Gst.ElementFactory.find("pulsesrc"):
        properties = first_source(pipeline).get_property("stream-properties")
        assert properties.get_string("media.role") == "phone"
        assert properties.get_string("application.name") == "NC Voice"


# -- playback --------------------------------------------------------------


def sync_sink():
    sink = Gst.ElementFactory.make("fakesink", None)
    sink.set_property("sync", True)
    return sink


def test_player_plays_to_the_end(tmp_path):
    make_wav(tmp_path / "a b#1.wav", [(600, 0.3)])
    log, start = Log(), time.monotonic()
    Player(tmp_path / "a b#1.wav", log.done, sync_sink()).play()
    assert wait_until(lambda: log.results)
    assert log.results == [(PlaybackResult.EOS, None)]
    assert 0.5 <= time.monotonic() - start <= 1.5


def test_player_stop_is_synchronous(tmp_path):
    make_wav(tmp_path / "a.wav", [(3000, 0.3)])
    log = Log()
    player = Player(tmp_path / "a.wav", log.done, sync_sink())
    player.play()
    spin(150)
    player.stop()
    assert log.results == [(PlaybackResult.STOPPED, None)]
    player.stop()
    spin(50)
    assert len(log.results) == 1


@pytest.mark.parametrize("content", [None, b"this is not audio " * 50])
def test_player_error_is_not_reentrant(tmp_path, content):
    path = tmp_path / "bad.mp3"
    if content is not None:
        path.write_bytes(content)
    log = Log()
    Player(path, log.done, sync_sink()).play()
    assert log.results == []
    assert wait_until(lambda: log.results)
    spin(50)
    assert log.results == [(PlaybackResult.ERROR, None)]


@pytest.mark.parametrize("sound_ms", [0, 2])
def test_player_reports_a_file_without_sound_as_an_error(tmp_path, sound_ms):
    make_wav(tmp_path / "a.wav", [(500, 0.3)])
    header_and_a_bit = (tmp_path / "a.wav").read_bytes()[:44 + sound_ms * RATE * 2 // 1000]
    (tmp_path / "a.wav").write_bytes(header_and_a_bit)
    log = Log()
    Player(tmp_path / "a.wav", log.done, sync_sink()).play()
    assert wait_until(lambda: log.results)
    assert log.results == [(PlaybackResult.ERROR, None)]


@pytest.mark.parametrize("sink", [
    "filesink location=/nonexistent/device",  # cannot be opened
    "identity error-after=3 ! fakesink sync=true",  # fails while it plays
    "capsfilter caps=video/x-raw ! fakesink",  # takes no sound
])
def test_player_tells_a_broken_output_from_a_broken_file(tmp_path, sink):
    make_wav(tmp_path / "a.wav", [(1000, 0.3)])
    log = Log()
    Player(tmp_path / "a.wav", log.done, Gst.parse_bin_from_description(sink, True)).play()
    assert wait_until(lambda: log.results)
    spin(50)
    assert log.results == [(PlaybackResult.OUTPUT_ERROR, None)]


# -- the backend -----------------------------------------------------------


def backend(source=LIVE_VOICE, **kw) -> GstAudioBackend:
    return GstAudioBackend(voice=FAST, mic_source_desc=source, audio_sink_factory=sync_sink,
                           earcon_sink_desc="fakesink sync=true", **kw)


def test_backend_records_and_can_record_again(tmp_path):
    make_wav(tmp_path / "in.wav", [(400, 0), (800, 0.4), (1000, 0)])
    b, log = backend(file_source(tmp_path / "in.wav")), Log()
    for n in (1, 2, 3):
        out = tmp_path / f"{n}.wav"
        b.start_recording(out, log.started, log.done)
        assert b.mic_open
        assert wait_until(lambda: len(log.results) == n)
        assert log.results[-1] == (RecordResult.SPEECH_ENDED, out)
        assert not b.mic_open
    assert log.threads == {threading.main_thread()}


def test_backend_can_start_the_next_recording_from_on_done(tmp_path):
    make_wav(tmp_path / "in.wav", [(1500, 0)])
    b, log = backend(file_source(tmp_path / "in.wav")), Log()

    def again(result, path):
        log.done(result, path)
        b.start_recording(tmp_path / "2.wav", log.started, log.done)

    b.start_recording(tmp_path / "1.wav", log.started, again)
    assert wait_until(lambda: len(log.results) == 2)


def test_backend_allows_one_operation_at_a_time(tmp_path):
    b, log = backend(), Log()
    b.start_recording(tmp_path / "1.wav", log.started, log.done)
    with pytest.raises(RuntimeError):
        b.start_recording(tmp_path / "2.wav", log.started, log.done)
    with pytest.raises(RuntimeError):
        b.play_file(tmp_path / "2.wav", log.done)
    b.cancel_recording()
    assert not b.mic_open
    b.cancel_recording()
    spin(50)
    assert log.results == [(RecordResult.CANCELLED, None)]


def test_backend_cancel_from_the_speech_callback(tmp_path):
    b, log = backend(), Log()
    b.start_recording(tmp_path / "1.wav", b.cancel_recording, log.done)
    assert wait_until(lambda: log.results)
    assert log.results == [(RecordResult.CANCELLED, None)]
    assert not (tmp_path / "1.wav").exists()


def test_microphone_waits_for_the_earcon(tmp_path):
    b, log = backend(), Log()
    b.play_earcon(Earcon.ATTENTION)
    b.start_recording(tmp_path / "1.wav", log.started, log.done)
    while b._playing_earcons:
        assert not b.mic_open
        GLib.MainContext.default().iteration(True)
    assert b.mic_open
    b.cancel_recording()
    spin(50)
    assert log.results == [(RecordResult.CANCELLED, None)]


def test_cancel_while_waiting_for_the_earcon(tmp_path):
    b, log = backend(), Log()
    b.play_earcon(Earcon.GOT_IT)
    b.start_recording(tmp_path / "1.wav", log.started, log.done)
    b.cancel_recording()
    assert log.results == []
    spin(500)
    assert log.results == [(RecordResult.CANCELLED, None)]
    assert not b.mic_open


def test_no_earcon_while_the_microphone_is_open(tmp_path):
    b, log = backend(), Log()
    b.start_recording(tmp_path / "1.wav", log.started, log.done)
    b.play_earcon(Earcon.GOT_IT)
    assert not b._playing_earcons
    b.cancel_recording()


def test_backend_playback(tmp_path):
    make_wav(tmp_path / "a.wav", [(300, 0.3)])
    b, log = backend(), Log()
    b.play_file(tmp_path / "a.wav", log.done)
    with pytest.raises(RuntimeError):
        b.start_recording(tmp_path / "1.wav", log.started, log.done)
    assert wait_until(lambda: log.results)
    b.play_file(tmp_path / "a.wav", log.done)
    b.stop_playback()
    b.stop_playback()
    assert log.results == [(PlaybackResult.EOS, None), (PlaybackResult.STOPPED, None)]


def test_shutdown_releases_everything(tmp_path):
    b, log = backend(), Log()
    b.start_recording(tmp_path / "1.wav", log.started, log.done)
    source = first_source(b._recorder._pipeline)
    b.shutdown()
    assert source.get_state(0)[1] == Gst.State.NULL
    assert not b.mic_open
    spin(50)
    assert log.results == [(RecordResult.CANCELLED, None)]
    b.play_earcon(Earcon.GOODBYE)
    assert not b._playing_earcons
    with pytest.raises(RuntimeError):
        b.start_recording(tmp_path / "2.wav", log.started, log.done)

    b = backend()
    b.play_earcon(Earcon.GOODBYE)
    b.shutdown()
    assert not b._playing_earcons
