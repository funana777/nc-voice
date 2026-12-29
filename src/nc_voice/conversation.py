# SPDX-License-Identifier: AGPL-3.0-or-later
"""The conversation as a pure state machine: events in, effects out.

No I/O, no clock, no gi. The transition table is docs/architecture.md section 5,
with final decision F3: an answer that nobody could hear plays ATTENTION before listening.
"""

from __future__ import annotations

from pathlib import Path
from typing import Sequence

from . import config
from .plaintext import action_title
from .types import (
    AnswerReceived,
    AppError,
    CancelNetwork,
    CancelRecording,
    CancelTimer,
    ConfirmChoice,
    ConversationDesign,
    ConversationEnded,
    ConversationStarted,
    ConvState,
    Earcon,
    Effect,
    EndReason,
    ErrorKind,
    Event,
    HideConfirmation,
    PendingAction,
    Phrase,
    PlayAnswer,
    PlaybackFinished,
    PlaybackResult,
    PlayEarcon,
    PrepareConversation,
    PrepareDone,
    PrepareFailed,
    RecordingFinished,
    RecordResult,
    SayPhrase,
    SetStage,
    ShowAssistantText,
    ShowConfirmation,
    ShowError,
    ShowUserText,
    SpeechStarted,
    Stage,
    Start,
    StartRecording,
    StartTimer,
    Stop,
    StopPlayback,
    SubmitConfirmation,
    SubmitTurn,
    TimerFired,
    TimerKind,
    Toggle,
    TurnDone,
    TurnFailed,
    TurnResult,
)

_TOKEN_EVENTS = (
    PrepareDone, PrepareFailed, SpeechStarted, RecordingFinished,
    AnswerReceived, TurnDone, TurnFailed, PlaybackFinished, TimerFired,
)


def confirmation_prompt(actions: Sequence[PendingAction]) -> str:
    """The question shown before the Assistant runs ``actions``."""
    names = (action_title(action.name) for action in actions)
    return config.CONFIRM_PROMPT.format(actions="; ".join(names))


class Conversation:
    """One conversation at a time; returns to IDLE after each."""

    def __init__(self, design: ConversationDesign = config.CONVERSATION) -> None:
        self._design = design
        self._state = ConvState.IDLE
        self._token = 0
        self._session_id: int | None = None  # None: the server is still being prepared
        self._prepare_token: int | None = None  # of the running PrepareConversation
        self._unsent: Path | None = None  # the user has spoken, but there is no session yet
        self._heard = False  # the user has spoken in this conversation
        self._voice_turn = True  # False while a confirmation turn is running
        self._answer_shown = False  # of the running turn: its text came before its speech
        self._long_waits = 0  # of the running turn: how many of long_waits_ms have a timer
        self._pending: tuple[PendingAction, ...] = ()  # shown after the answer was spoken

    @property
    def state(self) -> ConvState:
        return self._state

    @property
    def session_id(self) -> int | None:
        return self._session_id

    @property
    def unsent_recording(self) -> Path | None:
        """A finished recording that a later SubmitTurn will use."""
        return self._unsent

    @property
    def token(self) -> int:
        """Current operation token (starts at 0)."""
        return self._token

    @property
    def active(self) -> bool:
        return self._state is not ConvState.IDLE

    def handle(self, event: Event) -> list[Effect]:
        """Apply one event and return the effects in the order they must run.

        Events that the current state does not expect, and events with a stale
        token, change nothing and return [].
        """
        if isinstance(event, (PrepareDone, PrepareFailed)):  # it runs beside the first recording
            return self._prepared(event) if event.token == self._prepare_token else []
        if isinstance(event, _TOKEN_EVENTS) and event.token != self._token:
            return []
        if self._state is ConvState.IDLE:
            if isinstance(event, (Toggle, Start)):
                return self._start(event)
            # A phrase, and the error sound after it, can outlast the conversation.
            return [StopPlayback()] if isinstance(event, Stop) else []
        if isinstance(event, (Stop, Toggle)):
            return self._stop()
        match self._state, event:
            case ConvState.LISTENING, SpeechStarted():
                return [SetStage(Stage.LISTENING, speech_detected=True)]
            case ConvState.LISTENING, RecordingFinished():
                return self._recording_finished(event.result, event.path)
            case ConvState.THINKING, AnswerReceived():
                return self._show_answer(event.user_transcript, event.answer_text)
            case ConvState.THINKING, TurnDone():
                return self._turn_done(event.result)
            case ConvState.THINKING, TimerFired(kind=TimerKind.LONG_WAIT):
                return [SayPhrase(Phrase.STILL_WORKING), *self._next_long_wait()]
            case ConvState.THINKING, TurnFailed():
                self._next_token()
                return self._fail(event.error)
            case ConvState.SPEAKING, PlaybackFinished():
                if self._pending:
                    return self._ask_confirmation(self._pending)
                if event.result in (PlaybackResult.ERROR, PlaybackResult.OUTPUT_ERROR):  # as F3: nothing was heard
                    return [PlayEarcon(Earcon.ATTENTION), *self._listen()]
                return self._listen()
            case ConvState.CONFIRMING, ConfirmChoice():
                return self._confirm_choice(event.confirm)
            case ConvState.CONFIRMING, TimerFired(kind=TimerKind.CONFIRM_TIMEOUT):
                self._next_token()
                return [HideConfirmation(), *self._end(EndReason.CONFIRM_TIMEOUT)]
        return []

    # --- transitions -------------------------------------------------------

    def _next_token(self) -> int:
        self._token += 1
        return self._token

    def _reset(self) -> None:
        self._state = ConvState.IDLE
        self._session_id = None
        self._pending = ()
        self._unsent = None

    def _cancel_preparation(self) -> list[Effect]:
        running, self._prepare_token = self._prepare_token is not None, None
        return [CancelNetwork()] if running else []

    def _end(self, reason: EndReason) -> list[Effect]:
        self._reset()
        return [*self._cancel_preparation(), StopPlayback(), PlayEarcon(Earcon.GOODBYE), SetStage(Stage.IDLE), ConversationEnded(reason)]

    def _fail(self, error: AppError) -> list[Effect]:
        self._reset()
        return [
            *self._cancel_preparation(),
            ShowError(error),
            PlayEarcon(Earcon.ERROR),
            SetStage(Stage.ERROR),
            ConversationEnded(EndReason.ERROR, error),
        ]

    def _start(self, event: Toggle | Start) -> list[Effect]:
        """Listen at once: people go on talking right after the wake word, and what they say
        while the server is being prepared must not get lost."""
        self._heard = False
        self._prepare_token = self._next_token()
        return [
            ConversationStarted(event.source),
            StopPlayback(),  # the end of the conversation before
            SetStage(Stage.STARTING),  # until the microphone opens
            PrepareConversation(self._prepare_token),
            *self._listen(),
        ]

    def _prepared(self, event: PrepareDone | PrepareFailed) -> list[Effect]:
        self._prepare_token = None
        if isinstance(event, PrepareFailed):
            cancel: list[Effect] = [CancelRecording()] if self._state is ConvState.LISTENING else []
            self._next_token()
            return [*cancel, *self._fail(event.error)]
        self._session_id = event.session_id
        return self._submit_turn()

    def _stop(self) -> list[Effect]:
        cancel: list[Effect] = {
            ConvState.LISTENING: [CancelRecording()],
            ConvState.THINKING: [CancelNetwork()],
            ConvState.SPEAKING: [],
            ConvState.CONFIRMING: [CancelTimer(TimerKind.CONFIRM_TIMEOUT), HideConfirmation()],
        }[self._state]
        if self._state is ConvState.THINKING and not self._voice_turn and not self._answer_shown:
            # The server may already have the confirmation, and it cannot be taken back.
            cancel.append(ShowAssistantText(config.TEXT_CONFIRMED_ACTION))
        elif self._unsent is not None:
            cancel = []  # no turn is running yet, only the preparation: see _end
        self._next_token()
        return [*cancel, *self._end(EndReason.USER_STOP)]

    def _listen(self) -> list[Effect]:
        self._state = ConvState.LISTENING
        self._pending = ()
        return [SetStage(Stage.LISTENING), StartRecording(self._next_token())]

    def _recording_finished(self, result: RecordResult, path: Path | None) -> list[Effect]:
        self._next_token()
        if result is RecordResult.NO_SPEECH:
            if self._heard:
                return self._end(EndReason.NO_SPEECH)  # the user has finished
            return self._fail(AppError(ErrorKind.NOTHING_HEARD, config.ERROR_MESSAGES[ErrorKind.NOTHING_HEARD]))
        if result is RecordResult.CANCELLED:
            return self._end(EndReason.USER_STOP)
        if result is RecordResult.ERROR or path is None:
            kind = ErrorKind.MIC_UNAVAILABLE
            return self._fail(AppError(kind, config.ERROR_MESSAGES[kind]))
        self._state = ConvState.THINKING
        self._heard = True
        self._unsent = path
        self._voice_turn = True
        self._answer_shown = False
        self._long_waits = 0
        return [
            SayPhrase(Phrase.GOT_IT),
            SetStage(Stage.THINKING),
            *self._submit_turn(),
            *self._next_long_wait(),
        ]

    def _submit_turn(self) -> list[Effect]:
        """Once the user has spoken and there is a session: whichever comes last."""
        if self._unsent is None or self._session_id is None:
            return []
        path, self._unsent = self._unsent, None
        return [SubmitTurn(self._token, self._session_id, path)]

    def _show_answer(self, transcript: str | None, text: str) -> list[Effect]:
        """The texts of a turn, once: with AnswerReceived, else with TurnDone."""
        if self._answer_shown:
            return []
        self._answer_shown = True
        effects: list[Effect] = []
        if self._voice_turn:
            effects.append(ShowUserText(transcript or config.TEXT_VOICE_MESSAGE))
        if text:
            effects.append(ShowAssistantText(text))
        return effects

    def _turn_done(self, result: TurnResult) -> list[Effect]:
        effects = self._show_answer(result.user_transcript, result.answer_text)
        if result.answer_audio_path is not None:
            self._state = ConvState.SPEAKING
            self._pending = tuple(result.pending_actions)
            return [
                *effects,
                SetStage(Stage.SPEAKING),
                PlayAnswer(self._next_token(), result.answer_audio_path),
            ]
        if result.pending_actions:
            return [*effects, *self._ask_confirmation(tuple(result.pending_actions))]
        if not result.answer_text:
            effects.append(ShowAssistantText(config.TEXT_EMPTY_ANSWER))
        # F3: nothing is spoken, so a sound says that there is an answer to read.
        return [*effects, PlayEarcon(Earcon.ATTENTION), *self._listen()]

    def _ask_confirmation(self, actions: tuple[PendingAction, ...]) -> list[Effect]:
        self._state = ConvState.CONFIRMING
        self._pending = ()
        token = self._next_token()
        return [
            SetStage(Stage.CONFIRMING),
            ShowConfirmation(confirmation_prompt(actions), actions),
            PlayEarcon(Earcon.ATTENTION),
            StartTimer(TimerKind.CONFIRM_TIMEOUT, self._design.confirm_timeout_ms, token),
        ]

    def _confirm_choice(self, confirm: bool) -> list[Effect]:
        effects: list[Effect] = [CancelTimer(TimerKind.CONFIRM_TIMEOUT), HideConfirmation()]
        token = self._next_token()
        if not confirm:
            return [*effects, *self._end(EndReason.CONFIRM_CANCELLED)]
        assert self._session_id is not None
        self._state = ConvState.THINKING
        self._voice_turn = False
        self._answer_shown = False
        self._long_waits = 0
        return [
            *effects,
            SetStage(Stage.THINKING),
            SubmitConfirmation(token, self._session_id, True),
            *self._next_long_wait(),
        ]

    def _next_long_wait(self) -> list[Effect]:
        """The timer for the next of ``long_waits_ms``, counted from the start of the turn.

        Never cancelled: once the turn is over, its token is old and the event is ignored."""
        waits = (0, *self._design.long_waits_ms)
        if self._long_waits + 1 >= len(waits):
            return []
        self._long_waits += 1
        wait = waits[self._long_waits] - waits[self._long_waits - 1]
        return [StartTimer(TimerKind.LONG_WAIT, wait, self._token)]
