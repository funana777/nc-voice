# SPDX-License-Identifier: AGPL-3.0-or-later
"""Whole conversations through the real parts: controller, client, audio pipelines, cleanup.

Only the edges are replaced: the server is tests/fake_server.py, the microphone is a
GStreamer test source with a "talk" switch, and the speakers are a sink that throws the
sound away at normal speed. A watcher looks at the state of every microphone element during
every test and fails if one is open at the wrong moment.
"""

from __future__ import annotations

import array
import dataclasses
import io
import json
import math
import subprocess
import time
import wave
from pathlib import Path

import pytest

gi = pytest.importorskip("gi")
gi.require_version("Gst", "1.0")

from fake_server import FakeNextcloud  # noqa: E402
from fakes import RecordingObserver  # noqa: E402
from gi.repository import GLib, Gst  # noqa: E402

from nc_voice import config  # noqa: E402
from nc_voice.api import NCClient  # noqa: E402
from nc_voice.audio import GstAudioBackend  # noqa: E402
from nc_voice.cleanup import CleanupService, Ledger  # noqa: E402
from nc_voice.controller import Controller  # noqa: E402
from nc_voice.conversation import Conversation  # noqa: E402
from nc_voice.phrases import PhraseCache  # noqa: E402
from nc_voice.types import (  # noqa: E402
    ConfirmChoice,
    ConvState,
    Earcon,
    EndReason,
    ErrorKind,
    Phrase,
    PlaybackResult,
    ServerPart,
    Settings,
    Stage,
    Start,
    StartSource,
    Stop,
    StopSource,
    WakeWordStatus,
)
from nc_voice.worker import GLibScheduler, Worker  # noqa: E402

pytestmark = pytest.mark.gst

RATE = 16_000
HOUR = 3600
VOICE = dataclasses.replace(
    config.VOICE, calibration_ms=100, min_speech_ms=100, end_silence_ms=300, no_speech_timeout_ms=700,
)
NETWORK = dataclasses.replace(
    config.NETWORK, poll_interval_s=0.03, retry_backoff_factor=0.01, connect_timeout_s=2.0, read_timeout_s=5.0,
)
MICROPHONE = "audiotestsrc name=ncv_test_mic is-live=true wave=sine freq=220 volume=0.3 ! volume name=talk mute=true"
MIC_NAME = "ncv_test_mic"
CALENDAR = {"name": "Create a calendar event", "icon": None, "args": {"title": "Lunch"}}
ESC = Stop(StopSource.ESCAPE)


def tone(ms: int) -> bytes:
    """A WAV file, as a text-to-speech provider would send it."""
    pcm = array.array("h", (int(6000 * math.sin(2 * math.pi * 330 * i / RATE)) for i in range(RATE * ms // 1000)))
    out = io.BytesIO()
    with wave.open(out, "wb") as w:
        w.setparams((1, 2, RATE, 0, "NONE", ""))
        w.writeframes(pcm.tobytes())
    return out.getvalue()


def turn(answer: str = "You have two meetings.", ms: int = 200, **values) -> dict:
    return {"answer": answer, "audio": tone(ms), "audio_mime": "audio/wav", **values}


def quiet_sink() -> Gst.Element:
    sink = Gst.ElementFactory.make("fakesink", None)
    sink.set_property("sync", True)
    return sink


class Microphones:
    """Every microphone element that any pipeline of the app creates."""

    def __init__(self, monkeypatch) -> None:
        self.pipelines: list[Gst.Element] = []
        real_parse = Gst.parse_launch

        def parse(description: str):
            pipeline = real_parse(description)
            if MIC_NAME in description:
                self.pipelines.append(pipeline)
            return pipeline

        monkeypatch.setattr(Gst, "parse_launch", parse)

    def open(self) -> list[Gst.Element]:
        """Pipelines whose microphone element is not completely closed, asked from GStreamer."""
        result = []
        for pipeline in self.pipelines:
            _, state, pending = pipeline.get_by_name(MIC_NAME).get_state(0)
            if state != Gst.State.NULL or pending != Gst.State.VOID_PENDING:
                result.append(pipeline)
        return result


class Audio(GstAudioBackend):
    """The real backend; also remembers what was played."""

    def __init__(self) -> None:
        super().__init__(voice=VOICE, mic_source_desc=MICROPHONE, audio_sink_factory=quiet_sink,
                         earcon_sink_desc="fakesink sync=true")
        self.earcons: list[Earcon] = []
        self.playbacks: list[PlaybackResult] = []
        self.files: list[Path] = []

    def play_earcon(self, earcon):
        self.earcons.append(earcon)
        assert self._player is None, "two sounds at once"
        before = len(self._playing_earcons)
        super().play_earcon(earcon)
        assert self._closed or len(self._playing_earcons) == before + 1, f"{earcon} was not played"

    def play_file(self, path, on_done):
        def done(result):
            self.playbacks.append(result)
            on_done(result)

        self.files.append(path)
        assert not self._playing_earcons or self.earcons[-1] is Earcon.GOT_IT, "two sounds at once"
        super().play_file(path, done)

    @property
    def sound_playing(self) -> bool:
        return bool(self._playing_earcons) or self._player is not None


def pump(condition, *checks, timeout: float = 10.0) -> bool:
    """Run the main loop until ``condition()``, with ``checks`` after every step."""
    context, end = GLib.MainContext.default(), time.monotonic() + timeout
    while True:
        context.iteration(False)
        for check in checks:
            check()
        if condition():
            return True
        if time.monotonic() > end:
            return False
        time.sleep(0.001)


PHRASE_COUNT = sum(map(len, config.PHRASES.texts.values()))


class World(RecordingObserver):
    """A logged-in app without its window."""

    def __init__(self, nc: FakeNextcloud, mics: Microphones, *, network=NETWORK, confirm_timeout_ms=20_000,
                 long_waits_ms=config.CONVERSATION.long_waits_ms):
        super().__init__()
        self.nc, self.mics, self.audio = nc, mics, Audio()
        self.worker, self.scheduler, self.ledger = Worker(), GLibScheduler(), Ledger()
        self.now = time.time()
        self.cleanup = CleanupService(self.ledger, self.worker, self.scheduler, clock=lambda: self.now)
        design = dataclasses.replace(config.CONVERSATION, confirm_timeout_ms=confirm_timeout_ms,
                                     long_waits_ms=long_waits_ms)
        self.phrases = PhraseCache(self.worker)
        self.controller = Controller(audio=self.audio, runner=self.worker, scheduler=self.scheduler,
                                     ledger=self.ledger, machine=Conversation(design), network=network,
                                     phrases=self.phrases)
        self.controller.add_observer(self)
        self.client = NCClient(nc.credentials(), design=network)
        self.controller.set_backend(self.client, server=nc.url, user_id=nc.user_id)

    def fetch_phrases(self) -> None:
        """As the app does after a login."""
        self.phrases.start(self.client, self.nc.url, self.nc.user_id)
        self.until(lambda: len(self.phrase_files()) == PHRASE_COUNT, "the phrases")

    @staticmethod
    def phrase_files() -> list[Path]:
        """Without a file that is still being written (hidden)."""
        return list(config.phrases_dir().glob("[!.]*"))

    # --- the microphone rule ---
    def check_microphone(self) -> None:
        microphones = self.mics.open()
        if microphones:
            assert self.controller.state is ConvState.LISTENING, f"microphone open in {self.controller.state}"
            assert not self.audio.sound_playing, "microphone open during a sound"
            assert len(microphones) == 1

    def stage_changed(self, stage, speech_detected):
        super().stage_changed(stage, speech_detected)
        if stage is not Stage.LISTENING:
            assert not self.mics.open(), f"microphone open when {stage} was announced"

    # --- acting ---
    def until(self, condition, what: str, timeout: float = 10.0) -> None:
        assert pump(condition, self.check_microphone, timeout=timeout), \
            f"timed out waiting for {what}; state {self.controller.state}, events {self.events}"

    def wait(self, ms: int) -> None:
        end = time.monotonic() + ms / 1000
        self.until(lambda: time.monotonic() >= end, "time")

    def start(self) -> None:
        self.controller.handle(Start(StartSource.HOTKEY))

    def listening(self) -> None:
        self.until(lambda: bool(self.mics.open()), "the microphone")

    def say_something(self, ms: int = 400) -> None:
        """Wait for the microphone, talk, and stop talking."""
        self.listening()
        talk = self.mics.open()[0].get_by_name("talk")
        self.wait(200)
        talk.set_property("mute", False)
        self.wait(ms)
        talk.set_property("mute", True)
        self.until(lambda: not self.mics.open(), "the end of the recording")

    def until_state(self, state: ConvState) -> None:
        self.until(lambda: self.controller.state is state, state.value)

    def until_ended(self) -> tuple:
        count = len(self.args_of("conversation_ended"))
        self.until(lambda: len(self.args_of("conversation_ended")) > count or not self.controller.active, "the end")
        assert self.args_of("conversation_ended")
        return self.args_of("conversation_ended")[-1]

    def stages(self) -> list[Stage]:
        return [stage for stage, speech in self.args_of("stage_changed") if not speech]

    def local_audio(self) -> list[Path]:
        return [*config.recordings_dir().iterdir(), *config.answers_dir().iterdir()]

    def settle(self) -> None:
        """Let every running network job finish."""
        self.until(lambda: self.controller._jobs == 0, "network jobs")

    def close(self) -> None:
        self.cleanup.stop()
        self.controller.shutdown()
        pump(lambda: self.controller._jobs == 0, timeout=6)
        self.worker.shutdown()
        pump(lambda: not self.audio.sound_playing, timeout=2)
        assert self.mics.open() == []


@pytest.fixture
def mics(monkeypatch):
    return Microphones(monkeypatch)


@pytest.fixture
def make_world(mics):
    opened = []

    def make(*, network=NETWORK, confirm_timeout_ms=20_000, long_waits_ms=config.CONVERSATION.long_waits_ms,
             **server) -> World:
        nc = FakeNextcloud(**server)
        nc.__enter__()
        world = World(nc, mics, network=network, confirm_timeout_ms=confirm_timeout_ms, long_waits_ms=long_waits_ms)
        opened.append(world)
        return world

    yield make
    for world in opened:
        world.close()
        world.nc.__exit__()


def whole_turn_works(world: World) -> None:
    """After a stop or an error, the next conversation runs as if nothing had happened."""
    world.nc.turn_script[:] = [turn("Working again.")]
    world.start()
    world.say_something()
    world.until(lambda: ("Working again.",) in world.args_of("assistant_text"), "the next answer")
    world.listening()
    assert world.audio.playbacks[-1] is PlaybackResult.EOS
    assert world.until_ended() == (EndReason.NO_SPEECH, None)
    assert world.local_audio() == []


# ---- the microphone does not wait for the server -------------------------------
def test_a_command_right_after_the_start_is_not_lost_on_a_slow_server(make_world):
    world = make_world(turn_script=[turn("Hello.")])
    with world.nc.lock:  # the server answers only after the user has finished talking
        world.start()
        world.say_something()
        world.until(lambda: Stage.THINKING in world.stages(), "thinking")
        assert len(world.local_audio()) == 1 and world.nc.files == {}
    world.until(lambda: ("Hello.",) in world.args_of("assistant_text"), "the answer")
    assert len(world.nc.files) == len(world.nc.sessions) == 1
    assert world.until_ended() == (EndReason.NO_SPEECH, None)
    assert world.local_audio() == []


# ---- the normal conversation ------------------------------------------------
def test_a_silent_microphone_is_an_error_and_the_next_conversation_works(make_world):
    world = make_world()
    world.start()
    reason, error = world.until_ended()
    assert (reason, error.kind) == (EndReason.ERROR, ErrorKind.NOTHING_HEARD)
    assert world.audio.earcons == [Earcon.ERROR] and world.stages()[-1] is Stage.ERROR
    assert world.nc.files == {} and world.local_audio() == []  # silence is not uploaded
    whole_turn_works(world)


def test_two_turns_that_end_with_silence(make_world):
    world = make_world(turn_script=[
        turn("You have two meetings.", transcript="What is on my calendar?"),
        turn("It is at noon.", transcript="When is lunch?"),
    ])
    world.start()
    world.say_something()
    assert world.audio.earcons == [Earcon.GOT_IT]  # the moment the user stops talking
    world.say_something()
    assert world.until_ended() == (EndReason.NO_SPEECH, None)

    one_turn = [Stage.LISTENING, Stage.THINKING, Stage.SPEAKING]
    assert world.stages() == [Stage.STARTING, *one_turn, *one_turn, Stage.LISTENING, Stage.IDLE]
    assert world.args_of("user_text") == [("What is on my calendar?",), ("When is lunch?",)]
    assert world.args_of("assistant_text") == [("You have two meetings.",), ("It is at noon.",)]
    assert world.audio.playbacks == [PlaybackResult.EOS] * 2
    assert world.audio.earcons == [Earcon.GOT_IT, Earcon.GOT_IT, Earcon.GOODBYE]
    assert len(world.mics.pipelines) == 3  # one per listening phase
    assert len(world.args_of("conversation_ended")) == 1

    # One chat session with four messages, and two recordings that contain the voice.
    nc = world.nc
    assert len(nc.sessions) == 1
    assert [m["role"] for m in nc.messages.values()] == ["human", "assistant"] * 2
    assert len(nc.files) == 2
    for _, data, _ in nc.files.values():
        with wave.open(io.BytesIO(data)) as recording:
            assert (recording.getframerate(), recording.getnchannels(), recording.getsampwidth()) == (RATE, 1, 2)
            pcm = array.array("h", recording.readframes(recording.getnframes()))
        assert max(pcm) > 8000
        assert 0.8 <= len(pcm) / RATE <= 2.0
    assert {e.file_path for e in world.ledger.entries()} == set(nc.files)
    assert world.local_audio() == []


@pytest.mark.parametrize("already_talking", [False, True])
def test_after_unmuting_it_hears_the_user_and_answers(make_world, already_talking):
    world = make_world(turn_script=[turn("You have two meetings.", transcript="What is on my calendar?")])
    world.start()
    world.listening()
    world.mics.open()[0].get_by_name("talk").set_property("mute", False)
    world.wait(500)
    world.controller.set_muted(True)
    assert world.mics.open() == []
    world.wait(2_000)  # longer than the pause that ends a recording
    assert world.stages()[-1] is Stage.MUTED and world.nc.files == {}
    world.controller.set_muted(False)
    world.listening()
    if already_talking:
        talk = world.mics.open()[0].get_by_name("talk")
        talk.set_property("mute", False)
        world.wait(2_000)
        talk.set_property("mute", True)
    else:
        world.say_something()
    world.until(lambda: ("You have two meetings.",) in world.args_of("assistant_text"), "the answer")
    assert len(world.nc.files) == 1  # nothing from before the mute was sent


def test_an_answer_without_sound_is_announced_before_listening(make_world):
    """F3: the attention sound, and only after it the microphone (the watcher checks this)."""
    world = make_world(turn_script=[turn("Read this.", audio=None)])
    world.nc.speech_status = "STATUS_FAILED"
    world.start()
    world.say_something()
    world.until(lambda: Earcon.ATTENTION in world.audio.earcons, "the attention sound")
    world.listening()
    assert world.args_of("assistant_text") == [("Read this.",)]
    assert world.audio.playbacks == []


# ---- phrases while the user waits ----------------------------------------------
def test_phrases_in_a_whole_conversation(make_world):
    """The watcher checks the microphone in every step, Audio that no two sounds overlap."""
    world = make_world(turn_script=[turn("First."), turn("Second.", audio=None), turn("Third.")])
    nc = world.nc
    nc.speech = (tone(600), "audio/wav")
    world.fetch_phrases()
    requested = [json.loads(r.body) for r in nc.sent("POST", "/taskprocessing/schedule")]
    assert [r["input"]["input"] for r in requested] == [
        "Okay, one moment.", "Let me check.", "I'm on it.",
        "Still working on it.", "This takes a bit longer.", "I'm still on it."]
    assert not any(r["includeWatermark"] for r in requested)
    nc.speech_status = "STATUS_FAILED"  # the second answer stays without sound
    phrases = set(world.phrase_files())

    world.start()
    world.say_something()
    assert world.audio.sound_playing and world.audio.files[0] in phrases  # the moment the user stops talking
    # The answer comes during the phrase: shown at once, spoken after it.
    world.until(lambda: world.args_of("assistant_text"), "the text")
    assert len(world.audio.files) == 1 and world.audio.playbacks == []
    world.say_something()
    world.until(lambda: Earcon.ATTENTION in world.audio.earcons, "the attention sound")
    world.say_something()
    assert world.until_ended() == (EndReason.NO_SPEECH, None)
    assert world.audio.earcons == [Earcon.ATTENTION, Earcon.GOODBYE]
    said = [path for path in world.audio.files if path in phrases]
    assert len(world.audio.files) == 5 and len(said) == len(set(said)) == 3
    assert world.audio.playbacks == [PlaybackResult.EOS] * 5
    world.controller.shutdown()
    assert world.local_audio() == [] and set(world.phrase_files()) == phrases


@pytest.mark.parametrize("confirmed", [False, True])
def test_long_waits_are_announced(make_world, confirmed):
    slow = turn("Finally.")
    world = make_world(turn_script=[turn(pending_actions=[CALENDAR]), slow] if confirmed else [slow],
                       long_waits_ms=(400, 900))
    world.nc.speech = (tone(150), "audio/wav")
    world.fetch_phrases()
    if confirmed:
        world.start()
        world.say_something()
        world.until_state(ConvState.CONFIRMING)
        world.wait(700)  # the attention sound
    world.nc.polls_before_done = 10**9
    before = len(world.audio.files)
    if confirmed:
        world.controller.handle(ConfirmChoice(True))
    else:
        world.start()
        world.say_something()
    world.wait(2000)
    assert world.controller.state is ConvState.THINKING
    said = [world.phrases.pick(Phrase.STILL_WORKING) for _ in range(3)][1:]  # the order starts again
    assert world.audio.files[before:][-2:] == said
    assert len(world.audio.files) - before == (2 if confirmed else 3)
    world.nc.polls_before_done = 0
    world.listening()
    assert world.args_of("assistant_text")[-1] == ("Finally.",)
    assert world.audio.files.count(said[0]) == 1


def test_stop_during_a_phrase_and_logout(make_world):
    world = make_world(polls_before_done=1)
    world.nc.speech = (tone(3000), "audio/wav")
    world.fetch_phrases()
    world.nc.polls_before_done = 10**9
    world.start()
    world.say_something()
    world.wait(200)
    assert world.audio._player is not None
    world.controller.handle(ESC)
    assert world.audio._player is None and world.audio.playbacks == [PlaybackResult.STOPPED]
    assert world.until_ended() == (EndReason.USER_STOP, None)
    world.controller.set_backend(None)
    world.phrases.forget()
    assert world.phrase_files() == []


def test_logout_while_the_phrases_are_made(make_world):
    world = make_world()
    world.nc.speech_status = "STATUS_RUNNING"
    world.phrases.start(world.client, world.nc.url, world.nc.user_id)
    world.until(lambda: world.nc.sent("GET", "/taskprocessing/task/"), "the first phrase")
    world.phrases.forget()
    world.nc.speech_status = "STATUS_SUCCESSFUL"
    world.wait(200)
    assert world.phrase_files() == [] and len(world.nc.sent("POST", "/taskprocessing/schedule")) == 1


def test_a_damaged_phrase_becomes_the_soft_sound(make_world):
    world = make_world(turn_script=[turn("Hello.")])
    world.nc.speech = (b"this is not audio at all " * 40, "audio/mpeg")
    world.fetch_phrases()
    world.start()
    world.say_something()
    world.until(lambda: world.args_of("assistant_text"), "the answer")
    world.listening()
    assert world.audio.playbacks == [PlaybackResult.ERROR, PlaybackResult.EOS]
    assert len(world.phrase_files()) == PHRASE_COUNT - 1
    world.nc.speech = (tone(100), "audio/wav")
    world.fetch_phrases()  # the next start


def test_a_page_instead_of_a_phrase_is_not_saved(make_world):
    world = make_world()
    world.nc.speech = (b"<html>maintenance</html>", "text/html")
    world.phrases.start(world.client, world.nc.url, world.nc.user_id)
    world.until(lambda: world.nc.sent("GET", "/file/"), "the download")
    world.wait(200)
    assert world.phrase_files() == [] and len(world.nc.sent("POST", "/taskprocessing/schedule")) == 1


# ---- stopping ----------------------------------------------------------------
@pytest.mark.parametrize("stage", [
    "preparing", ConvState.LISTENING, ConvState.THINKING, ConvState.SPEAKING, ConvState.CONFIRMING,
])
def test_stop_in_each_stage(make_world, stage):
    world = make_world(turn_script=[
        turn(ms=5000) if stage is ConvState.SPEAKING else turn(pending_actions=[CALENDAR]),
    ])
    nc = world.nc
    if stage == "preparing":
        with nc.lock:  # the server does not answer yet
            world.start()
            world.listening()
            assert world.controller._machine.session_id is None
            world.controller.handle(ESC)
            assert world.args_of("conversation_ended") == [(EndReason.USER_STOP, None)]
    else:
        if stage is ConvState.THINKING:
            nc.polls_before_done = 10**9
        world.start()
        if stage is ConvState.LISTENING:
            world.listening()
            world.mics.open()[0].get_by_name("talk").set_property("mute", False)
            world.until(lambda: (Stage.LISTENING, True) in world.args_of("stage_changed"), "speech")
        else:
            world.say_something()
        world.until_state(stage)
        if stage is ConvState.THINKING:
            world.until(lambda: nc.sent("GET", "/check_generation"), "the first poll")
        if stage is ConvState.SPEAKING:
            world.wait(200)
        world.controller.handle(ESC)

    # Everything is over before handle() returns, not after some time.
    assert world.mics.open() == [] and world.audio._player is None
    assert not world.controller.active
    assert world.args_of("conversation_ended") == [(EndReason.USER_STOP, None)]
    assert world.audio.earcons[-1] is Earcon.GOODBYE
    world.settle()
    requests = len(nc.requests)
    world.wait(400)
    assert len(nc.requests) == requests  # nothing goes on in the background
    assert world.local_audio() == []
    assert len(world.args_of("conversation_ended")) == 1 and world.stages()[-1] is Stage.IDLE

    if stage == "preparing":
        assert nc.sessions == {}
    if stage is ConvState.LISTENING:
        assert nc.files == {}
    if stage is ConvState.THINKING:  # the upload is known, so it is deleted after 48 h
        assert [e.file_path for e in world.ledger.entries()] == list(nc.files) != []
        assert world.args_of("assistant_text") == []
    if stage is ConvState.SPEAKING:
        assert world.audio.playbacks == [PlaybackResult.STOPPED]
    if stage is ConvState.CONFIRMING:
        assert not any("agencyConfirm" in r.path for r in nc.requests)

    nc.polls_before_done = 1
    whole_turn_works(world)


# ---- a server that is not ready -----------------------------------------------
@pytest.mark.parametrize("part", list(ServerPart), ids=lambda part: part.name.lower())
def test_a_missing_server_part_is_named_and_nothing_is_sent(make_world, part):
    world = make_world(task_types={p.value for p in ServerPart} - {part.value})
    world.start()
    reason, error = world.until_ended()
    assert reason is EndReason.ERROR and error.missing == (part,)
    assert error.message == config.MISSING_PART_MESSAGES[part]
    assert world.args_of("error") == [(error,)]
    assert world.mics.open() == [] and world.nc.sessions == {} and world.nc.files == {}
    assert world.audio.earcons == [Earcon.ERROR]


@pytest.mark.parametrize(("server", "kind"), [
    ({"assistant_installed": False}, ErrorKind.ASSISTANT_NOT_INSTALLED),
    ({"assistant_enabled": False}, ErrorKind.ASSISTANT_DISABLED),
])
def test_no_assistant(make_world, server, kind):
    world = make_world(**server)
    world.start()
    _, error = world.until_ended()
    assert (error.kind, error.message) == (kind, config.ERROR_MESSAGES[kind])
    assert world.mics.open() == [] and world.nc.sessions == {}


# ---- confirmation --------------------------------------------------------------
@pytest.mark.parametrize("speech", ["server", "requested", "failed"])
def test_confirm_runs_the_action_and_the_conversation_goes_on(make_world, speech):
    """The real server sends no audio after a confirmation: the app requests the speech."""
    spoken = turn("The event is in your calendar.")
    done = spoken if speech == "server" else {**spoken, "audio": None}
    world = make_world(
        turn_script=[turn("Shall I add it?", pending_actions=[CALENDAR]), done],
        stale_pending_in_200=True,  # the race of api-contract.md 4.3
    )
    world.nc.speech = (spoken["audio"], "audio/x-wav")
    if speech == "failed":
        world.nc.speech_status = "STATUS_FAILED"
    world.start()
    world.say_something()
    world.until_state(ConvState.CONFIRMING)
    assert world.audio.playbacks == [PlaybackResult.EOS]  # the question was spoken first
    prompt, actions = world.args_of("confirmation_requested")[0]
    assert prompt == "The Assistant wants to: Create a calendar event. Confirm?"
    assert actions[0].args == {"title": "Lunch"}
    assert not any("agencyConfirm" in r.path for r in world.nc.requests)  # nothing without the user
    world.wait(600)  # the microphone stays closed while the app waits for the choice

    world.controller.handle(ConfirmChoice(True))
    world.until_state(ConvState.LISTENING)
    generated = [r.path for r in world.nc.sent("GET", "/chat/generate")]
    assert len(generated) == 2 and "agencyConfirm=1" in generated[1]
    assert world.args_of("assistant_text")[-1] == ("The event is in your calendar.",)
    assert len(world.args_of("confirmation_requested")) == 1  # not asked twice
    assert world.audio.playbacks == [PlaybackResult.EOS] * (1 if speech == "failed" else 2)
    assert len(world.nc.sent("POST", "/taskprocessing/schedule")) == (0 if speech == "server" else 1)
    assert world.until_ended() == (EndReason.NO_SPEECH, None)
    assert len(world.nc.sessions) == 1 and world.local_audio() == []


def test_the_answer_is_shown_while_its_speech_is_slow(make_world):
    """And a stop in that time keeps it: the action is done."""
    world = make_world(turn_script=[turn("Shall I share it?", pending_actions=[CALENDAR]),
                                    turn("Done: https://cloud/s/AbC", audio=None)])
    world.nc.speech_status = "STATUS_RUNNING"
    world.start()
    world.say_something()
    world.until_state(ConvState.CONFIRMING)
    world.controller.handle(ConfirmChoice(True))
    shown = [("Shall I share it?",), ("Done: https://cloud/s/AbC",)]
    world.until(lambda: world.args_of("assistant_text") == shown, "the text", timeout=5)
    world.until(lambda: world.nc.sent("GET", "/taskprocessing/task/"), "the speech request")
    assert world.controller.state is ConvState.THINKING  # the microphone is closed
    world.controller.handle(ESC)
    world.settle()
    assert world.args_of("assistant_text") == shown
    assert world.args_of("conversation_ended") == [(EndReason.USER_STOP, None)] and world.local_audio() == []


@pytest.mark.parametrize("reason", [EndReason.CONFIRM_CANCELLED, EndReason.CONFIRM_TIMEOUT])
def test_without_a_confirmation_nothing_is_sent(make_world, reason):
    timed_out = reason is EndReason.CONFIRM_TIMEOUT
    world = make_world(turn_script=[turn(pending_actions=[CALENDAR])], confirm_timeout_ms=300 if timed_out else 20_000)
    world.start()
    world.say_something()
    world.until_state(ConvState.CONFIRMING)
    requests = len(world.nc.requests)
    if not timed_out:
        world.controller.handle(ConfirmChoice(False))
    assert world.until_ended() == (reason, None)
    world.wait(300)
    assert len(world.nc.requests) == requests
    assert world.names().count("confirmation_hidden") == 1
    whole_turn_works(world)


# ---- failures -------------------------------------------------------------------
@pytest.mark.parametrize(("server", "kind", "message"), [
    ({"turn_script": [turn(fail={"userFacingErrorMessage": "Your quota is used up."})]},
     ErrorKind.TASK_FAILED, "Your quota is used up."),
    ({"turn_script": [turn(fail={"task_status": 4})]}, ErrorKind.TASK_FAILED, "The Assistant could not answer."),
    ({"fail_next": {"/ocs/v2.php/apps/assistant/chat/generate": 500}}, ErrorKind.SERVER, None),
    ({"fail_next": {"/ocs/v2.php/apps/assistant/api/v1/input-file": 503}}, ErrorKind.SERVER, None),
    ({"fail_next": {"/ocs/v2.php/apps/assistant/chat/new_message": 401}}, ErrorKind.AUTH, None),
], ids=["task-with-reason", "task", "generate", "upload", "login"])
def test_server_failure_ends_the_conversation_and_the_next_one_works(make_world, server, kind, message):
    world = make_world(**server)
    world.start()
    world.say_something()
    reason, error = world.until_ended()
    assert (reason, error.kind, error.message) == (EndReason.ERROR, kind, message or config.ERROR_MESSAGES[kind])
    assert world.args_of("error") == [(error,)] and world.stages()[-1] is Stage.ERROR
    assert world.audio.earcons == [Earcon.GOT_IT, Earcon.ERROR]
    assert world.local_audio() == []
    assert len(world.nc.sent("GET", "/chat/generate")) <= 1  # never repeated by itself
    assert len(world.ledger.entries()) == len(world.nc.files)  # also after a failure
    whole_turn_works(world)


def test_server_goes_away_while_thinking(make_world):
    world = make_world(network=dataclasses.replace(NETWORK, generation_timeout_s=1.0), polls_before_done=10**9)
    world.start()
    world.say_something()
    world.until(lambda: world.nc.sent("GET", "/check_generation"), "the first poll")
    world.nc.fail_next["/"] = [503] * 10_000
    reason, error = world.until_ended()
    assert (reason, error.kind) == (EndReason.ERROR, ErrorKind.TIMEOUT)
    assert world.local_audio() == []


def test_server_cannot_be_reached(make_world):
    world = make_world()
    client = NCClient(dataclasses.replace(world.nc.credentials(), server="http://127.0.0.1:9"), design=NETWORK)
    world.controller.set_backend(client, server="http://127.0.0.1:9", user_id="alice")  # nothing listens there
    world.start()
    _, error = world.until_ended()
    assert error.kind is ErrorKind.NETWORK and world.mics.open() == []


# ---- 48 hours ---------------------------------------------------------------------
def test_recordings_are_deleted_after_48_hours(make_world):
    world = make_world(turn_script=[turn(), turn(fail={"task_status": 4})])
    nc = world.nc
    world.start()
    world.say_something()
    world.say_something()  # this turn fails; its recording counts too
    assert world.until_ended()[0] is EndReason.ERROR
    recordings = set(nc.files)
    assert len(recordings) == 2 and len(world.ledger.entries()) == 2

    # Files that must stay, and one of ours that a crash kept out of the ledger.
    folder, uploaded = "/alice/files/Assistant", time.time()
    own = nc.add_file(f"{folder}/my notes.wav", mtime=uploaded - 100 * HOUR)
    orphan = f"{folder}/2026-01-01_10.00.00 nc-voice-{'a' * 32}.wav"
    nc.add_file(orphan, mtime=uploaded - 49 * HOUR)
    moved = recordings.pop()
    new_path = f"/alice/files/Music/my {moved.rpartition('/')[2]}"
    with nc.lock:  # the user moved one recording
        nc.files[new_path] = nc.files.pop(moved)

    def clean_at(hours: float) -> None:
        world.now = uploaded + hours * HOUR
        world.cleanup.run_now()
        world.until(lambda: not world.cleanup._running, "the cleanup")

    world.now = uploaded + 47 * HOUR
    world.cleanup.start(world.client, nc.url, nc.user_id)
    world.until(lambda: not world.cleanup._running, "the first cleanup")
    assert orphan not in nc.files
    assert recordings < set(nc.files) and new_path in nc.files

    nc.fail_next["/remote.php"] = [500] * 10  # one bad run changes nothing
    clean_at(48.1)
    assert len(world.ledger.entries()) == 2
    nc.fail_next.clear()
    clean_at(48.1)
    assert {file_id for file_id, _, _ in nc.files.values()} == {own}
    assert world.ledger.entries() == [] and nc.trashbin == []  # deleted for good (F2)


def test_a_reused_file_id_never_deletes_something_else(make_world):
    """After a restored backup the server may give the id of a recording to another file."""
    world = make_world(turn_script=[turn(), turn()])
    nc = world.nc
    world.start()
    world.say_something()
    world.say_something()
    world.until_ended()
    with nc.lock:
        first, second = nc.files
        nc.files["/alice/files/Documents/thesis.odt"] = nc.files.pop(first)
        nc.files[f"/alice/files/Music/nc-voice-{'b' * 32}.wav"] = nc.files.pop(second)
        files = dict(nc.files)
    world.now = time.time() + 49 * HOUR
    world.cleanup.start(world.client, nc.url, nc.user_id)
    world.until(lambda: not world.cleanup._running, "the cleanup")
    assert nc.files == files
    assert world.ledger.entries() == []


# ---- wake word, with the complete app ------------------------------------------------
class MemoryKeyring:
    def __init__(self, nc: FakeNextcloud) -> None:
        self._nc = nc

    def lookup(self, _server, _login_name, on_done):
        on_done(self._nc.app_password, None)


@pytest.mark.gtk
@pytest.mark.vosk
@pytest.mark.espeak
def test_wake_word_starts_a_conversation(mics, monkeypatch, tmp_path, vosk_paths):
    """The real app, window, wake-word service and Vosk model; the phrase is spoken twice."""
    from gi.repository import Gio

    from nc_voice import app as app_module
    from nc_voice.settings import SettingsStore
    from nc_voice.wakeword import WakeWordService, model_path

    spoken = tmp_path / "hey.wav"
    subprocess.run(["espeak-ng", "-v", "en-us", "-s", "160", "-w", str(spoken), "hey nextcloud"], check=True)
    wake_microphone = (
        f"filesrc location={tmp_path / 'wake.wav'} ! wavparse ! identity name={MIC_NAME} sync=true"
    )
    # One second of silence, the phrase, then a minute of silence.
    with wave.open(str(spoken)) as w:
        rate, pcm = w.getframerate(), w.readframes(w.getnframes())
    with wave.open(str(tmp_path / "wake.wav"), "wb") as w:
        w.setparams((1, 2, rate, 0, "NONE", ""))
        w.writeframes(bytes(2 * rate) + pcm + bytes(2 * rate * 60))

    config.models_dir().mkdir(parents=True)
    model_path().symlink_to(vosk_paths[1])
    audio = Audio()
    with FakeNextcloud(turn_script=[turn("Hello.")]) as nc:
        nc.speech = (tone(700), "audio/wav")  # the phrases
        SettingsStore().save(Settings(nc.url, nc.login_name, nc.user_id, wake_word_enabled=True))
        monkeypatch.setattr(app_module, "Keyring", lambda: MemoryKeyring(nc))
        monkeypatch.setattr(app_module, "GstAudioBackend", lambda: audio)
        monkeypatch.setattr(app_module, "NCClient",
                            lambda creds, ca_file=None: NCClient(creds, ca_file=ca_file, design=NETWORK))
        monkeypatch.setattr(app_module, "WakeWordService",
                            lambda runner, heard: WakeWordService(runner, heard, source_desc=wake_microphone))
        monkeypatch.setattr(app_module.hotkey, "current", lambda *_args: None)
        app = app_module.NCVoiceApp()
        app.set_application_id(f"{config.APP_ID}.Test{time.monotonic_ns()}")
        app.set_flags(Gio.ApplicationFlags.NON_UNIQUE | Gio.ApplicationFlags.HANDLES_COMMAND_LINE)
        app.register(None)
        controller, wake_word, window = app._controller, app._wake_word, app._window
        observer = RecordingObserver()
        controller.add_observer(observer)
        assert wake_word.status is WakeWordStatus.LOADING and mics.pipelines == []

        def check() -> None:
            microphones = mics.open()
            assert len(microphones) <= 1, "two microphones at once"
            if microphones:
                assert not audio.sound_playing, "microphone open during a sound"
                recording = microphones[0].get_by_name("talk") is not None
                assert controller.state is (ConvState.LISTENING if recording else ConvState.IDLE)
                assert recording == ("(microphone on)" in window.get_title())

        try:
            assert pump(lambda: wake_word.status is WakeWordStatus.LISTENING, check)
            assert pump(lambda: len(World.phrase_files()) == PHRASE_COUNT, check)
            sent_before = [r for r in nc.requests if "/chat/" in r.path or "input-file" in r.path]
            assert sent_before == [] and not window.get_visible()
            assert pump(lambda: controller.active, check), "the phrase was not heard"
            assert observer.args_of("conversation_started") == [(StartSource.WAKE_WORD,)]
            assert window.get_visible()

            assert pump(lambda: controller.state is ConvState.LISTENING and mics.open(), check)
            talk = mics.open()[0].get_by_name("talk")
            end = time.monotonic() + 0.2
            pump(lambda: time.monotonic() > end, check)
            talk.set_property("mute", False)
            assert pump(lambda: (Stage.LISTENING, True) in observer.args_of("stage_changed"), check)
            end = time.monotonic() + 0.3
            pump(lambda: time.monotonic() > end, check)
            talk.set_property("mute", True)
            assert pump(lambda: observer.args_of("conversation_ended"), check)
            assert observer.args_of("assistant_text") == [("Hello.",)]
            assert audio.files[0] in World.phrase_files() and audio.earcons == [Earcon.AWAKE, Earcon.GOODBYE]
            assert observer.args_of("conversation_ended") == [(EndReason.NO_SPEECH, None)]
            assert wake_word.status is WakeWordStatus.PAUSED  # the goodbye sound plays
            assert pump(lambda: wake_word.status is WakeWordStatus.LISTENING, check)
            assert len(nc.sessions) == 1 and len(nc.files) == 1  # only the turn was uploaded

            assert pump(lambda: controller.active, check), "the phrase was not heard the second time"
        finally:
            app._quit()
            window.destroy()
            pump(lambda: not audio.sound_playing and controller._jobs == 0, timeout=5)
        assert mics.open() == []


# ---- secrets ------------------------------------------------------------------------
def test_no_password_reaches_the_disk(make_world, xdg_dirs):
    world = make_world()
    world.start()
    world.say_something()
    world.until(lambda: world.args_of("assistant_text"), "the answer")
    written = [p for directory in xdg_dirs.values() for p in directory.rglob("*") if p.is_file()]
    assert config.ledger_path() in written
    for path in written:
        assert world.nc.app_password.encode() not in path.read_bytes(), path
    assert json.loads(config.ledger_path().read_text())["entries"]
