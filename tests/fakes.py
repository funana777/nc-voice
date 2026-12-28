# SPDX-License-Identifier: AGPL-3.0-or-later
"""Shared test doubles for the interfaces in nc_voice.types (no gi, no network)."""

from __future__ import annotations

import time
from collections import deque
from pathlib import Path
from typing import Any, Callable, Iterable

from nc_voice import config
from nc_voice.types import (
    AuthError,
    ConversationObserver,
    DeleteOutcome,
    Earcon,
    NetworkError,
    OperationCancelled,
    Phrase,
    PlaybackResult,
    RecordResult,
    RemoteFile,
    ServerCheck,
    ServerPart,
    TaskFailedError,
    TurnResult,
    UploadedFile,
)


class ImmediateRunner:
    """TaskRunner that runs the job and its callback inside submit()."""

    def __init__(self) -> None:
        self.submitted = 0

    def submit(self, fn: Callable[[], Any], on_done: Callable[[Any], None],
               on_error: Callable[[BaseException], None]) -> None:
        self.submitted += 1
        try:
            result = fn()
        except BaseException as exc:  # noqa: BLE001 - delivered, like worker.Worker
            on_error(exc)
        else:
            on_done(result)

    def post(self, fn: Callable[[], None]) -> None:
        fn()


class DeferredRunner:
    """TaskRunner that queues jobs until run_next() / run_all()."""

    def __init__(self) -> None:
        self.jobs: deque[tuple[Callable, Callable, Callable]] = deque()
        self._posted: deque[Callable[[], None]] = deque()
        self.submitted = 0

    def submit(self, fn: Callable[[], Any], on_done: Callable[[Any], None],
               on_error: Callable[[BaseException], None]) -> None:
        self.submitted += 1
        self.jobs.append((fn, on_done, on_error))

    def post(self, fn: Callable[[], None]) -> None:
        self._posted.append(fn)

    def deliver_posts(self) -> None:
        """Run what jobs have posted. Happens by itself before a result is delivered."""
        while self._posted:
            self._posted.popleft()()

    @property
    def pending(self) -> int:
        return len(self.jobs)

    def run_next(self) -> None:
        """Run the oldest job and deliver its callback."""
        self.begin_next()()

    def begin_next(self) -> Callable[[], None]:
        """Run the oldest job now; return the function that delivers its callback later."""
        fn, on_done, on_error = self.jobs.popleft()
        try:
            result = fn()
        except BaseException as exc:  # noqa: BLE001
            callback, outcome = on_error, exc
        else:
            callback, outcome = on_done, result

        def deliver() -> None:
            self.deliver_posts()
            callback(outcome)

        return deliver

    def run_all(self, limit: int = 100) -> None:
        """Run jobs, including new ones they cause, until none are left."""
        for _ in range(limit):
            if not self.jobs:
                return
            self.run_next()
        raise AssertionError(f"more than {limit} jobs")


class FakeScheduler:
    """Scheduler with a manual clock (``now_ms``)."""

    def __init__(self) -> None:
        self.now_ms = 0
        self._next_handle = 1
        # handle -> (due_ms, interval_ms or None, fn)
        self._timers: dict[int, tuple[int, int | None, Callable[[], None]]] = {}

    def _add(self, delay_ms: int, interval_ms: int | None, fn: Callable[[], None]) -> int:
        handle = self._next_handle
        self._next_handle += 1
        self._timers[handle] = (self.now_ms + delay_ms, interval_ms, fn)
        return handle

    def call_later(self, ms: int, fn: Callable[[], None]) -> int:
        return self._add(ms, None, fn)

    def call_every(self, seconds: int, fn: Callable[[], None]) -> int:
        return self._add(seconds * 1000, seconds * 1000, fn)

    def cancel(self, handle: int) -> None:
        self._timers.pop(handle, None)

    @property
    def pending(self) -> int:
        return len(self._timers)

    def advance(self, ms: int) -> None:
        """Move time forward and run every timer that becomes due, in order."""
        end = self.now_ms + ms
        while True:
            due = [(when, handle) for handle, (when, _, _) in self._timers.items() if when <= end]
            if not due:
                break
            when, handle = min(due)
            _, interval, fn = self._timers[handle]
            self.now_ms = when
            if interval is None:
                del self._timers[handle]
            else:
                self._timers[handle] = (when + interval, interval, fn)
            fn()
        self.now_ms = end


class FakeAudioBackend:
    """AudioBackend that records calls; the test decides when things finish.

    ``calls`` holds tuples: ("start_recording", path), ("cancel_recording",),
    ("play_file", path), ("stop_playback",), ("earcon", Earcon), ("shutdown",).
    ``fail_mic_synchronously``: start_recording reports ERROR before it returns.
    ``defer_cancel``: cancel_recording leaves the microphone open until finish_cancel().
    """

    def __init__(self, *, fail_mic_synchronously: bool = False, defer_cancel: bool = False) -> None:
        self.fail_mic_synchronously = fail_mic_synchronously
        self.defer_cancel = defer_cancel
        self.calls: list[tuple] = []
        self.earcons: list[Earcon] = []
        self.recording_path: Path | None = None
        self.playing_path: Path | None = None
        self._on_speech_started: Callable[[], None] | None = None
        self._on_record_done: Callable[[RecordResult, Path | None], None] | None = None
        self._on_play_done: Callable[[PlaybackResult], None] | None = None

    @property
    def mic_open(self) -> bool:
        return self._on_record_done is not None

    @property
    def playing(self) -> bool:
        return self._on_play_done is not None

    # --- AudioBackend ---
    def start_recording(self, path: Path, on_speech_started: Callable[[], None],
                        on_done: Callable[[RecordResult, Path | None], None]) -> None:
        if self.mic_open:
            raise RuntimeError("already recording")
        self.calls.append(("start_recording", path))
        if self.fail_mic_synchronously:
            on_done(RecordResult.ERROR, None)
            return
        self.recording_path = path
        self._on_speech_started = on_speech_started
        self._on_record_done = on_done

    def cancel_recording(self) -> None:
        self.calls.append(("cancel_recording",))
        if self.mic_open and not self.defer_cancel:
            self.finish_cancel()

    def play_file(self, path: Path, on_done: Callable[[PlaybackResult], None]) -> None:
        if self.playing:
            raise RuntimeError("already playing")
        self.calls.append(("play_file", path))
        self.playing_path = path
        self._on_play_done = on_done

    def stop_playback(self) -> None:
        self.calls.append(("stop_playback",))
        if self.playing:
            self.finish_playback(PlaybackResult.STOPPED)

    def play_earcon(self, earcon: Earcon) -> None:
        self.calls.append(("earcon", earcon))
        self.earcons.append(earcon)

    def shutdown(self) -> None:
        self.calls.append(("shutdown",))

    # --- test control ---
    def speech_started(self) -> None:
        assert self._on_speech_started is not None, "not recording"
        self._on_speech_started()

    def finish_recording(self, result: RecordResult = RecordResult.SPEECH_ENDED,
                         path: Path | None = None) -> None:
        """End the recording. Creates a small file for SPEECH_ENDED / MAX_LENGTH."""
        on_done = self._on_record_done
        assert on_done is not None, "not recording"
        if result in (RecordResult.SPEECH_ENDED, RecordResult.MAX_LENGTH):
            path = path or self.recording_path
            assert path is not None
            path.write_bytes(b"RIFF fake recording")
        else:
            path = None
        self._on_record_done = self._on_speech_started = self.recording_path = None
        on_done(result, path)

    def finish_cancel(self) -> None:
        self.finish_recording(RecordResult.CANCELLED)

    def finish_playback(self, result: PlaybackResult = PlaybackResult.EOS) -> None:
        on_done = self._on_play_done
        assert on_done is not None, "not playing"
        self._on_play_done = self.playing_path = None
        on_done(result)


class FakePhrases:
    """PhraseSource with one file per phrase; ``files[phrase] = None`` takes it away."""

    def __init__(self, folder: Path) -> None:
        self.files: dict[Phrase, Path | None] = {phrase: folder / f"{phrase.value}.phrase" for phrase in Phrase}
        self.discarded: list[Path] = []
        self.kept: list[Path] = []  # discarded, but still used until the next start

    def pick(self, phrase: Phrase) -> Path | None:
        return self.files[phrase]

    def discard(self, path: Path, *, keep: bool = False) -> None:
        self.discarded.append(path)
        if keep:
            self.kept.append(path)


def make_turn_result(**overrides: Any) -> TurnResult:
    """A text-only answer; override any TurnResult field."""
    values: dict[str, Any] = {
        "task_id": 100,
        "human_message_id": 1,
        "assistant_message_id": 2,
        "user_transcript": "What is on my calendar?",
        "answer_text": "You have one meeting.",
        "answer_audio_path": None,
        "answer_mime": None,
        "pending_actions": (),
    }
    values.update(overrides)
    return TurnResult(**values)


def make_server_check(*, missing: Iterable[ServerPart] = (), assistant_enabled: bool = True,
                      checked_at: float | None = None) -> ServerCheck:
    """A ServerCheck; by default everything is available."""
    missing = tuple(missing)
    return ServerCheck(
        checked_at=time.time() if checked_at is None else checked_at,
        assistant_enabled=assistant_enabled,
        available_task_types=frozenset(p.value for p in config.REQUIRED_PARTS if p not in missing),
        missing=missing,
    )


class FakeAssistantBackend:
    """Scripted AssistantBackend.

    ``voice_turns`` / ``confirmation_turns``: queues of TurnResult or Exception. An empty
    queue gives make_turn_result(). ``server_check`` / ``session_error`` may be an Exception.
    ``fail_upload``: raised before on_uploaded. ``with_audio``: when True, a TurnResult
    without audio gets a small answer file in answer_dir. ``speech``: what make_speech
    returns, or an Exception (default: text to speech fails).
    """

    def __init__(self, *, server_check: ServerCheck | Exception | None = None,
                 voice_turns: Iterable[TurnResult | Exception] = (),
                 confirmation_turns: Iterable[TurnResult | Exception] = (),
                 with_audio: bool = False) -> None:
        self.server_check = server_check or make_server_check()
        self.session_error: Exception | None = None
        self.fail_upload: Exception | None = None
        self.voice_turns = deque(voice_turns)
        self.confirmation_turns = deque(confirmation_turns)
        self.with_audio = with_audio
        self.speech: bytes | Exception = TaskFailedError("no speech")
        self.calls: list[tuple] = []
        self.cancel_tokens: list[Any] = []
        self.next_session_id = 1
        self.next_file_id = 1000

    def count(self, name: str) -> int:
        return sum(1 for call in self.calls if call[0] == name)

    def check_server(self) -> ServerCheck:
        self.calls.append(("check_server",))
        if isinstance(self.server_check, Exception):
            raise self.server_check
        return self.server_check

    def create_session(self, title: str | None) -> int:
        self.calls.append(("create_session", title))
        if self.session_error is not None:
            raise self.session_error
        session_id = self.next_session_id
        self.next_session_id += 1
        return session_id

    def make_speech(self, text: str, cancel: Any) -> tuple[bytes, str]:
        self.calls.append(("make_speech", text))
        if isinstance(self.speech, Exception):
            raise self.speech
        return self.speech, "audio/mpeg"

    def run_voice_turn(self, session_id: int, audio_path: Path, answer_dir: Path, cancel: Any,
                       on_uploaded: Callable[[UploadedFile], None], on_answer: Any = None) -> TurnResult:
        self.calls.append(("run_voice_turn", session_id, audio_path))
        self.cancel_tokens.append(cancel)
        if cancel.is_set():
            raise OperationCancelled("cancelled")
        assert audio_path.read_bytes(), "the recording must exist while the turn runs"
        if self.fail_upload is not None:
            raise self.fail_upload
        file_id = self.next_file_id
        self.next_file_id += 1
        on_uploaded(UploadedFile(file_id, f"/alice/files/Assistant/{audio_path.name}", time.time()))
        return self._answer(self._finish(self.voice_turns, answer_dir), on_answer)

    def run_confirmation_turn(self, session_id: int, confirm: bool, answer_dir: Path,
                              cancel: Any, on_answer: Any = None) -> TurnResult:
        self.calls.append(("run_confirmation_turn", session_id, confirm))
        self.cancel_tokens.append(cancel)
        if cancel.is_set():
            raise OperationCancelled("cancelled")
        return self._answer(self._finish(self.confirmation_turns, answer_dir), on_answer)

    @staticmethod
    def _answer(result: TurnResult, on_answer: Any) -> TurnResult:
        if result.answer_text and on_answer is not None:
            on_answer(result.user_transcript, result.answer_text)
        return result

    def _finish(self, queue: deque, answer_dir: Path) -> TurnResult:
        outcome = queue.popleft() if queue else make_turn_result()
        if isinstance(outcome, Exception):
            raise outcome
        if self.with_audio and outcome.answer_audio_path is None:
            path = answer_dir / f"answer-{len(self.calls)}.mp3"
            path.write_bytes(b"fake mp3")
            outcome = make_turn_result(**{**outcome.__dict__, "answer_audio_path": path,
                                          "answer_mime": "audio/mpeg"})
        return outcome


class FakeFileStore:
    """FileStore over ``files``: node path -> (file_id, mtime).

    ``error``: raised by every call. ``path_errors``: node path -> exception for DELETE.
    ``hooks``: node path -> function called while that path is being deleted.
    """

    def __init__(self, files: dict[str, tuple[int, float]] | None = None,
                 folder: str = "/alice/files/Assistant") -> None:
        self.files = dict(files or {})
        self.dirs: dict[str, tuple[int, float]] = {}
        self.folder = folder
        self.error: Exception | None = None
        self.path_errors: dict[str, Exception] = {}
        self.hooks: dict[str, Callable[[], None]] = {}
        self.calls: list[tuple] = []

    def fail_network(self) -> None:
        self.error = NetworkError("offline")

    def fail_auth(self) -> None:
        self.error = AuthError("401", status=401)

    def _call(self, *call: Any) -> None:
        self.calls.append(call)
        if self.error is not None:
            raise self.error

    def delete_node_path(self, file_path: str) -> DeleteOutcome:
        self._call("delete", file_path)
        if file_path in self.hooks:
            self.hooks[file_path]()
        if file_path in self.path_errors:
            raise self.path_errors[file_path]
        deleted = self.files.pop(file_path, None) or self.dirs.pop(file_path, None)
        return DeleteOutcome.DELETED if deleted else DeleteOutcome.GONE

    def find_node(self, file_id: int) -> RemoteFile | None:
        self._call("find", file_id)
        for source, is_dir in ((self.files, False), (self.dirs, True)):
            for path, (fid, mtime) in source.items():
                if fid == file_id:
                    return RemoteFile(fid, path, mtime, is_dir)
        return None

    def assistant_folder_path(self) -> str:
        self._call("assistant_folder_path")
        return self.folder

    def list_folder(self, folder_path: str) -> list[RemoteFile]:
        self._call("list_folder", folder_path)
        found = []
        for source, is_dir in ((self.files, False), (self.dirs, True)):
            for path, (file_id, mtime) in source.items():
                if path.rpartition("/")[0] == folder_path:
                    found.append(RemoteFile(file_id, path, mtime, is_dir))
        return found


class RecordingObserver(ConversationObserver):
    """Keeps every observer call as (method name, args) in ``events``."""

    def __init__(self) -> None:
        self.events: list[tuple[str, tuple]] = []

    def _add(self, name: str, *args: Any) -> None:
        self.events.append((name, args))

    def names(self) -> list[str]:
        return [name for name, _ in self.events]

    def args_of(self, name: str) -> list[tuple]:
        return [args for event, args in self.events if event == name]

    def conversation_started(self, source):
        self._add("conversation_started", source)

    def stage_changed(self, stage, speech_detected):
        self._add("stage_changed", stage, speech_detected)

    def user_text(self, text):
        self._add("user_text", text)

    def assistant_text(self, text):
        self._add("assistant_text", text)

    def confirmation_requested(self, prompt, actions):
        self._add("confirmation_requested", prompt, actions)

    def confirmation_hidden(self):
        self._add("confirmation_hidden")

    def error(self, error):
        self._add("error", error)

    def conversation_ended(self, reason, error):
        self._add("conversation_ended", reason, error)
