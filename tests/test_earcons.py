# SPDX-License-Identifier: AGPL-3.0-or-later
"""Synthesised sounds: shape of the PCM, and playing them."""

from __future__ import annotations

import array
import math
import time

import pytest

pytest.importorskip("gi")

from gi.repository import GLib  # noqa: E402

from nc_voice import config  # noqa: E402
from nc_voice.audio import GstAudioBackend, synth_earcon  # noqa: E402
from nc_voice.types import Earcon, EarconSpec  # noqa: E402

RATE = config.EARCONS.sample_rate


def samples(spec: EarconSpec) -> array.array:
    return array.array("h", synth_earcon(spec))


@pytest.mark.parametrize("earcon", list(Earcon))
def test_length_and_volume(earcon):
    spec = config.EARCONS.sounds[earcon]
    pcm = samples(spec)
    expected_ms = sum(ms for _, ms in spec.notes) + config.EARCONS.tail_ms
    assert len(pcm) * 1000 / RATE == pytest.approx(expected_ms, abs=1)
    peak_db = 20 * math.log10(max(abs(x) for x in pcm) / 32767)
    assert peak_db == pytest.approx(config.EARCONS.volume_dbfs, abs=0.1)
    assert not any(pcm[-RATE * config.EARCONS.tail_ms // 1000:])
    assert abs(pcm[0]) < 10  # starts without a click


def test_rest_is_silent():
    pcm = samples(EarconSpec(((880.0, 50), (0.0, 100), (880.0, 50))))
    rest = pcm[RATE * 50 // 1000: RATE * 150 // 1000]
    assert len(rest) == RATE // 10 and not any(rest)
    assert any(pcm[RATE * 150 // 1000: RATE * 200 // 1000])


def test_only_rests_do_not_divide_by_zero():
    assert not any(samples(EarconSpec(((0.0, 50),))))


def test_pitch():
    pcm = samples(EarconSpec(((500.0, 200),)))[: RATE // 5]
    rising = sum(1 for a, b in zip(pcm, pcm[1:]) if a < 0 <= b)
    assert rising == pytest.approx(100, abs=2)


def test_glide():
    """The pitch ends at glide times its start, so the sound has as many waves as its mean pitch."""
    pcm = samples(EarconSpec(((400.0, 200),), glide=2.0))[: RATE // 5]
    crossings = [i for i, (a, b) in enumerate(zip(pcm, pcm[1:])) if a < 0 <= b]
    assert len(crossings) == pytest.approx(400 * 0.2 / math.log(2), abs=2)
    assert RATE / (crossings[1] - crossings[0]) == pytest.approx(400, rel=0.05)
    assert RATE / (crossings[-1] - crossings[-2]) == pytest.approx(800, rel=0.05)


def wait_until(condition, timeout_s=5.0) -> bool:
    context, end = GLib.MainContext.default(), time.monotonic() + timeout_s
    while not condition() and time.monotonic() < end:
        context.iteration(False)
        time.sleep(0.002)
    return condition()


@pytest.mark.gst
@pytest.mark.parametrize("earcon", list(Earcon))
def test_plays_to_the_end_in_real_time(earcon):
    backend = GstAudioBackend(earcon_sink_desc="fakesink sync=true")
    length = (sum(ms for _, ms in config.EARCONS.sounds[earcon].notes) + config.EARCONS.tail_ms) / 1000
    start = time.monotonic()
    backend.play_earcon(earcon)
    assert backend._playing_earcons
    assert wait_until(lambda: not backend._playing_earcons)
    assert length - 0.1 <= time.monotonic() - start <= length + 1.0


@pytest.mark.gst
@pytest.mark.parametrize("sink", ["no_such_element", "filesink location=/nonexistent/x"])
def test_a_broken_output_is_not_an_error_for_the_app(sink):
    backend = GstAudioBackend(earcon_sink_desc=sink)
    backend.play_earcon(Earcon.GOT_IT)
    assert wait_until(lambda: not backend._playing_earcons)
