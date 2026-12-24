# SPDX-License-Identifier: AGPL-3.0-or-later
"""Quick check that this machine has the GStreamer parts the audio layer uses."""

from __future__ import annotations

import wave

import pytest

pytest.importorskip("gi")
pytestmark = pytest.mark.gst


def _run_to_eos(pipeline, after_start=lambda: None) -> str:
    from gi.repository import GLib, Gst

    loop, result = GLib.MainLoop(), []
    bus = pipeline.get_bus()
    bus.add_signal_watch()

    def on_message(_bus, msg):
        if msg.type in (Gst.MessageType.EOS, Gst.MessageType.ERROR):
            result.append(msg.type.first_value_nick)
            loop.quit()

    bus.connect("message", on_message)
    guard = GLib.timeout_add(10_000, loop.quit)
    pipeline.set_state(Gst.State.PLAYING)
    after_start()
    loop.run()
    bus.remove_signal_watch()
    pipeline.set_state(Gst.State.NULL)
    if result:
        GLib.source_remove(guard)
    return result[0] if result else "timeout"


def test_level_and_wavenc(tmp_path):
    from nc_voice.audio import Gst

    out = tmp_path / "a.wav"
    pipeline = Gst.parse_launch(
        "audiotestsrc num-buffers=50 samplesperbuffer=160 ! audio/x-raw,format=S16LE,rate=16000,channels=1 ! "
        f"level ! wavenc ! filesink location={out}"
    )
    assert _run_to_eos(pipeline) == "eos"
    with wave.open(str(out)) as w:
        assert w.getnframes() == 50 * 160


def test_appsrc_without_the_gstapp_typelib():
    from nc_voice.audio import Gst

    pipeline = Gst.parse_launch(
        "appsrc name=s format=time caps=audio/x-raw,format=S16LE,rate=48000,channels=1,layout=interleaved ! "
        "audioconvert ! audioresample ! fakesink name=out"
    )
    source = pipeline.get_by_name("s")

    def push():
        source.emit("push-buffer", Gst.Buffer.new_wrapped(bytes(9600)))
        source.emit("end-of-stream")

    assert _run_to_eos(pipeline, push) == "eos"


@pytest.mark.parametrize("name", ["autoaudiosink", "autoaudiosrc", "playbin", "level", "wavenc", "appsink"])
def test_elements_exist(name):
    from nc_voice.audio import Gst

    assert Gst.ElementFactory.find(name) is not None
