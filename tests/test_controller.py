# SPDX-License-Identifier: AGPL-3.0-or-later
"""The controller runs the effects against the shared fakes."""

import logging
import shutil
import stat

import pytest

from fakes import (
    DeferredRunner,
    FakeAssistantBackend,
    FakeAudioBackend,
    FakePhrases,
    FakeScheduler,
    ImmediateRunner,
    RecordingObserver,
    make_server_check,
    make_turn_result,
)
from nc_voice import config
from nc_voice.cleanup import Ledger
from nc_voice.controller import Controller
from nc_voice.types import (
    AuthError,
    ConfirmChoice,
    ConversationObserver,
    ConvState,
    Earcon,
    EndReason,
    ErrorKind,
    NCError,
    NetworkError,
    PendingAction,
    Phrase,
    PlaybackResult,
    RecordResult,
    ServerError,
    ServerPart,
    Stage,
    Start,
    StartSource,
    Stop,
    StopSource,
    TimerKind,
    Toggle,
)

SERVER, USER = "https://nc", "alice"
ACTION = PendingAction("Create event", None, {}, {})
START, ESC = Start(StartSource.WINDOW), Stop(StopSource.ESCAPE)
QUIET_MS = 2000  # longer than every earcon


class CheckedAudio(FakeAudioBackend):
    """Fails the test when the microphone opens during an earcon (F9) or during playback."""

    def __init__(self, scheduler, **kw):
        super().__init__(**kw)
        self.scheduler = scheduler
        self.quiet_at = 0
        self.violations = []
        self.overlaps = []  # a file started during an earcon

    def play_earcon(self, earcon):
        super().play_earcon(earcon)
        length = sum(ms for _, ms in config.EARCONS.sounds[earcon].notes) + config.EARCONS.tail_ms
        self.quiet_at = max(self.quiet_at, self.scheduler.now_ms + length)
        if self.mic_open and not self.defer_cancel:
            self.violations.append(f"{earcon} while the microphone is open")
        if self.playing:
            self.violations.append(f"{earcon} during a playback")

    def play_file(self, path, on_done):
        if self.mic_open:
            self.violations.append(f"{path.name} while the microphone is open")
        if self.scheduler.now_ms < self.quiet_at:
            self.overlaps.append(path.name)
        super().play_file(path, on_done)

    def start_recording(self, *args):
        if self.scheduler.now_ms < self.quiet_at or self.playing:
            self.violations.append(f"microphone opened at {self.scheduler.now_ms} before {self.quiet_at}")
        super().start_recording(*args)


class App:
    """A controller with fakes, logged in as alice."""

    def __init__(self, *, runner=None, backend=None, login=True, phrases=None, **audio):
        self.scheduler = FakeScheduler()
        self.runner = runner or ImmediateRunner()
        self.audio = CheckedAudio(self.scheduler, **audio)
        self.backend = backend or FakeAssistantBackend()
        self.ledger = Ledger()
        self.now = 1_000_000.0
        self.observer = RecordingObserver()
        self.controller = Controller(audio=self.audio, runner=self.runner, scheduler=self.scheduler,
                                     ledger=self.ledger, clock=lambda: self.now, phrases=phrases)
        self.controller.add_observer(self.observer)
        if login:
            self.controller.set_backend(self.backend, server=SERVER, user_id=USER)

    def handle(self, event):
        self.controller.handle(event)

    def quiet(self):
        self.scheduler.advance(QUIET_MS)

    def start(self):
        self.quiet()
        self.handle(START)

    def speak(self):
        self.audio.speech_started()
        self.audio.finish_recording()

    @property
    def state(self):
        return self.controller.state

    @property
    def ended(self):
        return [reason for reason, _ in self.observer.args_of("conversation_ended")]

    @property
    def stages(self):
        return [stage for stage, _ in self.observer.args_of("stage_changed")]

    @staticmethod
    def temp_files():
        return sorted(p.name for d in (config.recordings_dir(), config.answers_dir()) for p in d.iterdir())


@pytest.fixture(autouse=True)
def no_hidden_errors(caplog):
    """The controller logs unexpected errors instead of raising them: make them visible."""
    yield
    errors = [r.getMessage() for r in caplog.get_records("call") if r.levelno >= logging.ERROR]
    assert [message for message in errors if not message.startswith(("Could not", "Observer"))] == []


# --- flow and observer order ------------------------------------------------------------


def test_one_turn_calls_observers_in_order():
    app = App(backend=FakeAssistantBackend(with_audio=True))
    app.start()
    app.speak()
    assert app.state is ConvState.SPEAKING
    app.quiet()
    app.audio.finish_playback()
    app.audio.finish_recording(RecordResult.NO_SPEECH)
    assert app.observer.events == [
        ("conversation_started", (StartSource.WINDOW,)),
        ("stage_changed", (Stage.STARTING, False)),
        ("stage_changed", (Stage.LISTENING, False)),
        ("stage_changed", (Stage.LISTENING, True)),
        ("stage_changed", (Stage.THINKING, False)),
        ("user_text", ("What is on my calendar?",)),
        ("assistant_text", ("You have one meeting.",)),
        ("stage_changed", (Stage.SPEAKING, False)),
        ("stage_changed", (Stage.LISTENING, False)),
        ("stage_changed", (Stage.IDLE, False)),
        ("conversation_ended", (EndReason.NO_SPEECH, None)),
    ]
    assert app.audio.earcons == [Earcon.GOT_IT, Earcon.GOODBYE]
    assert app.backend.calls[1][1].startswith("NC Voice ")
    assert app.audio.violations == []


def test_playback_that_ends_before_the_got_it_sound_waits():
    """An instant answer: even GOT_IT must be over before the microphone opens again."""
    app = App(backend=FakeAssistantBackend(with_audio=True))
    app.start()
    app.speak()
    app.audio.finish_playback()
    assert app.state is ConvState.LISTENING and not app.audio.mic_open
    app.quiet()
    assert app.audio.mic_open and app.audio.violations == []


def test_failing_observer_does_not_stop_the_others(caplog):
    class Broken(ConversationObserver):
        def conversation_started(self, source):
            raise RuntimeError("observer bug")

    app = App()
    app.controller._observers.insert(0, Broken())
    app.start()
    assert app.observer.names()[0] == "conversation_started"
    assert app.audio.mic_open
    assert "observer bug" in caplog.text


# --- the microphone does not wait for the server ------------------------------------------


def test_what_is_said_while_the_session_is_created_is_sent_afterwards():
    app = App(runner=DeferredRunner())
    app.start()
    assert app.audio.mic_open and app.stages == [Stage.STARTING, Stage.LISTENING]
    app.speak()
    assert app.stages[-1] is Stage.THINKING and app.audio.earcons == [Earcon.GOT_IT]
    recording, = app.temp_files()
    assert app.backend.count("run_voice_turn") == 0
    app.runner.run_all()
    turns = [c for c in app.backend.calls if c[0] == "run_voice_turn"]
    assert len(turns) == 1 and recording in str(turns[0])
    assert app.temp_files() == [] and app.observer.args_of("assistant_text") == [("You have one meeting.",)]


@pytest.mark.parametrize("spoken", [False, True])
@pytest.mark.parametrize("end", ["stop", "failed", "logout"])
def test_nothing_is_kept_or_sent_if_the_session_never_comes(spoken, end):
    check = make_server_check(missing=[ServerPart.TEXT_TO_SPEECH])
    app = App(runner=DeferredRunner(), backend=FakeAssistantBackend(server_check=check))
    app.start()
    if spoken:
        app.speak()
    if end == "stop":
        app.handle(ESC)
    elif end == "logout":
        app.controller.set_backend(None)
    if end != "failed":
        assert not app.audio.mic_open and app.temp_files() == []  # at once
    app.runner.run_all()
    assert app.ended == [EndReason.ERROR if end == "failed" else EndReason.USER_STOP]
    assert not app.audio.mic_open and app.temp_files() == [] and app.audio.violations == []
    assert app.backend.count("create_session") == app.backend.count("run_voice_turn") == 0


def test_mute_while_the_session_is_created():
    app = App(runner=DeferredRunner())
    app.start()
    app.controller.set_muted(True)
    assert not app.audio.mic_open and app.stages[-1] is Stage.MUTED
    app.runner.run_all()
    assert not app.audio.mic_open and app.state is ConvState.LISTENING
    app.controller.set_muted(False)
    app.speak()
    app.runner.run_all()
    assert app.backend.count("run_voice_turn") == 1 and app.audio.violations == []


# --- the log ------------------------------------------------------------------------------


def test_the_log_says_when_the_microphone_opened_and_why_it_ended(caplog):
    caplog.set_level(logging.INFO, logger="nc_voice.controller")
    app = App()
    app.start()
    app.handle(ESC)
    caplog.clear()
    app.handle(START)
    app.now += 0.7  # the goodbye sound of the conversation before
    app.quiet()
    app.speak()
    app.quiet()
    assert app.audio.mic_open  # the second turn: not logged again
    app.handle(ESC)
    assert [r.getMessage() for r in caplog.records] == [
        "Conversation started: window", "Opening the microphone 0.7 s after the start", "Conversation ended: user_stop"]


# --- F3 and F9: sounds and the microphone ----------------------------------------------------


def test_text_only_answer_plays_attention_and_listens_after_it():
    app = App()
    app.start()
    app.speak()
    assert app.audio.earcons == [Earcon.GOT_IT, Earcon.ATTENTION]
    assert app.state is ConvState.LISTENING
    # Not listening yet, and not shown as listening either.
    assert not app.audio.mic_open
    assert app.stages[-1] is Stage.THINKING
    app.scheduler.advance(340 + config.EARCON_SETTLE_MS - 1)
    assert not app.audio.mic_open
    app.scheduler.advance(1)
    assert app.audio.mic_open
    assert app.stages[-1] is Stage.LISTENING
    assert app.audio.violations == []


def test_stop_while_waiting_for_the_sound_never_opens_the_microphone():
    app = App()
    app.start()
    app.speak()
    opened = len([c for c in app.audio.calls if c[0] == "start_recording"])
    app.handle(ESC)
    app.quiet()
    assert len([c for c in app.audio.calls if c[0] == "start_recording"]) == opened
    assert app.ended == [EndReason.USER_STOP]


def test_quick_restart_waits_for_the_goodbye_sound():
    app = App()
    app.start()
    app.handle(ESC)
    app.handle(START)
    assert app.state is ConvState.LISTENING and not app.audio.mic_open
    app.quiet()
    assert app.audio.mic_open and app.audio.violations == []


def test_restart_waits_until_the_previous_recorder_has_closed():
    app = App(defer_cancel=True)
    app.start()
    app.handle(ESC)
    app.handle(START)
    app.quiet()
    recordings = [c for c in app.audio.calls if c[0] == "start_recording"]
    assert len(recordings) == 1
    app.audio.finish_cancel()
    recordings = [c for c in app.audio.calls if c[0] == "start_recording"]
    assert len(recordings) == 2
    assert app.audio.mic_open and app.state is ConvState.LISTENING
    assert app.ended == [EndReason.USER_STOP]


def test_when_quiet():
    app, seen = App(), []
    app.controller.when_quiet(lambda: seen.append("now"))
    assert seen == ["now"]
    app.start()
    app.handle(ESC)
    app.controller.when_quiet(lambda: seen.append("later"))
    assert seen == ["now"]
    app.quiet()
    assert seen == ["now", "later"]


def test_synchronous_microphone_error_is_queued_not_nested():
    app = App(fail_mic_synchronously=True)
    depth = []

    class Depth(ConversationObserver):
        def error(self, error):
            depth.append(app.controller._dispatching)

    app.controller.add_observer(Depth())
    app.start()
    assert app.observer.names() == ["conversation_started", "stage_changed", "stage_changed", "error",
                                    "stage_changed", "conversation_ended"]
    assert app.stages == [Stage.STARTING, Stage.LISTENING, Stage.ERROR]
    assert app.observer.args_of("error")[0][0].kind is ErrorKind.MIC_UNAVAILABLE
    assert depth == [True] and app.state is ConvState.IDLE


def test_raising_microphone_ends_with_an_error(monkeypatch):
    app = App()

    def boom(*_):
        raise RuntimeError("no device")

    monkeypatch.setattr(app.audio, "start_recording", boom)
    app.start()
    assert app.ended == [EndReason.ERROR]
    assert app.observer.args_of("error")[0][0].kind is ErrorKind.MIC_UNAVAILABLE


def test_playback_that_cannot_start_continues_listening(monkeypatch):
    app = App(backend=FakeAssistantBackend(with_audio=True))

    def boom(*_):
        raise RuntimeError("no sink")

    monkeypatch.setattr(app.audio, "play_file", boom)
    app.start()
    app.speak()
    app.quiet()
    assert app.audio.mic_open and app.temp_files() == []


# --- temp files ----------------------------------------------------------------------------------


def test_leftover_files_are_deleted_at_construction():
    (config.recordings_dir() / "old.wav").write_bytes(b"x")
    (config.answers_dir() / "old.mp3").write_bytes(b"x")
    App()
    assert App.temp_files() == []


@pytest.mark.parametrize("outcome", [make_turn_result(), NetworkError("offline")])
def test_recording_is_deleted_after_the_turn(outcome):
    app = App(runner=DeferredRunner(), backend=FakeAssistantBackend(voice_turns=[outcome]))
    app.start()
    app.runner.run_all()
    app.speak()
    assert len(app.temp_files()) == 1
    app.runner.run_all()
    assert app.temp_files() == []


def test_answer_is_deleted_after_playback_and_after_stop():
    app = App(backend=FakeAssistantBackend(with_audio=True))
    app.start()
    app.speak()
    assert len(app.temp_files()) == 1
    app.audio.finish_playback()
    assert app.temp_files() == []
    app.quiet()
    app.speak()
    app.handle(ESC)
    assert ("stop_playback",) in app.audio.calls
    assert app.temp_files() == [] and not app.audio.playing


def test_stop_while_thinking_cancels_and_deletes_the_late_answer():
    app = App(runner=DeferredRunner(), backend=FakeAssistantBackend(with_audio=True))
    app.start()
    app.runner.run_all()
    app.speak()
    deliver = app.runner.begin_next()  # the job is done, its result is on the way
    app.handle(ESC)
    assert app.backend.cancel_tokens[0].is_set()
    deliver()
    assert app.temp_files() == []
    assert app.ended == [EndReason.USER_STOP]
    assert app.observer.args_of("assistant_text") == []


def test_recording_of_a_stopped_job_stays_until_the_job_ends():
    app = App(runner=DeferredRunner())
    app.start()
    app.runner.run_all()
    app.speak()
    app.handle(ESC)
    assert len(app.temp_files()) == 1  # the job may be reading it
    app.runner.run_all()  # raises OperationCancelled inside, which is not shown
    assert app.temp_files() == []
    assert app.observer.args_of("error") == []


def test_answer_of_a_running_job_is_not_deleted_under_it():
    app = App(runner=DeferredRunner())
    app.start()
    app.runner.run_all()
    app.speak()
    partial = config.answers_dir() / "partial.mp3"
    partial.write_bytes(b"x")  # the job is downloading
    app.handle(ESC)
    assert partial.exists()
    app.runner.run_all()
    assert app.temp_files() == []


def test_late_result_of_an_old_conversation_does_not_touch_the_new_one():
    app = App(runner=DeferredRunner(), backend=FakeAssistantBackend(with_audio=True))
    app.start()
    app.runner.run_all()
    app.speak()
    deliver_old = app.runner.begin_next()
    app.handle(ESC)
    app.start()
    app.runner.run_all()
    app.speak()
    app.runner.run_next()  # the new answer plays
    playing = app.audio.playing_path
    deliver_old()
    assert app.state is ConvState.SPEAKING
    assert app.audio.playing_path == playing and playing.exists()
    assert app.temp_files() == [playing.name]


def test_recording_finished_after_stop_is_deleted():
    app = App(defer_cancel=True)
    app.start()
    app.handle(ESC)
    app.audio.finish_recording(RecordResult.SPEECH_ENDED)  # the VAD was faster than the cancel
    assert app.temp_files() == []
    assert app.backend.count("run_voice_turn") == 0
    assert app.ended == [EndReason.USER_STOP]


# --- ledger ------------------------------------------------------------------------------------------


def test_upload_is_tracked_even_if_the_turn_fails():
    app = App(backend=FakeAssistantBackend(voice_turns=[ServerError("generate failed")]))
    app.start()
    app.speak()
    assert app.ended == [EndReason.ERROR]
    assert [(e.file_id, e.server, e.user_id) for e in app.ledger.entries()] == [(1000, SERVER, USER)]


def test_failed_upload_is_not_tracked():
    app = App()
    app.backend.fail_upload = NetworkError("offline")
    app.start()
    app.speak()
    assert app.ledger.entries() == []
    assert app.ended == [EndReason.ERROR]


def test_upload_that_finishes_after_logout_belongs_to_the_old_account():
    app = App(runner=DeferredRunner())
    app.start()
    app.runner.run_all()
    app.speak()
    other = FakeAssistantBackend()
    # The upload is running while the user switches accounts: do that from inside the job.
    original = app.backend.run_voice_turn

    def slow_upload(session_id, path, answers, cancel, on_uploaded, on_answer):
        def uploaded(file):
            app.controller.set_backend(other, server="https://other", user_id="bob")
            on_uploaded(file)
        return original(session_id, path, answers, cancel, uploaded)

    app.backend.run_voice_turn = slow_upload
    app.runner.run_next()
    assert [(e.server, e.user_id) for e in app.ledger.entries()] == [(SERVER, USER)]
    assert app.ended == [EndReason.USER_STOP]


def test_unwritable_ledger_does_not_fail_the_turn(monkeypatch, caplog):
    app = App()

    def full(_):
        raise OSError("disk full")

    monkeypatch.setattr(app.ledger, "add", full)
    app.start()
    app.speak()
    assert app.observer.args_of("assistant_text") == [("You have one meeting.",)]
    assert "disk full" in caplog.text


# --- preparing --------------------------------------------------------------------------------------------


def test_not_logged_in():
    app = App(login=False)
    app.start()
    assert app.observer.args_of("error")[0][0].kind is ErrorKind.NOT_LOGGED_IN
    assert not app.audio.mic_open and app.ended == [EndReason.ERROR]


def not_installed():
    exc = NCError("no assistant capability")
    exc.kind = ErrorKind.ASSISTANT_NOT_INSTALLED
    return exc


@pytest.mark.parametrize("check, kind, message", [
    (make_server_check(missing=[ServerPart.TEXT_TO_SPEECH]), ErrorKind.MISSING_PARTS,
     "Text to speech is not set up on your server."),
    (make_server_check(assistant_enabled=False), ErrorKind.ASSISTANT_DISABLED,
     config.ERROR_MESSAGES[ErrorKind.ASSISTANT_DISABLED]),
    (not_installed(), ErrorKind.ASSISTANT_NOT_INSTALLED, "The Assistant app is not installed on your server."),
])
def test_server_that_is_not_ready_closes_the_microphone_and_gets_nothing(check, kind, message):
    app = App(backend=FakeAssistantBackend(server_check=check))
    app.start()
    error = app.observer.args_of("error")[0][0]
    assert (error.kind, error.message) == (kind, message)
    assert not app.audio.mic_open and app.temp_files() == []
    assert app.audio.earcons == [Earcon.ERROR] and app.audio.violations == []
    assert app.backend.count("create_session") == app.backend.count("run_voice_turn") == 0
    app.start()  # a failed check is not cached
    assert app.backend.count("check_server") == 2


def test_server_check_is_cached_for_600_seconds():
    app = App()
    for offset, checks in ((0, 1), (599, 1), (1, 2), (-5000, 3)):  # the last one: clock set back
        app.now += offset
        app.start()
        app.handle(ESC)
        assert app.backend.count("check_server") == checks
    assert app.backend.count("create_session") == 4
    app.controller.invalidate_server_check()
    app.start()
    assert app.backend.count("check_server") == 4


def test_auth_error_checks_the_server_again():
    app = App(backend=FakeAssistantBackend(voice_turns=[AuthError("401")]))
    app.start()
    app.speak()
    assert app.observer.args_of("conversation_ended")[0][1].kind is ErrorKind.AUTH
    app.start()
    assert app.backend.count("check_server") == 2


def test_stop_while_preparing_creates_no_session():
    app = App(runner=DeferredRunner())
    original = app.backend.check_server

    def check_and_stop():
        app.handle(ESC)
        return original()

    app.backend.check_server = check_and_stop
    app.start()
    app.runner.run_all()
    assert app.backend.count("create_session") == 0
    assert app.ended == [EndReason.USER_STOP]
    assert app.observer.args_of("error") == []


def test_check_of_the_old_backend_is_not_cached_for_the_new_one():
    app, other = App(runner=DeferredRunner()), FakeAssistantBackend()
    original = app.backend.check_server

    def check_and_switch():
        app.controller.set_backend(other, server=SERVER, user_id="bob")
        return original()

    app.backend.check_server = check_and_switch
    app.start()
    app.runner.run_all()
    app.start()
    app.runner.run_all()
    assert other.count("check_server") == 1


# --- confirmation --------------------------------------------------------------------------------------------


def confirming_app(**kw):
    app = App(backend=FakeAssistantBackend(
        voice_turns=[make_turn_result(answer_text="", pending_actions=(ACTION,))], **kw))
    app.start()
    app.speak()
    assert app.state is ConvState.CONFIRMING
    app.quiet()
    return app


def test_confirm_sends_one_confirmation_and_keeps_listening():
    app = confirming_app()
    app.handle(ConfirmChoice(True))
    assert app.backend.calls[-1] == ("run_confirmation_turn", 1, True)
    assert app.observer.args_of("confirmation_requested") == [
        ("The Assistant wants to: Create event. Confirm?", (ACTION,))]
    # The ATTENTION sound and the long waits of both turns (one timer per kind), no confirmation timer.
    assert app.scheduler.pending == 2 and TimerKind.CONFIRM_TIMEOUT not in app.controller._timers
    app.scheduler.advance(120_000)
    assert app.audio.mic_open and app.ended == []


@pytest.mark.parametrize("act, reason", [
    (lambda app: app.handle(ConfirmChoice(False)), EndReason.CONFIRM_CANCELLED),
    (lambda app: app.handle(ESC), EndReason.USER_STOP),
    (lambda app: app.scheduler.advance(60_000), EndReason.CONFIRM_TIMEOUT),
])
def test_cancel_esc_and_timeout_end_without_a_request(act, reason):
    app = confirming_app()
    act(app)
    assert app.ended == [reason]
    assert app.backend.count("run_confirmation_turn") == 0
    assert app.observer.names().count("confirmation_hidden") == 1
    app.scheduler.advance(120_000)
    assert app.ended == [reason]


@pytest.mark.parametrize("confirmed", [False, True])
def test_the_text_is_shown_while_the_speech_is_being_made(confirmed):
    done = make_turn_result(answer_text="Done.", user_transcript=None if confirmed else "Do it.")
    first = make_turn_result(answer_text="", pending_actions=(ACTION,))
    app = App(runner=DeferredRunner(), backend=FakeAssistantBackend(
        voice_turns=[first] if confirmed else [done], confirmation_turns=[done]))
    app.start()
    app.runner.run_all()
    app.speak()
    if confirmed:
        app.runner.run_all()
        app.handle(ConfirmChoice(True))
    finish = app.runner.begin_next()
    app.runner.deliver_posts()  # the result waits for the speech
    app.quiet()
    assert app.state is ConvState.THINKING and not app.audio.mic_open
    assert app.observer.args_of("assistant_text") == [("Done.",)]
    app.handle(ESC)
    finish()
    assert app.observer.args_of("assistant_text") == [("Done.",)]  # not "may still be carried out"
    assert app.ended == [EndReason.USER_STOP]


# --- account changes and shutdown ----------------------------------------------------------------------------------


@pytest.mark.parametrize("steps", ["listening", "thinking", "speaking"])
def test_logout_ends_the_conversation(steps):
    app = App(runner=DeferredRunner(), backend=FakeAssistantBackend(with_audio=True))
    app.start()
    app.runner.run_all()
    if steps != "listening":
        app.speak()
    if steps == "speaking":
        app.runner.run_all()
    app.controller.set_backend(None)
    assert app.ended == [EndReason.USER_STOP] and not app.controller.active
    app.runner.run_all()
    assert app.ended == [EndReason.USER_STOP]
    assert not app.audio.mic_open and not app.audio.playing and app.temp_files() == []


def test_new_connection_for_the_same_account_keeps_the_conversation():
    app, renewed = App(), FakeAssistantBackend()
    app.start()
    app.controller.set_backend(renewed, server=SERVER, user_id=USER)
    assert app.controller.active
    app.speak()
    assert renewed.count("run_voice_turn") == 1


def test_shutdown_ends_the_conversation_and_releases_audio():
    app = App()
    app.start()
    app.controller.shutdown()
    assert app.ended == [EndReason.USER_STOP]
    assert app.audio.calls[-1] == ("shutdown",)
    assert not app.audio.mic_open and app.scheduler.pending == 0


def test_shutdown_while_thinking_leaves_no_local_audio():
    """The job may still run when the process ends, so nobody else would delete the files."""
    app = App(runner=DeferredRunner())
    app.start()
    app.runner.run_all()
    app.speak()
    (config.answers_dir() / "partial.mp3").write_bytes(b"x")
    assert len(app.temp_files()) == 2
    app.controller.shutdown()
    assert app.temp_files() == []


@pytest.mark.parametrize("ledger_works", [True, False])
def test_recording_is_deleted_right_after_the_upload(monkeypatch, ledger_works):
    seen = []

    class Backend(FakeAssistantBackend):
        def _finish(self, queue, answer_dir):
            seen.append(App.temp_files())  # the Assistant works for minutes now
            return super()._finish(queue, answer_dir)

    def full(_):
        raise OSError("disk full")

    app = App(backend=Backend())
    if not ledger_works:
        monkeypatch.setattr(app.ledger, "add", full)
    app.start()
    app.speak()
    assert seen == [[]]


def test_removed_cache_folder_is_created_again():
    app = App()
    shutil.rmtree(config.recordings_dir().parent)
    app.start()
    folder = config.user_cache_dir() / "recordings"
    assert folder.is_dir() and stat.S_IMODE(folder.stat().st_mode) == 0o700
    assert stat.S_IMODE(folder.parent.stat().st_mode) == 0o700
    app.speak()
    assert app.observer.args_of("assistant_text") == [("You have one meeting.",)]


def test_stopped_start_does_not_ask_the_server():
    app = App(runner=DeferredRunner())
    app.start()
    app.handle(ESC)
    app.runner.run_all()
    assert app.backend.calls == []


def test_every_conversation_ends_exactly_once_under_fast_toggling():
    app = App(runner=DeferredRunner(), backend=FakeAssistantBackend(with_audio=True), defer_cancel=True)
    for i in range(200):
        app.handle(Toggle(StartSource.HOTKEY))
        if i % 3 == 0 and app.runner.pending:
            app.runner.run_next()
        if i % 4 == 0:
            app.scheduler.advance(700)
        if i % 5 == 0 and app.audio.mic_open:
            app.audio.finish_recording(RecordResult.SPEECH_ENDED if app.controller.active else RecordResult.CANCELLED)
        names = [n for n in app.observer.names() if n.startswith("conversation_")]
        assert names == (["conversation_started", "conversation_ended"] * 200)[:len(names)]
        assert (names[-1] == "conversation_started") == app.controller.active
    if app.controller.active:
        app.handle(ESC)
    if app.audio.mic_open:
        app.audio.finish_cancel()
    app.runner.run_all(limit=500)
    app.quiet()
    assert app.audio.violations == [] and app.temp_files() == []
    assert not app.audio.mic_open


def test_playback_error_continues_listening():
    app = App(backend=FakeAssistantBackend(with_audio=True))
    app.start()
    app.speak()
    app.audio.finish_playback(PlaybackResult.ERROR)
    app.quiet()
    assert app.audio.mic_open
    assert app.audio.earcons == [Earcon.GOT_IT, Earcon.ATTENTION]  # nothing was heard: say so


def test_listening_cue_plays_before_the_microphone_opens():
    app = App()
    app.controller._listening_cue = lambda: True
    app.start()
    assert app.audio.earcons == [Earcon.LISTENING] and not app.audio.mic_open
    app.quiet()
    assert app.audio.mic_open
    app.speak()  # text-only answer
    app.quiet()
    assert app.audio.mic_open
    assert app.audio.earcons == [Earcon.LISTENING, Earcon.GOT_IT, Earcon.ATTENTION, Earcon.LISTENING]
    app.handle(ESC)
    app.start()
    app.handle(ESC)  # during the cue
    app.start()
    app.quiet()
    assert app.audio.earcons.count(Earcon.LISTENING) == 4
    assert app.audio.mic_open and app.audio.violations == []


def wake(app):
    app.quiet()
    app.handle(Start(StartSource.WAKE_WORD))


def test_the_wake_word_gets_a_sound_when_the_user_can_speak():
    runner = DeferredRunner()
    app = App(runner=runner)
    wake(app)
    assert app.audio.earcons == [Earcon.AWAKE] and not app.audio.mic_open
    app.quiet()  # the server has not answered yet, but the user can speak
    assert app.audio.mic_open and app.audio.violations == []
    app.speak()  # text-only answer
    runner.run_all()
    app.quiet()
    app.quiet()
    assert app.audio.mic_open and app.audio.earcons.count(Earcon.AWAKE) == 1  # not at the next turns
    app.handle(ESC)
    app.start()
    runner.run_all()
    assert app.audio.mic_open and app.audio.earcons.count(Earcon.AWAKE) == 1  # not after a click


def test_with_a_screen_reader_the_wake_word_gets_one_sound_not_two():
    app = App()
    app.controller._listening_cue = lambda: True
    wake(app)
    app.quiet()
    assert app.audio.mic_open and app.audio.earcons == [Earcon.AWAKE]
    app.speak()
    app.quiet()
    app.quiet()
    assert app.audio.mic_open and app.audio.earcons[-1] is Earcon.LISTENING


def test_after_the_wake_sound_an_error_when_the_conversation_cannot_start():
    app = App(login=False)
    wake(app)
    app.quiet()
    assert app.audio.earcons == [Earcon.AWAKE, Earcon.ERROR]
    assert not app.audio.mic_open and Stage.LISTENING not in app.stages


def test_stop_during_the_wake_sound():
    app = App()
    wake(app)
    app.handle(ESC)
    app.quiet()
    assert app.audio.earcons == [Earcon.AWAKE, Earcon.GOODBYE] and not app.audio.mic_open
    app.start()  # with a click: no sound left over from the wake word
    assert app.audio.mic_open and app.audio.earcons.count(Earcon.AWAKE) == 1


def test_a_backend_without_its_account_is_refused():
    """Its uploads could not be put into the ledger."""
    app = App(login=False)
    for account in ({}, {"server": SERVER}, {"user_id": USER}):
        with pytest.raises(ValueError):
            app.controller.set_backend(app.backend, **account)
    app.handle(START)
    assert app.observer.args_of("error")[0][0].kind is ErrorKind.NOT_LOGGED_IN


def test_quiet_follows_the_earcons():
    app = App()
    assert app.controller.quiet
    app.start()
    app.handle(ESC)
    assert app.audio.earcons == [Earcon.GOODBYE] and not app.controller.quiet
    app.quiet()
    assert app.controller.quiet


# --- phrases while the user waits (F14 to F16) -------------------------------------------------------


GOT_IT, STILL_WORKING = "got_it.phrase", "still_working.phrase"


class Waiting(App):
    """The user has stopped talking; the server works on the answer (``self.answer()``)."""

    def __init__(self, tmp_path, *turns, confirmed=False, audio=None, **backend):
        self.phrases = FakePhrases(tmp_path)
        if confirmed:
            backend["confirmation_turns"] = turns
            turns = [make_turn_result(answer_text="", pending_actions=(ACTION,))]
        super().__init__(runner=DeferredRunner(), phrases=self.phrases,
                         backend=FakeAssistantBackend(voice_turns=turns, **backend))
        if audio is not None:
            self.audio = self.controller._audio = audio(self.scheduler)
        self.start()
        self.runner.run_all()
        self.speak()
        if confirmed:
            self.audio.finish_playback()
            self.answer()
            self.quiet()
            self.handle(ConfirmChoice(True))

    def answer(self):
        self.runner.run_all()

    @property
    def played(self):
        """File names and earcons, in order."""
        return [call[1].name if call[0] == "play_file" else call[1]
                for call in self.audio.calls if call[0] in ("play_file", "earcon")]

    def check(self):
        assert self.audio.violations == [] and self.audio.overlaps == []


def test_a_phrase_replaces_the_soft_sound_at_once(tmp_path):
    app = Waiting(tmp_path)
    assert app.played == [GOT_IT]
    assert app.audio.playing and app.state is ConvState.THINKING and app.stages[-1] is Stage.THINKING
    assert app.backend.count("run_voice_turn") == 0  # it did not wait for the network
    assert not app.controller.quiet
    app.audio.finish_playback()
    assert app.controller.quiet and app.phrases.discarded == []
    app.check()


def test_without_a_phrase_the_soft_sound_plays_as_before(tmp_path):
    app = App(phrases=FakePhrases(tmp_path))
    app.controller._phrases.files[Phrase.GOT_IT] = None
    app.start()
    app.speak()
    assert app.audio.earcons == [Earcon.GOT_IT, Earcon.ATTENTION]


def test_answer_during_the_phrase_is_shown_at_once_and_spoken_after_it(tmp_path):
    app = Waiting(tmp_path, with_audio=True)
    app.answer()
    assert app.observer.args_of("assistant_text") == [("You have one meeting.",)]
    assert app.state is ConvState.SPEAKING and app.played == [GOT_IT]
    answer = app.temp_files()
    app.audio.finish_playback()
    assert app.played == [GOT_IT, *answer] and app.audio.playing
    app.audio.finish_playback()
    assert app.audio.mic_open and app.temp_files() == []
    app.check()


@pytest.mark.parametrize("turn, sound, listens", [
    (make_turn_result(), Earcon.ATTENTION, True),
    (make_turn_result(answer_text="", pending_actions=(ACTION,)), Earcon.ATTENTION, False),
    (NetworkError("offline"), Earcon.ERROR, False),
])
def test_other_sounds_and_the_microphone_wait_for_the_phrase(tmp_path, turn, sound, listens):
    app = Waiting(tmp_path, turn)
    resumed = []
    app.answer()
    app.controller.when_quiet(lambda: resumed.append(app.scheduler.now_ms))  # the wake word
    app.scheduler.advance(config.PHRASES.max_play_ms - 1)
    assert app.played == [GOT_IT] and not app.audio.mic_open and resumed == []
    app.audio.finish_playback()
    assert app.played == [GOT_IT, sound] and not app.audio.mic_open and resumed == []
    app.quiet()
    assert app.audio.mic_open == listens and len(resumed) == 1
    app.check()


def test_the_choice_made_during_the_phrase_needs_no_attention_sound(tmp_path):
    app = Waiting(tmp_path, make_turn_result(answer_text="", pending_actions=(ACTION,)))
    app.answer()
    app.handle(ConfirmChoice(True))
    app.audio.finish_playback()
    assert app.played == [GOT_IT]


@pytest.mark.parametrize("answered", [False, True])
@pytest.mark.parametrize("event", [ESC, Toggle(StartSource.HOTKEY), Stop(StopSource.SCREEN_LOCK), "logout", "quit"])
def test_stop_silences_the_phrase_at_once(tmp_path, event, answered):
    app = Waiting(tmp_path, with_audio=True)
    if answered:
        app.answer()
    if event == "logout":
        app.controller.set_backend(None)
    elif event == "quit":
        app.controller.shutdown()
    else:
        app.handle(event)
    assert not app.audio.playing and app.ended == [EndReason.USER_STOP]
    assert app.played == [GOT_IT, Earcon.GOODBYE]
    app.answer()
    app.scheduler.advance(60_000)
    assert app.played == [GOT_IT, Earcon.GOODBYE]  # neither the answer nor "still working"
    assert app.temp_files() == [] and not app.audio.mic_open and app.phrases.discarded == []
    app.check()


def test_answer_that_waited_for_the_phrase_is_deleted_at_once(tmp_path):
    app = Waiting(tmp_path, with_audio=True)
    app.answer()
    app.controller._jobs += 1  # a stopped job of an earlier conversation still runs
    app.handle(ESC)
    assert app.temp_files() == []


def test_cancelling_the_action_silences_the_phrase(tmp_path):
    app = Waiting(tmp_path, make_turn_result(answer_text="", pending_actions=(ACTION,)))
    app.answer()
    app.handle(ConfirmChoice(False))
    assert not app.audio.playing and app.played == [GOT_IT, Earcon.GOODBYE]


@pytest.mark.parametrize("event", [ESC, "logout", "quit", START])
def test_stop_silences_the_phrase_after_an_error(tmp_path, event):
    """The conversation is over, but its phrase is still playing and the error sound waits."""
    app = Waiting(tmp_path, NetworkError("offline"))
    app.answer()
    assert app.ended == [EndReason.ERROR] and app.audio.playing
    resumed = []
    app.controller.when_quiet(lambda: resumed.append(True))
    if event == "logout":
        app.controller.set_backend(None)
    elif event == "quit":
        app.controller.shutdown()
    else:
        app.handle(event)
    assert not app.audio.playing and app.played == [GOT_IT]
    assert resumed == [True]  # not forgotten: the wake word would stay off
    app.runner.run_all()
    assert app.audio.mic_open == (event is START)


class HangingAudio(CheckedAudio):
    """The player never reports its end, not even after a stop."""

    def stop_playback(self):
        self.calls.append(("stop_playback",))
        self._on_play_done = self.playing_path = None


@pytest.mark.parametrize("audio", [CheckedAudio, HangingAudio])
@pytest.mark.parametrize("answered", [False, True])
def test_phrase_that_never_ends_does_not_hang_the_conversation(tmp_path, audio, answered):
    app = Waiting(tmp_path, audio=audio)
    if answered:
        app.answer()
    app.scheduler.advance(config.PHRASES.max_play_ms)
    assert not app.audio.playing
    assert app.phrases.discarded == [tmp_path / GOT_IT]  # perhaps the file is damaged
    assert app.phrases.kept == app.phrases.discarded  # perhaps not
    app.answer()
    assert app.played == [GOT_IT, Earcon.ATTENTION]
    app.quiet()
    assert app.audio.mic_open
    app.check()


@pytest.mark.parametrize("result, kept", [(PlaybackResult.ERROR, False), (PlaybackResult.OUTPUT_ERROR, True)])
@pytest.mark.parametrize("answered", [False, True])
def test_damaged_phrase_falls_back_to_the_soft_sound(tmp_path, answered, result, kept):
    app = Waiting(tmp_path)
    if answered:
        app.answer()
    app.audio.finish_playback(result)
    assert app.phrases.discarded == [tmp_path / GOT_IT]
    assert app.phrases.kept == [tmp_path / GOT_IT] * kept
    assert app.played == [GOT_IT, Earcon.ATTENTION if answered else Earcon.GOT_IT]


def test_phrase_that_cannot_start_falls_back_to_the_soft_sound(tmp_path, monkeypatch):
    app = App(phrases=FakePhrases(tmp_path), runner=DeferredRunner())

    def boom(*_):
        raise RuntimeError("no sink")

    monkeypatch.setattr(app.audio, "play_file", boom)
    app.start()
    app.runner.run_all()
    app.speak()
    assert app.audio.earcons == [Earcon.GOT_IT] and app.state is ConvState.THINKING
    assert app.controller._phrases.kept == [tmp_path / GOT_IT]


# --- the long wait ---


@pytest.mark.parametrize("confirmed", [False, True])
def test_long_waits_are_announced_at_15_30_and_60_seconds(tmp_path, confirmed):
    app = Waiting(tmp_path, make_turn_result(), make_turn_result(), confirmed=confirmed)
    if not confirmed:
        app.audio.finish_playback()
    before = len(app.played)
    for count, wait_ms in enumerate((15_000, 15_000, 30_000)):
        app.scheduler.advance(wait_ms - 1)
        assert app.played[before:] == [STILL_WORKING] * count
        app.scheduler.advance(1)
        assert app.played[before:] == [STILL_WORKING] * (count + 1)
        app.audio.finish_playback()
    app.scheduler.advance(300_000)
    assert app.played[before:] == [STILL_WORKING] * 3 and not app.audio.mic_open
    app.answer()
    app.quiet()
    app.speak()  # the next turn counts from its own start
    app.audio.finish_playback()
    app.scheduler.advance(15_000)
    assert app.played[before:] == [STILL_WORKING] * 3 + [Earcon.ATTENTION, GOT_IT, STILL_WORKING]
    app.check()


def test_long_wait_without_its_phrase_is_silent(tmp_path):
    app = Waiting(tmp_path)
    app.audio.finish_playback()
    app.phrases.files[Phrase.STILL_WORKING] = None
    app.scheduler.advance(60_000)
    assert app.played == [GOT_IT]


@pytest.mark.parametrize("answer_first", [False, True])
def test_long_wait_and_answer_at_the_same_moment(tmp_path, answer_first):
    app = Waiting(tmp_path, with_audio=True)
    app.audio.finish_playback()
    deliver = app.runner.begin_next()
    answer = app.temp_files()
    app.scheduler.advance(config.CONVERSATION.long_waits_ms[0] - 1)
    if answer_first:
        deliver()
        app.scheduler.advance(1)
        assert app.played == [GOT_IT, *answer]
    else:
        app.scheduler.advance(1)
        deliver()
        assert app.played == [GOT_IT, STILL_WORKING]
        assert app.observer.args_of("assistant_text") == [("You have one meeting.",)]
        app.audio.finish_playback()
        assert app.played == [GOT_IT, STILL_WORKING, *answer]
    app.audio.finish_playback()
    assert app.audio.mic_open
    app.check()


def test_long_wait_never_interrupts_another_sound(tmp_path):
    app = Waiting(tmp_path)
    app.controller._max_phrase_ms = 60_000
    app.handle(ESC)
    app.quiet()
    app.start()
    app.runner.run_all()
    app.speak()  # a very long phrase
    app.scheduler.advance(config.CONVERSATION.long_waits_ms[0])
    assert app.played == [GOT_IT, Earcon.GOODBYE, GOT_IT]


def test_temporary_audio_is_cleaned_up_without_the_phrases():
    config.ensure_private_dirs(config.phrases_dir())
    phrase = config.phrases_dir() / "phrase"
    phrase.write_bytes(b"x")
    app = App()
    app.start()
    app.speak()
    app.controller.shutdown()
    assert phrase.exists()


# --- mute -----------------------------------------------------------------------------------


def recordings(app):
    return sum(call[0] == "start_recording" for call in app.audio.calls)


@pytest.mark.parametrize("defer", [False, True])
def test_mute_throws_the_recording_away_and_unmute_starts_a_new_one(defer):
    app = App(defer_cancel=defer)
    app.start()
    app.audio.speech_started()
    late_speech = app.audio._on_speech_started
    app.controller.set_muted(True)
    late_speech()
    assert ("cancel_recording",) in app.audio.calls
    assert app.stages[-1] is Stage.MUTED and app.state is ConvState.LISTENING
    app.controller.set_muted(False)
    if defer:  # the microphone is still closing
        assert recordings(app) == 1
        app.audio.finish_cancel()
    assert recordings(app) == 2 and app.stages[-1] is Stage.LISTENING
    app.speak()
    assert app.backend.count("run_voice_turn") == 1 and app.ended == []


def test_mute_during_the_answer_lets_it_finish_and_then_waits():
    app = App(backend=FakeAssistantBackend(with_audio=True))
    app.start()
    app.speak()
    app.quiet()
    app.controller.set_muted(True)
    assert app.audio.playing and app.stages[-1] is Stage.SPEAKING
    app.audio.finish_playback()
    app.quiet()
    assert app.stages[-1] is Stage.MUTED and recordings(app) == 1
    app.controller.set_muted(False)
    assert recordings(app) == 2 and app.stages[-1] is Stage.LISTENING


def test_conversation_started_while_muted_records_nothing():
    app = App()
    app.controller.set_muted(True)
    app.start()
    app.quiet()
    assert app.state is ConvState.LISTENING and app.stages[-1] is Stage.MUTED and recordings(app) == 0
    app.controller.set_muted(False)
    assert app.audio.mic_open


@pytest.mark.parametrize("defer", [False, True])
def test_stop_while_muted_ends_and_nothing_opens_later(defer):
    app = App(defer_cancel=defer)
    app.start()
    app.controller.set_muted(True)
    app.handle(ESC)
    if defer:
        app.audio.finish_cancel()
    assert app.ended == [EndReason.USER_STOP] and app.stages[-1] is Stage.IDLE
    app.quiet()
    app.controller.set_muted(False)
    app.quiet()
    assert recordings(app) == 1 and app.stages[-1] is Stage.IDLE


def test_mute_right_after_a_stop_does_not_bring_the_conversation_back():
    app = App(defer_cancel=True)
    app.start()
    app.handle(ESC)
    app.controller.set_muted(True)
    assert app.stages[-1] is Stage.IDLE
    app.controller.set_muted(False)
    app.audio.finish_cancel()
    app.quiet()
    assert recordings(app) == 1


def test_a_recording_that_ends_while_it_is_muted_is_deleted_not_sent():
    app = App(defer_cancel=True)
    app.start()
    app.controller.set_muted(True)
    app.audio.finish_recording()
    assert app.backend.count("run_voice_turn") == 0 and app.temp_files() == []
    assert app.stages[-1] is Stage.MUTED


def test_unmute_during_a_sound_waits_for_its_end():
    app = App()  # an answer without speech: a sound says that it is there
    app.start()
    app.speak()
    app.controller.set_muted(True)
    app.controller.set_muted(False)
    assert not app.audio.mic_open and Stage.MUTED not in app.stages
    app.quiet()
    assert app.audio.mic_open and app.audio.violations == []


def test_muted_before_the_microphone_opened_the_wake_sound_comes_again_after_unmuting():
    runner = DeferredRunner()
    app = App(runner=runner)
    wake(app)
    app.controller.set_muted(True)
    runner.run_all()
    app.quiet()
    assert not app.audio.mic_open and app.stages[-1] is Stage.MUTED  # the user cannot speak yet
    app.controller.set_muted(False)
    assert app.audio.earcons == [Earcon.AWAKE] * 2
    app.quiet()
    assert app.audio.mic_open
    app.controller.set_muted(True)
    app.controller.set_muted(False)
    app.quiet()
    assert app.audio.mic_open and app.audio.earcons == [Earcon.AWAKE] * 2


def test_unmute_plays_the_listening_sound_again():
    app = App()
    app.controller._listening_cue = lambda: True
    app.start()  # the sound is playing
    app.controller.set_muted(True)
    app.quiet()
    assert app.stages[-1] is Stage.MUTED
    app.controller.set_muted(False)
    assert app.audio.earcons.count(Earcon.LISTENING) == 2 and not app.audio.mic_open
    app.quiet()
    assert app.audio.mic_open
