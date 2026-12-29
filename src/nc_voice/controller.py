# SPDX-License-Identifier: AGPL-3.0-or-later
"""Runs the effects of the conversation state machine and owns the temp audio files.

No Gtk and no gi: audio, threads and timers are injected. Everything here runs
on the main thread, except the jobs given to the TaskRunner.
"""

from __future__ import annotations

import logging
import threading
import time
from collections import deque
from pathlib import Path
from typing import Callable
from uuid import uuid4

from . import config
from .cleanup import Ledger
from .conversation import Conversation
from .types import (
    AnswerCallback,
    AnswerReceived,
    AssistantBackend,
    AssistantDisabledError,
    AudioBackend,
    AudioFormat,
    CancelNetwork,
    CancelRecording,
    CancelTimer,
    ConversationEnded,
    ConversationObserver,
    ConversationStarted,
    ConvState,
    Earcon,
    EarconDesign,
    Effect,
    ErrorKind,
    Event,
    HideConfirmation,
    LedgerEntry,
    LedgerKind,
    MissingPartsError,
    NetworkDesign,
    NotLoggedInError,
    OperationCancelled,
    Phrase,
    PhraseSource,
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
    Scheduler,
    ServerCheck,
    SetStage,
    ShowAssistantText,
    ShowConfirmation,
    ShowError,
    ShowUserText,
    SpeechStarted,
    Stage,
    StartRecording,
    StartSource,
    StartTimer,
    Stop,
    StopPlayback,
    StopSource,
    SubmitConfirmation,
    SubmitTurn,
    TaskRunner,
    TimerFired,
    TimerKind,
    TurnDone,
    TurnFailed,
    TurnResult,
    UploadedFile,
)

log = logging.getLogger(__name__)

# What the user hears if a phrase is not available. Nothing for the others.
_SOUND_WITHOUT_PHRASE = {Phrase.GOT_IT: Earcon.GOT_IT}


class Controller:
    """Glue between events (UI, audio, network) and the pure state machine."""

    def __init__(
        self,
        *,
        audio: AudioBackend,
        runner: TaskRunner,
        scheduler: Scheduler,
        ledger: Ledger,
        machine: Conversation | None = None,
        recordings_dir: Path | None = None,
        answers_dir: Path | None = None,
        network: NetworkDesign = config.NETWORK,
        recording_format: AudioFormat = config.RECORDING_FORMAT,
        clock: Callable[[], float] = time.time,
        earcons: EarconDesign = config.EARCONS,
        listening_cue: Callable[[], bool] = lambda: False,
        phrases: PhraseSource | None = None,
        max_phrase_ms: int = config.PHRASES.max_play_ms,
    ) -> None:
        """``listening_cue`` says whether a sound tells the user every time that the microphone
        opens: with a screen reader, which cannot say it without being recorded. After the
        wake word a sound always does, once: the user may not be looking at the screen."""
        self._audio = audio
        self._runner = runner
        self._scheduler = scheduler
        self._ledger = ledger
        self._backend: AssistantBackend | None = None  # see set_backend
        self._account: tuple[str, str] | None = None  # server, user id (for the ledger)
        self._machine = machine or Conversation()
        self._recordings_dir = recordings_dir or config.recordings_dir()
        self._answers_dir = answers_dir or config.answers_dir()
        self._network = network
        self._extension = config.AUDIO_FORMAT_FILES[recording_format][0]
        self._clock = clock
        self._earcons = earcons
        self._listening_cue = listening_cue
        self._phrases = phrases
        self._max_phrase_ms = max_phrase_ms
        self._observers: list[ConversationObserver] = []

        self._queue: deque[Event] = deque()
        self._dispatching = False
        self._timers: dict[TimerKind, int] = {}

        # Network jobs. A stopped job keeps running until its next cancel check.
        self._jobs = 0
        self._cancel: threading.Event | None = None  # of the newest job
        self._uploading: set[Path] = set()  # recordings that running jobs still read

        # Server check, shared with worker threads.
        self._check_lock = threading.Lock()
        self._check: tuple[float, ServerCheck] | None = None

        # Phrase. Other sounds wait for its end, but a stop ends it at once.
        self._phrase_timer: int | None = None  # time limit of the phrase that is playing
        self._waiting_sound: PlayAnswer | PlayEarcon | None = None  # only the newest one counts

        # Microphone. It opens only when no sound plays and the previous recorder has closed.
        self._recording: Path | None = None  # from start_recording until its on_done
        self._waiting_token: int | None = None  # StartRecording that cannot run yet
        self._recording_token: int | None = None  # of the recording whose result counts
        self._started_at: float | None = None  # of the conversation, until its microphone first opens
        self._muted = False
        self._cue_played = False  # for the waiting StartRecording
        self._woken = False  # started by the wake word, and the microphone has not opened yet
        self._earcon_timers: set[int] = set()  # one per earcon that is still playing
        self._quiet_callbacks: list[Callable[[], None]] = []

        self._delete_temp_files()  # a crash may have left some

    # --- public API (main thread) --------------------------------------------

    def add_observer(self, observer: ConversationObserver) -> None:
        """Observers are called in the order they were added."""
        self._observers.append(observer)

    def set_backend(self, backend: AssistantBackend | None, *, server: str | None = None,
                    user_id: str | None = None) -> None:
        """Use another connection after login or logout.

        ``server`` and ``user_id`` go with every backend: an upload that is not in the
        ledger of its account would only be found by the folder scan.

        A running conversation is stopped when the account goes away or changes,
        because its chat session belongs to the old account.
        """
        if backend is not None and not (server and user_id):
            raise ValueError("a backend needs its server and user id")
        account = (server, user_id) if backend is not None and server and user_id else None
        if backend is None or account != self._account:
            self.handle(Stop(StopSource.LOGOUT))
        with self._check_lock:
            self._backend = backend
            self._check = None
        self._account = account

    def handle(self, event: Event) -> None:
        """Process one event. Calls from inside an effect are queued, not nested."""
        self._queue.append(event)
        if self._dispatching:
            return
        self._dispatching = True
        try:
            while self._queue:
                self._dispatch(self._queue.popleft())
        finally:
            self._dispatching = False

    @property
    def state(self) -> ConvState:
        return self._machine.state

    @property
    def active(self) -> bool:
        return self._machine.active

    def invalidate_server_check(self) -> None:
        """Check the server parts again before the next conversation."""
        with self._check_lock:
            self._check = None

    @property
    def quiet(self) -> bool:
        """True while no earcon and no phrase is playing."""
        return not self._earcon_timers and self._phrase_timer is None

    def when_quiet(self, fn: Callable[[], None]) -> None:
        """Run ``fn`` once ``quiet`` is true: now, or when the last sound has finished.

        For other microphone users (the wake word), so that they also follow rule F9.
        """
        if self.quiet:
            fn()
        else:
            self._quiet_callbacks.append(fn)

    def set_muted(self, muted: bool) -> None:
        """Close the microphone before this returns, and keep it closed until unmuted.

        A conversation goes on: it waits in Stage.MUTED when it is the user's turn. What
        was being recorded is thrown away. Unmuting starts a new recording."""
        if muted == self._muted:
            return
        self._muted = muted
        self._cue_played = False  # a sound from before the mute announces nothing any more
        if muted and self._recording_token is not None:
            self._wait_for_microphone(self._recording_token)
            self._recording_token = None
            self._audio.cancel_recording()
        self._open_microphone_if_possible()

    def shutdown(self) -> None:
        """End a running conversation, release the audio devices and delete all local audio."""
        self.handle(Stop(StopSource.QUIT))
        for handle in self._earcon_timers:
            self._scheduler.cancel(handle)
        self._earcon_timers.clear()
        self._quiet_callbacks.clear()
        self._audio.shutdown()
        # Also files of jobs that still run: their results do not count any more, and the
        # process may end before they do.
        self._delete_files(self._recordings_dir, set())
        self._delete_files(self._answers_dir, set())

    # --- event loop ------------------------------------------------------------

    def _dispatch(self, event: Event) -> None:
        effects = self._machine.handle(event)
        for effect in effects:
            self._run(effect)
        # Files that nobody took over (the conversation was stopped in the meantime).
        if isinstance(event, RecordingFinished) and event.path not in (None, self._machine.unsent_recording):
            if not any(isinstance(e, SubmitTurn) and e.audio_path == event.path for e in effects):
                self._unlink(event.path)
        elif isinstance(event, TurnDone) and event.result.answer_audio_path is not None:
            path = event.result.answer_audio_path
            if not any(isinstance(e, PlayAnswer) and e.path == path for e in effects):
                self._unlink(path)
        self._after_sound()  # StopPlayback may have ended the last one

    def _run(self, effect: Effect) -> None:
        try:
            self._execute(effect)
        except Exception:
            # The remaining effects must still run: ConversationEnded is one of them.
            log.exception("Effect %s failed", type(effect).__name__)

    def _execute(self, effect: Effect) -> None:
        match effect:
            case PlayAnswer() | PlayEarcon() if self._phrase_timer is not None:
                self._waiting_sound = effect
            case ConversationStarted(source=source):
                log.info("Conversation started: %s", source.value)
                self._started_at = self._clock()
                self._woken = source is StartSource.WAKE_WORD
                self._notify("conversation_started", source)
            case SetStage(stage=Stage.LISTENING, speech_detected=False):
                pass  # shown by _open_microphone: StartRecording follows, but may have to wait
            case SetStage(stage=stage, speech_detected=speech_detected):
                self._notify("stage_changed", stage, speech_detected)
            case PrepareConversation(token=token):
                self._start_prepare(token)
            case StartRecording(token=token):
                self._wait_for_microphone(token)
                self._open_microphone_if_possible()
            case CancelRecording():
                self._waiting_token = self._recording_token = None
                self._audio.cancel_recording()
            case SubmitTurn(token=token, session_id=session_id, audio_path=path):
                self._start_voice_turn(token, session_id, path)
            case SubmitConfirmation(token=token, session_id=session_id, confirm=confirm):
                self._start_confirmation_turn(token, session_id, confirm)
            case PlayAnswer(token=token, path=path):
                self._play_answer(token, path)
            case StopPlayback():
                self._stop_playback()
            case SayPhrase(phrase=phrase):
                self._say_phrase(phrase)
            case CancelNetwork():
                if self._cancel is not None:
                    self._cancel.set()
            case PlayEarcon(earcon=earcon):
                self._play_earcon(earcon)
            case ShowUserText(text=text):
                self._notify("user_text", text)
            case ShowAssistantText(text=text):
                self._notify("assistant_text", text)
            case ShowConfirmation(prompt=prompt, actions=actions):
                self._notify("confirmation_requested", prompt, actions)
            case HideConfirmation():
                self._waiting_sound = None  # it would ask for a choice that is already made
                self._notify("confirmation_hidden")
            case ShowError(error=error):
                log.warning("Conversation error %s: %s", error.kind.value, error.detail or error.message)
                self._notify("error", error)
            case StartTimer(kind=kind, ms=ms, token=token):
                self._start_timer(kind, ms, token)
            case CancelTimer(kind=kind):
                self._cancel_timer(kind)
            case ConversationEnded():
                self._conversation_ended(effect)

    def _notify(self, method: str, *args: object) -> None:
        for observer in self._observers:
            try:
                getattr(observer, method)(*args)
            except Exception:
                log.exception("Observer %s failed in %s", type(observer).__name__, method)

    def _conversation_ended(self, effect: ConversationEnded) -> None:
        log.info("Conversation ended: %s", effect.reason.value)
        for kind in list(self._timers):
            self._cancel_timer(kind)
        self._waiting_token = None
        self._delete_temp_files()
        if effect.error is not None and effect.error.kind is ErrorKind.AUTH:
            self.invalidate_server_check()
        self._notify("conversation_ended", effect.reason, effect.error)

    # --- timers ------------------------------------------------------------------

    def _start_timer(self, kind: TimerKind, ms: int, token: int) -> None:
        self._cancel_timer(kind)

        def fire() -> None:
            self._timers.pop(kind, None)
            self.handle(TimerFired(kind, token))

        self._timers[kind] = self._scheduler.call_later(ms, fire)

    def _cancel_timer(self, kind: TimerKind) -> None:
        handle = self._timers.pop(kind, None)
        if handle is not None:
            self._scheduler.cancel(handle)

    # --- sound and microphone --------------------------------------------------------

    def _play_earcon(self, earcon: Earcon) -> None:
        self._audio.play_earcon(earcon)
        # play_earcon has no "finished" callback, but we know how long the sound is.
        duration = sum(ms for _, ms in self._earcons.sounds[earcon].notes) + self._earcons.tail_ms

        def finished() -> None:
            self._earcon_timers.discard(handle)
            self._after_sound()

        handle = self._scheduler.call_later(duration + config.EARCON_SETTLE_MS, finished)
        self._earcon_timers.add(handle)

    def _after_sound(self) -> None:
        """Go on with everything that waited for silence, if no other sound is playing."""
        if not self.quiet:
            return
        self._open_microphone_if_possible()
        callbacks, self._quiet_callbacks = self._quiet_callbacks, []
        for callback in callbacks:
            self.when_quiet(callback)

    def _say_phrase(self, phrase: Phrase) -> None:
        path = self._phrases.pick(phrase) if self._phrases is not None and self.quiet else None
        sound = _SOUND_WITHOUT_PHRASE.get(phrase)
        if path is None:
            if sound is not None:
                self._play_earcon(sound)
            return

        def ended(result: PlaybackResult) -> None:
            if self._phrase_timer != timer:
                return  # stopped, or reported twice
            self._scheduler.cancel(timer)
            self._phrase_timer = None
            waiting, self._waiting_sound = self._waiting_sound, None
            if result in (PlaybackResult.ERROR, PlaybackResult.OUTPUT_ERROR):
                self._phrases.discard(path, keep=result is PlaybackResult.OUTPUT_ERROR)
                if waiting is None and sound is not None:
                    waiting = PlayEarcon(sound)
            if waiting is not None:
                self._run(waiting)
            self._after_sound()

        def too_long() -> None:
            log.warning("A phrase did not end in time")
            self._phrases.discard(path, keep=True)  # the sound output may be the reason
            self._audio.stop_playback()  # normally calls ended()
            ended(PlaybackResult.STOPPED)

        timer = self._phrase_timer = self._scheduler.call_later(self._max_phrase_ms, too_long)
        try:
            self._audio.play_file(path, ended)
        except Exception:
            log.exception("Could not play a phrase")
            ended(PlaybackResult.OUTPUT_ERROR)

    def _stop_playback(self) -> None:
        if self._phrase_timer is not None:
            self._scheduler.cancel(self._phrase_timer)
            self._phrase_timer = None
        waiting, self._waiting_sound = self._waiting_sound, None
        if isinstance(waiting, PlayAnswer):
            self._unlink(waiting.path)
        self._audio.stop_playback()

    def _wait_for_microphone(self, token: int) -> None:
        self._waiting_token = token
        self._cue_played = False

    def _open_microphone_if_possible(self) -> None:
        if self._waiting_token is None or not self.quiet:
            return
        if self._muted:
            self._notify("stage_changed", Stage.MUTED, False)
            return
        if self._recording is not None:
            return
        if not self._cue_played and (self._woken or self._listening_cue()):
            self._cue_played = True
            # Calls this again when it has finished.
            self._play_earcon(Earcon.AWAKE if self._woken else Earcon.LISTENING)
            return
        self._woken = False
        token, self._waiting_token = self._waiting_token, None
        path = self._recordings_dir / f"{uuid4().hex}.{self._extension}"
        self._recording = path
        self._recording_token = token
        finished = False

        def on_speech() -> None:
            if self._recording_token == token:
                self.handle(SpeechStarted(token))

        def on_done(result: RecordResult, recorded: Path | None) -> None:
            nonlocal finished
            if finished:
                return
            finished = True
            self._recording = None
            if self._recording_token == token:
                self._recording_token = None
                self.handle(RecordingFinished(token, result, recorded))
            elif recorded is not None:  # stopped or muted: nobody wants it any more
                self._unlink(recorded)
            self._open_microphone_if_possible()  # a new conversation may be waiting for this one

        if self._started_at is not None:  # what is said before this is lost
            log.info("Opening the microphone %.1f s after the start", self._clock() - self._started_at)
            self._started_at = None
        self._notify("stage_changed", Stage.LISTENING, False)
        try:
            config.ensure_private_dirs(self._recordings_dir)  # a cleaning tool may have removed the cache
            self._audio.start_recording(path, on_speech, on_done)
        except Exception:
            log.exception("Could not open the microphone")
            on_done(RecordResult.ERROR, None)

    def _play_answer(self, token: int, path: Path) -> None:
        def on_done(result: PlaybackResult) -> None:
            self._unlink(path)
            self.handle(PlaybackFinished(token, result))

        try:
            self._audio.play_file(path, on_done)
        except Exception:
            log.exception("Could not play the answer")
            on_done(PlaybackResult.ERROR)

    # --- network jobs --------------------------------------------------------------------

    def _submit(self, job: Callable[[threading.Event], object], done: Callable[..., Event],
                failed: Callable[..., Event], recording: Path | None = None) -> None:
        """Run ``job(cancel)`` on a worker thread and handle done(result) or failed(app_error)."""
        cancel = threading.Event()
        self._cancel = cancel
        self._jobs += 1
        if recording is not None:
            self._uploading.add(recording)

        def finish(event: Event) -> None:
            self._jobs -= 1
            if self._cancel is cancel:
                self._cancel = None
            if recording is not None:
                self._uploading.discard(recording)
                self._unlink(recording)
            self.handle(event)
            if not self.active:
                self._delete_temp_files()

        self._runner.submit(
            lambda: job(cancel),
            lambda result: finish(done(result)),
            lambda exc: finish(failed(config.make_app_error(exc))),
        )

    def _start_prepare(self, token: int) -> None:
        backend = self._backend
        self._submit(
            lambda cancel: self._prepare(backend, cancel),
            lambda session_id: PrepareDone(token, session_id),
            lambda error: PrepareFailed(token, error),
        )

    def _prepare(self, backend: AssistantBackend | None, cancel: threading.Event) -> int:
        """WORKER THREAD. Check the server parts and create the chat session."""
        if backend is None:
            raise NotLoggedInError("no account")
        if cancel.is_set():
            raise OperationCancelled("stopped before the server check")
        check = self._cached_check(backend)
        if check is None:
            check = backend.check_server()
            if check.ok:
                with self._check_lock:
                    if self._backend is backend:  # not logged out in the meantime
                        self._check = (self._clock(), check)
        if not check.assistant_enabled:
            raise AssistantDisabledError("assistant is disabled for this user")
        if check.missing:
            raise MissingPartsError(check.missing)
        if cancel.is_set():
            raise OperationCancelled("stopped before the session was created")
        return backend.create_session(config.session_title(self._clock()))

    def _cached_check(self, backend: AssistantBackend) -> ServerCheck | None:
        with self._check_lock:
            if self._check is None or self._backend is not backend:
                return None
            checked_at, check = self._check
            age = self._clock() - checked_at
            return check if 0 <= age < self._network.server_check_max_age_s else None

    def _start_voice_turn(self, token: int, session_id: int, path: Path) -> None:
        backend = self._backend
        # Bound now: an upload may finish after a logout and still belongs to this account.
        account = self._account

        def job(cancel: threading.Event) -> TurnResult:
            if backend is None or account is None:
                raise NotLoggedInError("no account")
            return backend.run_voice_turn(session_id, path, self._answers_dir, cancel,
                                          lambda uploaded: self._on_uploaded(account, uploaded, path),
                                          self._answer_callback(token))

        self._submit(job, lambda result: TurnDone(token, result),
                     lambda error: TurnFailed(token, error), recording=path)

    def _start_confirmation_turn(self, token: int, session_id: int, confirm: bool) -> None:
        backend = self._backend

        def job(cancel: threading.Event) -> TurnResult:
            if backend is None:
                raise NotLoggedInError("no account")
            return backend.run_confirmation_turn(session_id, confirm, self._answers_dir, cancel,
                                                 self._answer_callback(token))

        self._submit(job, lambda result: TurnDone(token, result), lambda error: TurnFailed(token, error))

    def _answer_callback(self, token: int) -> AnswerCallback:
        """Called on a WORKER THREAD: shows the text while the turn still waits for the speech."""
        return lambda transcript, text: self._runner.post(
            lambda: self.handle(AnswerReceived(token, transcript, text)))

    def _on_uploaded(self, account: tuple[str, str], uploaded: UploadedFile, recording: Path) -> None:
        """WORKER THREAD. Remember the upload so that it is deleted after 48 h. The local
        file has done its job: the answer can take minutes, so do not wait for that."""
        self._unlink(recording)
        server, user_id = account
        try:
            self._ledger.add(LedgerEntry(LedgerKind.INPUT, uploaded.file_id, uploaded.file_path,
                                         uploaded.uploaded_at, server, user_id))
        except OSError:
            # The turn can go on: the folder scan finds this file.
            log.exception("Could not save upload %d in the list of recordings", uploaded.file_id)

    # --- temp files --------------------------------------------------------------------------

    def _delete_temp_files(self) -> None:
        """Delete local audio that no running operation uses."""
        in_use = self._uploading | {self._recording}
        self._delete_files(self._recordings_dir, in_use)
        if self._jobs == 0:  # a running job may be writing an answer; it is deleted when the job ends
            self._delete_files(self._answers_dir, set())

    def _delete_files(self, directory: Path, in_use: set[Path | None]) -> None:
        try:
            files = [path for path in directory.iterdir() if path.is_file() and path not in in_use]
        except FileNotFoundError:
            return
        for path in files:
            self._unlink(path)

    @staticmethod
    def _unlink(path: Path) -> None:
        try:
            path.unlink(missing_ok=True)
        except OSError as exc:
            log.warning("Could not delete a temporary audio file: %s", exc.strerror)
