# SPDX-License-Identifier: AGPL-3.0-or-later
"""LevelVad: pure tests on level sequences, plus synthetic speech in noise."""

from __future__ import annotations

import array
import dataclasses
import math
import random
import subprocess
import wave

import pytest

pytest.importorskip("gi")

from nc_voice import config  # noqa: E402
from nc_voice.audio import LevelVad  # noqa: E402
from nc_voice.types import VadEvent, VoiceDesign  # noqa: E402

START, END, MAX, NONE = (
    VadEvent.SPEECH_STARTED, VadEvent.SPEECH_ENDED, VadEvent.MAX_LENGTH, VadEvent.NO_SPEECH,
)
DESIGN = config.VOICE


def talk(ms: int, peak: float) -> list[float]:
    """Speech-like levels: syllables that rise to ``peak`` and fall 18 dB below."""
    shape = (-18.0, -6.0, 0.0, -3.0, -10.0)
    return [peak + shape[i % len(shape)] for i in range(ms // DESIGN.level_interval_ms)]


def steady(ms: int, level: float, wobble: float = 0.0, seed: int = 1) -> list[float]:
    rnd = random.Random(seed)
    return [level + rnd.uniform(-wobble, wobble) for _ in range(ms // DESIGN.level_interval_ms)]


def run(levels: list[float], design: VoiceDesign = DESIGN) -> tuple[list[tuple[VadEvent, int]], LevelVad]:
    vad, events, t = LevelVad(design), [], 0
    for level in levels:
        t += design.level_interval_ms
        event = vad.feed(t, level)
        if event is not None:
            events.append((event, t))
    return events, vad


def test_start_and_end_times():
    events, vad = run(steady(1000, -60) + steady(2000, -25) + steady(2000, -60))
    assert events == [(START, 1250), (END, 4200)]
    assert vad.noise_floor == -60


def test_pause_of_700_ms_does_not_end_the_utterance():
    events, _ = run(steady(1000, -60) + steady(800, -25) + steady(700, -60) + steady(800, -25) + steady(2000, -60))
    assert events == [(START, 1250), (END, 4500)]


def test_click_is_not_speech():
    events, _ = run(steady(1000, -60) + steady(100, -20) + steady(9000, -60))
    assert events == [(NONE, 8000)]


def test_click_after_speech_does_not_prolong_the_silence():
    events, _ = run(steady(1000, -60) + talk(1000, -20) + steady(600, -60) + [-20.0] + steady(2000, -60))
    assert events[-1][0] is END
    assert events[-1][1] <= 2000 + DESIGN.end_silence_ms


def test_max_length():
    events, _ = run(steady(500, -60) + talk(40_000, -20))
    assert [e for e, _ in events] == [START, MAX]
    assert abs(events[1][1] - events[0][1] - DESIGN.max_utterance_ms) <= DESIGN.min_speech_ms


def test_nothing_after_a_terminal_event():
    events, vad = run(steady(9000, -60))
    assert events == [(NONE, DESIGN.no_speech_timeout_ms)]
    assert vad.feed(20_000, -10) is None


def test_digital_silence():
    events, _ = run([-math.inf] * 20 + steady(1000, -25) + [-math.inf] * 40)
    assert [e for e, _ in events] == [START, END]


def test_calibration_makes_no_decisions_and_is_capped():
    vad = LevelVad()
    for t in range(50, DESIGN.calibration_ms + 1, 50):
        assert vad.feed(t, -10) is None
        assert vad.noise_floor is None
    vad.feed(DESIGN.calibration_ms + 50, -10)
    assert vad.noise_floor == DESIGN.noise_floor_max_db


def test_noisy_room_raises_both_thresholds():
    events, vad = run(steady(1000, -36, 1) + steady(500, -30) + steady(2000, -18) + steady(2000, -36, 1))
    assert vad.noise_floor == pytest.approx(-36, abs=1.5)
    assert vad.onset_threshold() == pytest.approx(vad.noise_floor + 12)
    assert vad.keep_threshold() == pytest.approx(vad.noise_floor + 6)
    assert [e for e, _ in events] == [START, END]
    assert events[0][1] > 1500  # the -30 dB hum did not count
    assert events[1][1] <= 3500 + DESIGN.end_silence_ms


@pytest.mark.parametrize("noise", [-40, -33, -30, -27, -25])
def test_utterance_ends_in_loud_steady_noise(noise):
    """Above the cap of the measured floor the noise alone exceeds the keep threshold."""
    events, _ = run(steady(1000, noise, 1.5) + talk(2000, noise + 15) + steady(6000, noise, 1.5, seed=2))
    assert [e for e, _ in events] == [START, END]
    assert 3000 <= events[1][1] <= 3000 + DESIGN.end_silence_ms + 300


def test_noise_that_starts_during_the_utterance():
    events, _ = run(steady(1000, -60) + talk(2000, -15) + steady(6000, -30, 1.5))
    assert [e for e, _ in events] == [START, END]
    assert events[1][1] <= 3000 + DESIGN.end_silence_ms + 300


def test_noise_as_loud_as_the_speech_ends_the_utterance():
    events, _ = run(steady(1000, -60) + talk(2000, -20) + steady(9000, -21, 1.5))
    assert [e for e, _ in events] == [START, END]
    assert events[1][1] <= 3000 + 3300


def test_steady_noise_alone_is_never_submitted():
    """A vacuum cleaner starts, nobody speaks: no recording may be sent."""
    events, _ = run(steady(1000, -60) + steady(40_000, -20, 1.5))
    assert events[-1][0] is NONE
    assert END not in [e for e, _ in events] and MAX not in [e for e, _ in events]


def test_speech_is_found_after_a_noise_was_learned():
    events, vad = run(steady(1000, -60) + steady(3500, -35, 1) + talk(1500, -12) + steady(3000, -35, 1))
    assert events[-1][0] is END
    assert events[-1][1] <= 6000 + DESIGN.end_silence_ms + 300


def test_user_who_talks_from_the_first_moment_is_heard():
    events, _ = run(talk(400, -20) + steady(200, -58) + talk(1500, -24) + steady(3000, -58))
    assert [e for e, _ in events] == [START, END]


@pytest.mark.parametrize("quiet_ms", [0, 50, 100, 150, 200, 300])
@pytest.mark.parametrize("peak", [-15, -25])
def test_short_answer_right_after_the_microphone_opened(quiet_ms, peak):
    """No pause at all: the words that fall into the calibration are not background noise."""
    events, _ = run(steady(quiet_ms, -62) + talk(900, peak) + steady(3000, -62))
    assert [e for e, _ in events] == [START, END], events
    assert events[1][1] <= quiet_ms + 900 + DESIGN.end_silence_ms + 100


@pytest.mark.parametrize("room", [-65, -50])
@pytest.mark.parametrize("peak", [-15, -20, -25])
def test_level_voice_while_the_room_is_measured_counts_as_speech(room, peak):
    """The user talks when the microphone opens, and those words look like a noisy room."""
    levels = steady(400, peak - 4, 2) + [level for level in talk(1500, peak) if level > peak - 12]
    events, vad = run(levels + steady(4000, room, 1))
    end = len(levels) * DESIGN.level_interval_ms
    assert [e for e, _ in events] == [START, END], events
    assert events[1][1] <= end + DESIGN.end_silence_ms + 100
    assert vad.first_threshold > vad.onset_threshold()


@pytest.mark.parametrize("ms", [400, 1000, 2500, 5000])
def test_a_steady_noise_that_stops_is_not_speech(ms):
    events, _ = run(steady(ms, -28, 1.5) + steady(9000 - ms, -60, 1))
    assert events == [(NONE, DESIGN.no_speech_timeout_ms)]


@pytest.mark.parametrize("ms", [150, 350, 450])
def test_a_thump_when_the_microphone_opens_is_not_speech(ms):
    """A door, or the end of the wake word: over when the room has been measured."""
    thump = [-22.0 - i for i in range(ms // DESIGN.level_interval_ms)]
    events, _ = run(thump + steady(9000 - ms, -60, 1))
    assert events == [(NONE, DESIGN.no_speech_timeout_ms)]


THUMP = [-22.0 - i for i in range(8)]  # 400 ms


def test_a_thump_long_ago_does_not_end_the_next_utterance():
    sentence = steady(1400, -60, 1) + [-30.0, -20.0, -21.0] + steady(150, -60, 1) + talk(2500, -20)
    events, _ = run(THUMP + sentence + steady(3000, -60, 1))
    end = 400 + len(sentence) * DESIGN.level_interval_ms
    assert [e for e, _ in events] == [START, END]
    assert end <= events[1][1] <= end + DESIGN.end_silence_ms + 100


def test_a_thump_and_clicks_are_not_speech():
    events, _ = run(THUMP + steady(1300, -60, 1) + ([-20.0] + steady(350, -60, 1)) * 3 + steady(9000, -60, 1))
    assert events == [(NONE, DESIGN.no_speech_timeout_ms)]


def test_speech_right_after_a_long_noise_is_heard():
    levels = steady(2900, -28, 1) + talk(350, -20) + steady(200, -60) + talk(2500, -20)
    events, _ = run(levels + steady(4000, -60, 1))
    end = len(levels) * DESIGN.level_interval_ms
    assert [e for e, _ in events] == [START, END]
    assert end <= events[1][1] <= end + DESIGN.end_silence_ms + 100


def test_loudest_includes_the_calibration():
    """A sound in the first moments also proves that the microphone works."""
    _, vad = run([-50.0] * 3 + [-math.inf] * 200)
    assert vad.loudest == -50


@pytest.mark.espeak
@pytest.mark.parametrize("voice", ["en-us", "en-gb", "en-us+f3"])
@pytest.mark.parametrize("text", ["summarise my unread mail please", "what is on my calendar today",
                                  "cancel the meeting with the design team"])
def test_microphone_opens_in_the_middle_of_a_sentence(tmp_path, voice, text):
    wav = tmp_path / "s.wav"
    subprocess.run(["espeak-ng", "-v", voice, "-s", "160", "-w", str(wav), text], check=True)
    with wave.open(str(wav)) as w:
        n = w.getframerate() * DESIGN.level_interval_ms // 1000
        pcm = array.array("h", w.readframes(w.getnframes()))
    rms = math.sqrt(sum(x * x for x in pcm) / len(pcm))
    for speech_db in (-20, -25, -30):
        gain = 10 ** (speech_db / 20) / rms
        frames = [pcm[k:k + n] for k in range(0, len(pcm) - n + 1, n)]
        levels = [max(-65.0, 20 * math.log10(max(1e-9, gain * math.sqrt(sum(x * x for x in f) / n)))) for f in frames]
        for cut in range(0, 13):  # up to 600 ms are missing
            events, _ = run(levels[cut:] + steady(9000, -65, 1))
            assert [e for e, _ in events] == [START, END], (speech_db, cut, events)


@pytest.mark.parametrize("room", [-60, -45, -33])
def test_click_while_the_room_is_measured(room):
    """The key of the shortcut: no speech, and the room is still measured correctly."""
    levels = steady(9000, room, 1)
    levels[1:3] = [-14.0, -22.0]
    events, vad = run(levels)
    assert events == [(NONE, DESIGN.no_speech_timeout_ms)]
    assert vad.noise_floor <= room + 1


@pytest.mark.espeak
@pytest.mark.parametrize("voice", ["en-us", "en-gb+f3"])
@pytest.mark.parametrize("text", ["What is on my calendar today?", "Stop the music", "Please add lunch at noon."])
def test_real_waveform_from_the_first_moment(tmp_path, voice, text):
    wav = tmp_path / "s.wav"
    subprocess.run(["espeak-ng", "-v", voice, "-s", "160", "-w", str(wav), text], check=True)
    with wave.open(str(wav)) as w:
        n = w.getframerate() * DESIGN.level_interval_ms // 1000
        pcm = array.array("h", w.readframes(w.getnframes()))
    for gain in (1.0, 0.3):
        frames = [pcm[k:k + n] for k in range(0, len(pcm) - n + 1, n)]
        levels = [20 * math.log10(max(1e-4, gain * math.sqrt(sum(x * x for x in f) / n) / 32768)) for f in frames]
        for quiet_ms in (0, 100, 200):
            events, _ = run(steady(quiet_ms, -65) + levels + steady(3000, -65))
            assert [e for e, _ in events] == [START, END], (gain, quiet_ms, events)


def test_uses_the_design_values():
    fast = dataclasses.replace(DESIGN, end_silence_ms=400, no_speech_timeout_ms=1000)
    events, _ = run(steady(500, -60) + steady(500, -20) + steady(1000, -60), fast)
    assert events == [(START, 750), (END, 1400)]
    assert run(steady(2000, -60), fast)[0] == [(NONE, 1000)]


@pytest.mark.espeak
@pytest.mark.parametrize(
    ("noise_db", "snr"), [(-55, 30), (-55, 20), (-38, 25), (-38, 20), (-38, 12), (-30, 20), (-30, 12)]
)
def test_real_waveforms_in_noise(tmp_path, noise_db, snr):
    """espeak-ng sentence plus white noise, measured in 50 ms RMS frames."""
    wav = tmp_path / "s.wav"
    subprocess.run(["espeak-ng", "-v", "en-us", "-s", "150", "-w", str(wav),
                    "What is on my calendar tomorrow, and who is coming to the team meeting?"], check=True)
    with wave.open(str(wav)) as w:
        rate = w.getframerate()
        voice = array.array("h", w.readframes(w.getnframes()))
    loudest = max(abs(x) for x in voice)
    end = max(i for i, x in enumerate(voice) if abs(x) > loudest / 50)
    voice = voice[: end + 1]
    rms = math.sqrt(sum(x * x for x in voice) / len(voice))
    gain = 10 ** ((noise_db + snr) / 20) / rms
    rnd = random.Random(7)
    sigma = 10 ** (noise_db / 20)
    signal = [0.0] * rate + [gain * x for x in voice] + [0.0] * (4 * rate)
    n = rate * DESIGN.level_interval_ms // 1000
    levels = []
    for k in range(0, len(signal) - n + 1, n):
        power = sum((x + rnd.gauss(0, sigma)) ** 2 for x in signal[k:k + n]) / n
        levels.append(10 * math.log10(power))
    events, _ = run(levels)
    assert [e for e, _ in events] == [START, END], events
    speech_end = 1000 + len(voice) * 1000 / rate
    assert events[0][1] <= 2000
    assert speech_end + 700 <= events[1][1] <= speech_end + DESIGN.end_silence_ms + 400
