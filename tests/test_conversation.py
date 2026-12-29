# SPDX-License-Identifier: AGPL-3.0-or-later
"""The transition table of architecture.md section 5 (with F3), scenarios and invariants."""

import random
from pathlib import Path

import pytest

from fakes import make_turn_result
from nc_voice.conversation import Conversation, confirmation_prompt
from nc_voice.types import *  # noqa: F403 - events and effects
from nc_voice.types import ConvState as S

WAV, MP3 = Path("/tmp/u.wav"), Path("/tmp/a.mp3")
ACTION = PendingAction("Create event", None, {}, {})
ERR = AppError(ErrorKind.SERVER, "Server error")
MIC_ERR = AppError(ErrorKind.MIC_UNAVAILABLE, "Microphone not available.")
NOTHING_HEARD = AppError(
    ErrorKind.NOTHING_HEARD, "I did not hear anything. Is the right microphone selected, and is it loud enough?")
SID = 7
AUDIO = make_turn_result(answer_audio_path=MP3)
AUDIO_ACTIONS = make_turn_result(answer_audio_path=MP3, pending_actions=(ACTION,))
QUESTION, ANSWER = AUDIO.user_transcript, AUDIO.answer_text


def end(reason):
    return [StopPlayback(), PlayEarcon(Earcon.GOODBYE), SetStage(Stage.IDLE), ConversationEnded(reason)]


def fail(error):
    return [ShowError(error), PlayEarcon(Earcon.ERROR), SetStage(Stage.ERROR),
            ConversationEnded(EndReason.ERROR, error)]


def listen(tok):
    return [SetStage(Stage.LISTENING), StartRecording(tok)]


def ask(tok, *actions):
    return [SetStage(Stage.CONFIRMING), ShowConfirmation(confirmation_prompt(actions), actions),
            PlayEarcon(Earcon.ATTENTION), StartTimer(TimerKind.CONFIRM_TIMEOUT, 60_000, tok)]


PREPARE = 1  # the token of PrepareConversation; the first recording runs beside it with token 2


# Ways into each situation. Every step uses the machine's current token.
def _with_token(cls, *args):
    return lambda m: cls(m.token, *args)


TO = {
    "idle": [],
    "preparing": [lambda m: Toggle(StartSource.HOTKEY)],
}
TO["unsent"] = [*TO["preparing"], _with_token(RecordingFinished, RecordResult.SPEECH_ENDED, WAV)]
TO["listening"] = [*TO["preparing"], lambda m: PrepareDone(m._prepare_token, SID)]
TO["thinking"] = [*TO["listening"], _with_token(RecordingFinished, RecordResult.SPEECH_ENDED, WAV)]
TO["speaking"] = [*TO["thinking"], _with_token(TurnDone, AUDIO)]
TO["speaking_actions"] = [*TO["thinking"], _with_token(TurnDone, AUDIO_ACTIONS)]
TO["confirming"] = [*TO["thinking"], _with_token(TurnDone, make_turn_result(answer_text="", pending_actions=(ACTION,)))]
TO["thinking_confirm"] = [*TO["confirming"], lambda m: ConfirmChoice(True)]
TO["answered"] = [*TO["thinking"], _with_token(AnswerReceived, QUESTION, ANSWER)]
TO["answered_confirm"] = [*TO["thinking_confirm"], _with_token(AnswerReceived, None, ANSWER)]


def machine_in(situation):
    machine = Conversation()
    for step in TO[situation]:
        event = step(machine)
        assert machine.handle(event) or (isinstance(event, PrepareDone) and machine.session_id == SID)
    return machine


TOKENS = {"idle": 0, "preparing": 2, "unsent": 3, "listening": 2, "thinking": 3, "speaking": 4, "speaking_actions": 4,
          "confirming": 4, "thinking_confirm": 5, "answered": 3, "answered_confirm": 5}
CANCEL = {
    "preparing": [CancelRecording(), CancelNetwork()],
    "unsent": [CancelNetwork()],
    "listening": [CancelRecording()],
    "thinking": [CancelNetwork()],
    "speaking": [],
    "confirming": [CancelTimer(TimerKind.CONFIRM_TIMEOUT), HideConfirmation()],
}
HIDE = CANCEL["confirming"]


def recorded(result, path=None):
    return RecordingFinished(TOKENS["listening"], result, path)


def turn(situation="thinking", **kw):
    return TurnDone(TOKENS[situation], make_turn_result(**kw))


SAID = [ShowUserText(QUESTION), ShowAssistantText(ANSWER)]
SUBMIT = [SayPhrase(Phrase.GOT_IT), SetStage(Stage.THINKING), SubmitTurn(3, SID, WAV),
          StartTimer(TimerKind.LONG_WAIT, 15_000, 3)]

ROWS = {
    "idle-toggle": ("idle", Toggle(StartSource.TRAY), [ConversationStarted(StartSource.TRAY), StopPlayback(),
                    SetStage(Stage.STARTING), PrepareConversation(1), *listen(2)], S.LISTENING, 2),
    "idle-start": ("idle", Start(StartSource.WAKE_WORD), [ConversationStarted(StartSource.WAKE_WORD), StopPlayback(),
                   SetStage(Stage.STARTING), PrepareConversation(1), *listen(2)], S.LISTENING, 2),
    "idle-stop": ("idle", Stop(StopSource.ESCAPE), [StopPlayback()], S.IDLE, 0),  # a phrase after an error
    # The timer is never cancelled: after the turn its token is old.
    **{f"long-wait-{s}": (s, TimerFired(TimerKind.LONG_WAIT, TOKENS[s]), [SayPhrase(Phrase.STILL_WORKING),
                          StartTimer(TimerKind.LONG_WAIT, 15_000, TOKENS[s])], S.THINKING, TOKENS[s])
       for s in ("thinking", "thinking_confirm", "answered", "answered_confirm")},
    "long-wait-too-late": ("speaking", TimerFired(TimerKind.LONG_WAIT, 3), [], S.SPEAKING, 4),
    # The first recording and the preparation run side by side. The later one of the two sends the turn.
    "prepare-done": ("preparing", PrepareDone(PREPARE, SID), [], S.LISTENING, 2),
    "prepare-failed": ("preparing", PrepareFailed(PREPARE, ERR), [CancelRecording(), *fail(ERR)], S.IDLE, 3),
    "speech-ended-first": ("preparing", recorded(RecordResult.SPEECH_ENDED, WAV),
                           [SayPhrase(Phrase.GOT_IT), SetStage(Stage.THINKING),
                            StartTimer(TimerKind.LONG_WAIT, 15_000, 3)], S.THINKING, 3),
    "then-prepare-done": ("unsent", PrepareDone(PREPARE, SID), [SubmitTurn(3, SID, WAV)], S.THINKING, 3),
    "then-prepare-failed": ("unsent", PrepareFailed(PREPARE, ERR), fail(ERR), S.IDLE, 4),
    "long-wait-for-the-session": ("unsent", TimerFired(TimerKind.LONG_WAIT, 3), [SayPhrase(Phrase.STILL_WORKING),
                                  StartTimer(TimerKind.LONG_WAIT, 15_000, 3)], S.THINKING, 3),
    "nothing-heard-while-preparing": ("preparing", recorded(RecordResult.NO_SPEECH),
                                      [CancelNetwork(), *fail(NOTHING_HEARD)], S.IDLE, 3),
    "mic-error-while-preparing": ("preparing", recorded(RecordResult.ERROR), [CancelNetwork(), *fail(MIC_ERR)],
                                  S.IDLE, 3),
    "speech-started": ("listening", SpeechStarted(2), [SetStage(Stage.LISTENING, True)], S.LISTENING, 2),
    "speech-ended": ("listening", recorded(RecordResult.SPEECH_ENDED, WAV), SUBMIT, S.THINKING, 3),
    "max-length": ("listening", recorded(RecordResult.MAX_LENGTH, WAV), SUBMIT, S.THINKING, 3),
    "speech-ended-no-file": ("listening", recorded(RecordResult.SPEECH_ENDED), fail(MIC_ERR), S.IDLE, 3),
    "max-length-no-file": ("listening", recorded(RecordResult.MAX_LENGTH), fail(MIC_ERR), S.IDLE, 3),
    "nothing-heard": ("listening", recorded(RecordResult.NO_SPEECH), fail(NOTHING_HEARD), S.IDLE, 3),
    "mic-error": ("listening", recorded(RecordResult.ERROR), fail(MIC_ERR), S.IDLE, 3),
    "mic-cancelled": ("listening", recorded(RecordResult.CANCELLED), end(EndReason.USER_STOP), S.IDLE, 3),
    "answer-audio": ("thinking", TurnDone(3, AUDIO), [*SAID, SetStage(Stage.SPEAKING), PlayAnswer(4, MP3)],
                     S.SPEAKING, 4),
    "answer-no-transcript": ("thinking", turn(user_transcript=None, answer_audio_path=MP3),
                             [ShowUserText("(voice message)"), ShowAssistantText(ANSWER),
                              SetStage(Stage.SPEAKING), PlayAnswer(4, MP3)], S.SPEAKING, 4),
    "answer-audio-no-text": ("thinking", turn(answer_text="", answer_audio_path=MP3),
                             [ShowUserText(QUESTION), SetStage(Stage.SPEAKING), PlayAnswer(4, MP3)], S.SPEAKING, 4),
    "answer-audio-actions": ("thinking", TurnDone(3, AUDIO_ACTIONS),
                             [*SAID, SetStage(Stage.SPEAKING), PlayAnswer(4, MP3)], S.SPEAKING, 4),
    "answer-actions-only": ("thinking", turn(answer_text="", pending_actions=(ACTION,)),
                            [ShowUserText(QUESTION), *ask(4, ACTION)], S.CONFIRMING, 4),
    "answer-text-actions": ("thinking", turn(pending_actions=(ACTION,)), [*SAID, *ask(4, ACTION)], S.CONFIRMING, 4),
    "answer-empty": ("thinking", turn(answer_text=""),
                     [ShowUserText(QUESTION), ShowAssistantText("The Assistant gave no answer."),
                      PlayEarcon(Earcon.ATTENTION), *listen(4)], S.LISTENING, 4),
    "answer-text-only-F3": ("thinking", turn(), [*SAID, PlayEarcon(Earcon.ATTENTION), *listen(4)], S.LISTENING, 4),
    "confirmed-text-only-F3": ("thinking_confirm", turn("thinking_confirm", user_transcript=None),
                               [ShowAssistantText(ANSWER), PlayEarcon(Earcon.ATTENTION), *listen(6)], S.LISTENING, 6),
    "confirmed-audio": ("thinking_confirm", turn("thinking_confirm", user_transcript=None, answer_audio_path=MP3),
                        [ShowAssistantText(ANSWER), SetStage(Stage.SPEAKING), PlayAnswer(6, MP3)], S.SPEAKING, 6),
    "confirmed-more-actions": ("thinking_confirm", turn("thinking_confirm", answer_text="", pending_actions=(ACTION,)),
                               ask(6, ACTION), S.CONFIRMING, 6),
    # The text comes first and is shown once. The microphone stays closed until TurnDone.
    "text-first": ("thinking", AnswerReceived(3, QUESTION, ANSWER), SAID, S.THINKING, 3),
    "text-first-no-transcript": ("thinking", AnswerReceived(3, None, ANSWER),
                                 [ShowUserText("(voice message)"), ShowAssistantText(ANSWER)], S.THINKING, 3),
    "text-first-confirmed": ("thinking_confirm", AnswerReceived(5, None, ANSWER), [ShowAssistantText(ANSWER)],
                             S.THINKING, 5),
    "then-audio": ("answered", TurnDone(3, AUDIO), [SetStage(Stage.SPEAKING), PlayAnswer(4, MP3)], S.SPEAKING, 4),
    "then-no-audio": ("answered", turn(), [PlayEarcon(Earcon.ATTENTION), *listen(4)], S.LISTENING, 4),
    "then-actions": ("answered", turn(pending_actions=(ACTION,)), ask(4, ACTION), S.CONFIRMING, 4),
    "then-failed": ("answered", TurnFailed(3, ERR), fail(ERR), S.IDLE, 4),
    "then-confirmed-audio": ("answered_confirm", turn("answered_confirm", answer_audio_path=MP3),
                             [SetStage(Stage.SPEAKING), PlayAnswer(6, MP3)], S.SPEAKING, 6),
    **{f"then-stop-{s}": (s, Stop(StopSource.ESCAPE), [CancelNetwork(), *end(EndReason.USER_STOP)],
                          S.IDLE, TOKENS[s] + 1) for s in ("answered", "answered_confirm")},
    "turn-failed": ("thinking", TurnFailed(3, ERR), fail(ERR), S.IDLE, 4),
    "confirm-turn-failed": ("thinking_confirm", TurnFailed(5, ERR), fail(ERR), S.IDLE, 6),
    **{f"played-{r.value}": ("speaking", PlaybackFinished(4, r), listen(5), S.LISTENING, 5)
       for r in (PlaybackResult.EOS, PlaybackResult.STOPPED)},
    **{f"played-{r.value}": ("speaking", PlaybackFinished(4, r),
                             [PlayEarcon(Earcon.ATTENTION), *listen(5)], S.LISTENING, 5)
       for r in (PlaybackResult.ERROR, PlaybackResult.OUTPUT_ERROR)},
    **{f"stop-after-confirm-{type(e).__name__}": (
        "thinking_confirm", e,
        [CancelNetwork(), ShowAssistantText("You already confirmed the action. It may still be carried out."),
         *end(EndReason.USER_STOP)], S.IDLE, 6)
       for e in (Stop(StopSource.ESCAPE), Toggle(StartSource.HOTKEY))},
    **{f"played-{r.value}-actions": ("speaking_actions", PlaybackFinished(4, r), ask(5, ACTION), S.CONFIRMING, 5)
       for r in PlaybackResult},
    "confirm": ("confirming", ConfirmChoice(True),
                [*HIDE, SetStage(Stage.THINKING), SubmitConfirmation(5, SID, True),
                 StartTimer(TimerKind.LONG_WAIT, 15_000, 5)], S.THINKING, 5),
    "confirm-cancel": ("confirming", ConfirmChoice(False), [*HIDE, *end(EndReason.CONFIRM_CANCELLED)], S.IDLE, 5),
    "confirm-timeout": ("confirming", TimerFired(TimerKind.CONFIRM_TIMEOUT, 4),
                        [HideConfirmation(), *end(EndReason.CONFIRM_TIMEOUT)], S.IDLE, 5),
    **{f"stop-{s}-{type(e).__name__}": (s, e, [*cancel, *end(EndReason.USER_STOP)], S.IDLE, TOKENS[s] + 1)
       for s, cancel in CANCEL.items() for e in (Stop(StopSource.ESCAPE), Toggle(StartSource.HOTKEY))},
    **{f"start-while-{s}": (s, Start(StartSource.WAKE_WORD), [], None, TOKENS[s]) for s in CANCEL},
}


@pytest.mark.parametrize("situation, event, effects, state, token", ROWS.values(), ids=ROWS.keys())
def test_transition_table(situation, event, effects, state, token):
    machine = machine_in(situation)
    before = machine.state
    assert machine.token == TOKENS[situation]
    assert machine.handle(event) == effects
    assert machine.state is (state or before)
    assert machine.token == token
    assert machine.active == (machine.state is not S.IDLE)
    if machine.state is S.IDLE:
        assert machine.session_id is None


def token_events(token):
    return [
        SpeechStarted(token),
        *(RecordingFinished(token, r, WAV) for r in RecordResult),
        AnswerReceived(token, QUESTION, ANSWER), TurnDone(token, AUDIO), TurnFailed(token, ERR),
        *(PlaybackFinished(token, r) for r in PlaybackResult),
        *(TimerFired(kind, token) for kind in TimerKind),
    ]


@pytest.mark.parametrize("situation", TO)
def test_stale_tokens_are_ignored_in_every_state(situation):
    machine = machine_in(situation)
    state, session, token = machine.state, machine.session_id, machine.token
    for stale in (token - 1, token + 1):
        for event in token_events(stale):
            assert machine.handle(event) == []
    for stale in (PREPARE + 1, *([] if situation in PREPARING else [PREPARE])):
        for event in (PrepareDone(stale, 99), PrepareFailed(stale, ERR)):
            assert machine.handle(event) == []
    assert (machine.state, machine.session_id, machine.token) == (state, session, token)


PREPARING = ("preparing", "unsent")  # PrepareConversation still runs
EXPECTED_EVENTS = {
    "idle": (),
    "preparing": (SpeechStarted, RecordingFinished),
    "unsent": (AnswerReceived, TurnDone, TurnFailed, TimerKind.LONG_WAIT),
    "listening": (SpeechStarted, RecordingFinished),
    "thinking": (AnswerReceived, TurnDone, TurnFailed, TimerKind.LONG_WAIT),
    "speaking": (PlaybackFinished,),
    "confirming": (TimerKind.CONFIRM_TIMEOUT, ConfirmChoice),
}


@pytest.mark.parametrize("situation", EXPECTED_EVENTS)
def test_unexpected_events_are_ignored_even_with_the_current_token(situation):
    machine = machine_in(situation)
    state = machine.state
    for event in [*token_events(machine.token), ConfirmChoice(True), ConfirmChoice(False)]:
        kind = event.kind if isinstance(event, TimerFired) else type(event)
        if kind not in EXPECTED_EVENTS[situation]:
            assert machine.handle(event) == []
    assert machine.state is state


def test_three_turns_use_one_session_and_then_silence_ends():
    machine = machine_in("listening")
    sessions = []
    for _ in range(3):
        effects = machine.handle(RecordingFinished(machine.token, RecordResult.SPEECH_ENDED, WAV))
        sessions += [e.session_id for e in effects if isinstance(e, SubmitTurn)]
        machine.handle(TurnDone(machine.token, AUDIO))
        assert machine.handle(PlaybackFinished(machine.token, PlaybackResult.EOS)) == listen(machine.token)
    assert sessions == [SID] * 3
    assert machine.handle(RecordingFinished(machine.token, RecordResult.NO_SPEECH, None)) == end(EndReason.NO_SPEECH)


def test_silence_after_a_question_is_a_normal_end_and_counts_per_conversation():
    machine = machine_in("answered")
    machine.handle(TurnDone(machine.token, make_turn_result()))  # text only: the microphone opens again
    assert machine.handle(RecordingFinished(machine.token, RecordResult.NO_SPEECH, None)) == end(EndReason.NO_SPEECH)
    machine.handle(Start(StartSource.WINDOW))
    machine.handle(PrepareDone(machine._prepare_token, SID))
    machine.handle(SpeechStarted(machine.token))  # a noise that was no speech after all
    assert machine.handle(RecordingFinished(machine.token, RecordResult.NO_SPEECH, None)) == fail(NOTHING_HEARD)


def test_new_conversation_does_not_inherit_pending_actions():
    machine = machine_in("speaking_actions")
    machine.handle(Stop(StopSource.ESCAPE))
    for step in TO["speaking"]:
        machine.handle(step(machine))
    assert machine.handle(PlaybackFinished(machine.token, PlaybackResult.EOS)) == listen(machine.token)


def test_voice_turn_after_a_confirmation_shows_the_user_text_again():
    machine = machine_in("thinking_confirm")
    machine.handle(TurnDone(machine.token, make_turn_result()))
    machine.handle(RecordingFinished(machine.token, RecordResult.SPEECH_ENDED, WAV))
    assert ShowUserText(QUESTION) in machine.handle(TurnDone(machine.token, AUDIO))


def test_confirmation_prompt():
    unnamed = PendingAction("  ", None, {}, {})
    braces = PendingAction("Send {x}", None, {}, {})
    assert confirmation_prompt([ACTION, unnamed, braces]) == (
        "The Assistant wants to: Create event; do an action; Send {x}. Confirm?")
    raw = PendingAction("create_public_sharing_link", None, {}, {})
    assert confirmation_prompt([raw]) == "The Assistant wants to: Create public sharing link. Confirm?"


def test_timers_come_from_the_design():
    machine = Conversation(ConversationDesign(confirm_timeout_ms=5, session_title_format=None, long_waits_ms=(7, 10)))
    for step in TO["confirming"][:-1]:
        machine.handle(step(machine))
    effects = machine.handle(TurnDone(machine.token, make_turn_result(pending_actions=(ACTION,))))
    assert StartTimer(TimerKind.CONFIRM_TIMEOUT, 5, machine.token) in effects
    effects = machine.handle(ConfirmChoice(True))
    assert StartTimer(TimerKind.LONG_WAIT, 7, machine.token) in effects
    fired = TimerFired(TimerKind.LONG_WAIT, machine.token)
    assert machine.handle(fired) == [SayPhrase(Phrase.STILL_WORKING), StartTimer(TimerKind.LONG_WAIT, 3, machine.token)]
    assert machine.handle(fired) == [SayPhrase(Phrase.STILL_WORKING)]  # the last one


@pytest.mark.parametrize("seed", range(20))
def test_invariants_hold_for_random_event_sequences(seed):
    rng = random.Random(seed)
    machine = Conversation()
    mic_open = in_conversation = False
    started = ended = prepare = submitted = 0
    for _ in range(1500):
        token = machine.token - (rng.random() < 0.2)
        result = make_turn_result(answer_text=rng.choice(["", "Hi"]), answer_audio_path=rng.choice([None, MP3]),
                                  pending_actions=rng.choice([(), (ACTION,)]))
        event = rng.choice([*token_events(token), PrepareFailed(prepare, ERR), TurnDone(token, result), ConfirmChoice(True), ConfirmChoice(False),
                            Toggle(StartSource.HOTKEY), Start(StartSource.WINDOW), Stop(StopSource.ESCAPE)]
                           if rng.random() < 0.3 else [PrepareDone(prepare, SID), TurnDone(token, result),
                                                       RecordingFinished(token, RecordResult.SPEECH_ENDED, WAV),
                                                       PlaybackFinished(token, PlaybackResult.EOS),
                                                       Start(StartSource.WINDOW), ConfirmChoice(True)])
        if isinstance(event, RecordingFinished) and event.token == machine.token:
            if not mic_open:
                continue  # the audio backend reports only a recording that runs
            mic_open = False
        if isinstance(event, (AnswerReceived, TurnDone, TurnFailed)) and machine.unsent_recording:
            continue  # no turn runs yet
        for effect in machine.handle(event):
            if isinstance(effect, PrepareConversation):
                prepare = effect.token
            elif isinstance(effect, SubmitTurn):
                assert effect.session_id == SID
                submitted += 1
            if isinstance(effect, ConversationStarted):
                assert not in_conversation
                in_conversation, started = True, started + 1
            assert in_conversation or isinstance(effect, StopPlayback)
            if isinstance(effect, StartRecording):
                assert not mic_open
                mic_open = True
            elif isinstance(effect, CancelRecording):
                assert mic_open
                mic_open = False
            elif isinstance(effect, (PlayEarcon, PlayAnswer, SayPhrase)):
                assert not mic_open
            elif isinstance(effect, ConversationEnded):
                in_conversation, ended = False, ended + 1
        assert mic_open == (machine.state is S.LISTENING)
        assert in_conversation == machine.active
    assert started > 5 and submitted > 5
    assert started - ended == machine.active
