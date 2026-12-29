# SPDX-License-Identifier: AGPL-3.0-or-later
"""Shared types for NC Voice.

Every work package codes against these definitions. Rules:

* Standard library only. Never import ``gi``, ``requests`` or any other
  nc_voice module from here, so pure modules (conversation.py, cleanup.py,
  settings.py) and their tests run without GTK or GStreamer.
* Design dataclasses (``VoiceDesign``, ``NetworkDesign`` ...) have NO default
  values on purpose: the one place for values is ``nc_voice.config``.
* Changing this file affects every work package: coordinate first.

See docs/architecture.md for how each type is used.
"""

from __future__ import annotations

import enum
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping, Protocol, TypeVar, Union

T = TypeVar("T")


# ===========================================================================
# Enums
# ===========================================================================


class Stage(enum.Enum):
    """What the window and the tray show. Texts/icons: ``config.STAGES``."""

    IDLE = "idle"
    STARTING = "starting"  # until the microphone opens; the server is prepared beside the first recording
    LISTENING = "listening"  # microphone on
    MUTED = "muted"  # it would listen, but the user muted the microphone
    THINKING = "thinking"  # upload, generate, poll, download
    SPEAKING = "speaking"  # playing the spoken answer, microphone off
    CONFIRMING = "confirming"  # agent waits for Confirm / Cancel
    ERROR = "error"  # conversation ended with an error (shown until next start)


class ConvState(enum.Enum):
    """States of the pure conversation state machine (conversation.py)."""

    IDLE = "idle"
    LISTENING = "listening"
    THINKING = "thinking"
    SPEAKING = "speaking"
    CONFIRMING = "confirming"


class StartSource(enum.Enum):
    HOTKEY = "hotkey"  # nc-voice --toggle (GNOME custom shortcut)
    TRAY = "tray"
    WINDOW = "window"  # "Start" button in the window
    WAKE_WORD = "wake_word"
    COMMAND_LINE = "command_line"


class StopSource(enum.Enum):
    ESCAPE = "escape"  # Esc in the window (also = Cancel while confirming)
    HOTKEY = "hotkey"
    TRAY = "tray"
    WINDOW_BUTTON = "window_button"  # "Stop (Esc)" button
    WINDOW_CLOSE = "window_close"
    QUIT = "quit"
    LOGOUT = "logout"
    SCREEN_LOCK = "screen_lock"


class VadEvent(enum.Enum):
    """Emitted by the level-based VAD (audio.LevelVad.feed)."""

    SPEECH_STARTED = "speech_started"
    SPEECH_ENDED = "speech_ended"
    MAX_LENGTH = "max_length"
    NO_SPEECH = "no_speech"


class RecordResult(enum.Enum):
    """Why a recording ended (Recorder on_done / RecordingFinished)."""

    SPEECH_ENDED = "speech_ended"  # file is valid, submit it
    MAX_LENGTH = "max_length"  # file is valid, submit it
    NO_SPEECH = "no_speech"  # nothing said within no_speech_timeout_ms
    CANCELLED = "cancelled"  # cancel_recording() was called
    ERROR = "error"  # microphone missing / pipeline error


class PlaybackResult(enum.Enum):
    EOS = "eos"
    STOPPED = "stopped"  # stop_playback() was called
    ERROR = "error"  # the file cannot be read or decoded, or has no sound in it
    OUTPUT_ERROR = "output_error"  # the sound output failed; the file may be good


class Earcon(enum.Enum):
    """Short in-app synthesised sounds. Notes: ``config.EARCONS``."""

    GOT_IT = "got_it"  # the moment the user stops talking
    GOODBYE = "goodbye"  # the conversation ends normally
    ATTENTION = "attention"  # the agent waits for Confirm / Cancel
    LISTENING = "listening"  # with a screen reader: the microphone opens now
    AWAKE = "awake"  # after the wake word: the microphone opens now
    ERROR = "error"  # the conversation ends with an error


class Phrase(enum.Enum):
    """Short spoken phrases while the user waits. Texts: ``config.PHRASES``."""

    GOT_IT = "got_it"  # the moment the user stops talking; without it: Earcon.GOT_IT
    STILL_WORKING = "still_working"  # the turn takes long; without it: nothing


class AudioFormat(enum.Enum):
    """Upload format of the user's recording. Default: ``config.RECORDING_FORMAT``."""

    WAV = "wav"  # S16LE mono, what the Assistant web UI sends
    OGG_OPUS = "ogg_opus"
    WEBM_OPUS = "webm_opus"


class EndReason(enum.Enum):
    NO_SPEECH = "no_speech"
    USER_STOP = "user_stop"
    ERROR = "error"
    CONFIRM_CANCELLED = "confirm_cancelled"
    CONFIRM_TIMEOUT = "confirm_timeout"


class ErrorKind(enum.Enum):
    """User-facing texts: ``config.ERROR_MESSAGES`` (except TASK_FAILED,
    which prefers the server's ``userFacingErrorMessage``, and MISSING_PARTS,
    which uses ``config.MISSING_PART_MESSAGES``)."""

    NOT_LOGGED_IN = "not_logged_in"
    AUTH = "auth"  # 401: app password revoked -> log in again
    TLS = "tls"  # certificate not trusted
    NETWORK = "network"  # offline, DNS, connection refused, timeout
    TIMEOUT = "timeout"  # generation did not finish within generation_timeout_s
    ANSWER_LOST = "answer_lost"  # the task finished, but the server never stored its answer
    WRONG_ADDRESS = "wrong_address"  # login: no Nextcloud at the address
    SERVER = "server"  # 5xx or unexpected 4xx
    SERVER_BUSY = "server_busy"  # 400 session_already_thinking
    TASK_FAILED = "task_failed"  # 400 task_failed_or_canceled
    MISSING_PARTS = "missing_parts"  # a required server part is not set up
    ASSISTANT_DISABLED = "assistant_disabled"  # capabilities assistant.enabled == false
    ASSISTANT_NOT_INSTALLED = "assistant_not_installed"  # no assistant capability
    MIC_UNAVAILABLE = "mic_unavailable"
    NOTHING_HEARD = "nothing_heard"  # the microphone works, but the user was never heard
    KEYRING = "keyring"  # could not read/write the GNOME keyring
    PROTOCOL = "protocol"  # response did not have the documented shape
    LOGIN_EXPIRED = "login_expired"  # Login Flow v2 not finished in 20 min
    INTERNAL = "internal"


class ServerPart(enum.Enum):
    """Required server parts. The value is the core task type id that is
    looked up in ``GET /ocs/v2.php/taskprocessing/tasktypes`` -> ocs.data.types
    (api-contract.md section 7.2)."""

    SPEECH_TO_TEXT = "core:audio2text"
    CHAT_MODEL = "core:text2text:chat"
    TEXT_TO_SPEECH = "core:text2speech"
    CONTEXT_AGENT = "core:contextagent:interaction"
    CONTEXT_AGENT_AUDIO = "core:contextagent:audio-interaction"


class TimerKind(enum.Enum):
    CONFIRM_TIMEOUT = "confirm_timeout"
    LONG_WAIT = "long_wait"  # the turn is still THINKING


class DeleteOutcome(enum.Enum):
    DELETED = "deleted"  # 200/204
    GONE = "gone"  # 404: already gone (counts as done)


class LedgerKind(enum.Enum):
    """Only uploads are tracked in v1: spoken answers live in server app data
    and cannot be deleted by a client (architecture.md section 9)."""

    INPUT = "input"


class WakeWordStatus(enum.Enum):
    OFF = "off"  # switch off (default)
    NOT_DOWNLOADED = "not_downloaded"  # the speech engine or the model is missing
    UNSUPPORTED = "unsupported"  # no speech engine for this processor or Python version
    DOWNLOADING = "downloading"
    LOADING = "loading"  # switched on, the model is loading, microphone still off
    LISTENING = "listening"  # microphone on, on-device only
    PAUSED = "paused"  # during a conversation
    ERROR = "error"  # microphone or Vosk error


class TrayState(enum.Enum):
    IDLE = "idle"  # app icon, Status=Active
    WAKE_WORD = "wake_word"  # wake-word icon, Status=Active, mic on locally
    MIC_ON = "mic_on"  # listening icon, Status=NeedsAttention
    BUSY = "busy"  # app icon, Status=Active (thinking / speaking / confirming)
    MUTED = "muted"  # crossed-out microphone, Status=Active, in every stage


# ===========================================================================
# Design value containers (values live in nc_voice.config, nowhere else)
# ===========================================================================


@dataclass(frozen=True)
class VoiceDesign:
    """Recording and voice activity detection. All times in ms, levels in dBFS."""

    level_interval_ms: int
    speech_start_db: float  # onset threshold floor
    speech_keep_db: float  # keep (hysteresis) threshold floor
    noise_margin_db: float  # onset = max(start_db, floor + margin); keep = max(keep_db, floor + margin/2)
    calibration_ms: int  # first N ms only measure the noise floor
    noise_floor_max_db: float  # cap of the measured noise floor
    min_speech_ms: int  # onset must last this long
    end_silence_ms: int  # silence after speech that ends the utterance
    max_utterance_ms: int
    no_speech_timeout_ms: int  # nothing said -> conversation ends
    steady_range_db: float  # levels that stay within this range are a steady sound
    steady_noise_ms: int  # a sound that is steady for this long is noise, however loud
    speech_above_noise_db: float  # a steady sound this far below the speech is background
    sample_rate: int  # recording rate (mono)
    opus_bitrate: int  # only for OGG_OPUS / WEBM_OPUS


@dataclass(frozen=True)
class EarconSpec:
    """Sequence of (frequency_hz, duration_ms). frequency 0 = silence (rest)."""

    notes: tuple[tuple[float, int], ...]
    glide: float = 1.0  # every note ends at this multiple of its frequency


@dataclass(frozen=True)
class EarconDesign:
    sample_rate: int
    volume_dbfs: float
    attack_ms: int
    second_harmonic: float  # relative amplitude of the 2nd harmonic
    tail_ms: int  # silent tail so sinks do not cut the end
    sounds: dict[Earcon, EarconSpec]


@dataclass(frozen=True)
class ConversationDesign:
    confirm_timeout_ms: int  # CONFIRMING without a choice -> end conversation
    session_title_format: str | None  # strftime format; None = let the server title it
    long_waits_ms: tuple[int, ...]  # rising: a turn that is still THINKING then gets Phrase.STILL_WORKING


@dataclass(frozen=True)
class PhraseDesign:
    texts: dict[Phrase, tuple[str, ...]]
    max_play_ms: int  # a phrase that has not ended by then is stopped
    max_age_s: int  # then the server speaks it again: the user may have chosen another voice


@dataclass(frozen=True)
class NetworkDesign:
    user_agent: str  # also the app password name on the server
    connect_timeout_s: float
    read_timeout_s: float
    upload_read_timeout_s: float
    poll_interval_s: float  # check_generation and text to speech
    generation_timeout_s: float  # give up waiting for one turn
    login_poll_interval_s: float
    login_timeout_s: float  # Login Flow v2 token lifetime
    login_network_error_wait_s: float  # wait after a network error while polling
    retry_total: int
    retry_connect: int
    retry_read: int
    retry_status: int
    retry_backoff_factor: float
    retry_status_forcelist: tuple[int, ...]
    retry_methods: tuple[str, ...]  # POST/PUT are never retried
    retry_after_max_s: float  # longest wait for a server's Retry-After (it cannot be cancelled)
    server_check_max_age_s: float  # re-check server parts after this
    undelivered_answer_wait_s: float  # the task is done, but its answer does not arrive
    speech_timeout_s: float  # making an answer audible that came without audio; then only its text
    revoke_timeout_s: float  # logging out does not wait longer for the server


@dataclass(frozen=True)
class RetentionDesign:
    retention_s: int  # 48 h
    cleanup_interval_s: int  # while running
    upload_name_prefix: str  # our uploads: "<server date> <prefix><uuid hex>.<ext>"
    auth_retry_s: int  # next run after a 401: Nextcloud slows down clients with many failed logins


@dataclass(frozen=True)
class Download:
    url: str
    sha256: str
    size: int  # exact, in bytes
    module: str = ""  # for a source archive: the one file in it that is needed


@dataclass(frozen=True)
class WakeWordDesign:
    grammar: tuple[str, ...]  # passed to KaldiRecognizer as JSON list
    phrase: tuple[str, ...]  # tokens that must appear directly after each other
    neighbour_words: tuple[str, ...]  # also known to the second look, so it can hear "not the phrase"
    check_after_chunks: tuple[int, ...]  # second look when a partial result had the phrase this often
    check_window_ms: int  # audio kept in memory for the second look
    max_word_gap_ms: int  # a longer hole before the last word hides another word
    model_name: str
    model: Download
    engine: Mapping[str, tuple[Download, ...]]  # vosk_engine.abi() -> vosk and what it imports
    vosk_version: str  # also pinned in scripts/install-wakeword.sh
    sample_rate: int
    chunk_ms: int  # appsink buffer size fed to Vosk
    cooldown_ms: int  # ignore detections this long after a conversation ended
    mic_retry_s: tuple[int, ...]  # waits after microphone errors; the last one repeats


@dataclass(frozen=True)
class StageInfo:
    title: str  # big label, e.g. "Listening"
    subtitle: str  # small hint, e.g. "Speak now. Press Esc to stop."
    icon_name: str  # symbolic icon for the stage
    mic_on: bool  # red microphone pill


# ===========================================================================
# Account and settings
# ===========================================================================


@dataclass(frozen=True)
class Credentials:
    server: str  # normalised: scheme://host[:port][/path], no trailing slash
    login_name: str  # what was typed in the browser (may be an email)
    app_password: str
    user_id: str  # from GET /ocs/v2.php/cloud/user -> ocs.data.id (WebDAV needs it)

    def __repr__(self) -> str:  # never leak the password into logs/tracebacks
        return (
            f"Credentials(server={self.server!r}, login_name={self.login_name!r}, "
            f"app_password='***', user_id={self.user_id!r})"
        )

    __str__ = __repr__


@dataclass(frozen=True)
class LoginStart:
    login_url: str  # open in the browser
    poll_endpoint: str  # absolute URL, use as given
    poll_token: str

    def __repr__(self) -> str:
        return f"LoginStart(login_url={self.login_url!r}, poll_endpoint={self.poll_endpoint!r}, poll_token='***')"

    __str__ = __repr__


@dataclass(frozen=True)
class LoginResult:
    server: str
    login_name: str
    app_password: str

    def __repr__(self) -> str:
        return f"LoginResult(server={self.server!r}, login_name={self.login_name!r}, app_password='***')"

    __str__ = __repr__


@dataclass(frozen=True)
class Settings:
    """Non-secret settings, stored in config.settings_path() (JSON, mode 0600).
    The app password is NEVER stored here (keyring only)."""

    server: str | None = None
    login_name: str | None = None
    user_id: str | None = None
    ca_file: str | None = None  # optional CA bundle for self-signed servers
    wake_word_enabled: bool = False
    say_phrases: bool = True  # off: the GOT_IT sound instead

    @property
    def has_account(self) -> bool:
        return bool(self.server and self.login_name and self.user_id)


# ===========================================================================
# Nextcloud Assistant data (api.py produces these)
# ===========================================================================


@dataclass(frozen=True)
class UploadedFile:
    file_id: int
    file_path: str  # node path "/<userId>/files/<path>" exactly as returned
    uploaded_at: float  # local time.time() when the upload returned


@dataclass(frozen=True)
class Attachment:
    type: str  # "Audio"
    file_id: int
    ocp_task_id: int | None = None  # set on TTS-after-confirmation attachments


@dataclass(frozen=True)
class PendingAction:
    """One item of sessionAgencyPendingActions (api-contract.md 5.1)."""

    name: str  # as received: a readable title, or a raw tool name (see plaintext.action_title)
    icon: str | None
    args: dict[str, Any]
    raw: dict[str, Any]  # the full object as received


@dataclass(frozen=True)
class ChatMessage:
    id: int
    session_id: int
    role: str  # "human" | "assistant"
    content: str
    timestamp: int
    ocp_task_id: int | None
    attachments: tuple[Attachment, ...] = ()
    # only on the check_generation 200 body; None = nothing pending. Can be STALE
    # (server race, api-contract.md 4.3): TurnResult takes check_session's value.
    pending_actions: tuple[PendingAction, ...] | None = None


@dataclass(frozen=True)
class TurnResult:
    """Outcome of one voice turn or one confirmation turn (api.py)."""

    task_id: int
    human_message_id: int
    assistant_message_id: int
    user_transcript: str | None  # None for confirmation turns or if the fetch failed
    answer_text: str  # may be "" (e.g. agent only asks for confirmation)
    answer_audio_path: Path | None  # downloaded answer, caller deletes it after playback
    answer_mime: str | None
    pending_actions: tuple[PendingAction, ...]  # () = nothing pending


@dataclass(frozen=True)
class ServerCheck:
    checked_at: float
    assistant_enabled: bool
    available_task_types: frozenset[str]
    missing: tuple[ServerPart, ...]  # in ServerPart declaration order

    @property
    def ok(self) -> bool:
        return self.assistant_enabled and not self.missing


@dataclass(frozen=True)
class RemoteFile:
    file_id: int | None
    file_path: str  # node path "/<userId>/files/<path>"
    last_modified: float  # unix seconds, from d:getlastmodified
    is_dir: bool


@dataclass(frozen=True)
class LedgerEntry:
    kind: LedgerKind
    file_id: int
    file_path: str
    created_at: float  # unix seconds
    server: str
    user_id: str


@dataclass
class CleanupReport:
    deleted: int = 0
    gone: int = 0
    kept_for_retry: int = 0  # network errors, retried next run
    orphans_deleted: int = 0  # found by the folder scan, not in the ledger
    aborted_auth: bool = False


# ===========================================================================
# Errors
# ===========================================================================


@dataclass(frozen=True)
class AppError:
    kind: ErrorKind
    message: str  # short, user-facing, already translated/final
    detail: str = ""  # for logs only, never contains secrets
    missing: tuple[ServerPart, ...] = ()  # only for MISSING_PARTS


class NCError(Exception):
    """Base of all errors raised by api.py / account.py / cleanup.py.
    ``kind`` decides the user-facing text (config.ERROR_MESSAGES)."""

    kind: ErrorKind = ErrorKind.SERVER

    def __init__(self, detail: str = "", *, status: int | None = None, code: str | None = None):
        super().__init__(detail)
        self.detail = detail
        self.status = status  # HTTP status if any
        self.code = code  # fixed server error code if any (e.g. "session_already_thinking")


class AuthError(NCError):
    kind = ErrorKind.AUTH


class TLSError(NCError):
    kind = ErrorKind.TLS


class NetworkError(NCError):
    kind = ErrorKind.NETWORK


class ServerError(NCError):
    kind = ErrorKind.SERVER


class WrongAddressError(ServerError):
    kind = ErrorKind.WRONG_ADDRESS


class ServerBusyError(NCError):
    kind = ErrorKind.SERVER_BUSY


class GenerationTimeout(NCError):
    kind = ErrorKind.TIMEOUT


class AnswerLostError(NCError):
    kind = ErrorKind.ANSWER_LOST


class ProtocolError(NCError):
    kind = ErrorKind.PROTOCOL


class TaskFailedError(NCError):
    kind = ErrorKind.TASK_FAILED

    def __init__(self, detail: str = "", *, user_message: str | None = None, task_status: int | None = None, **kw: Any):
        super().__init__(detail, **kw)
        self.user_message = user_message  # server userFacingErrorMessage, may be None
        self.task_status = task_status


class MissingPartsError(NCError):
    kind = ErrorKind.MISSING_PARTS

    def __init__(self, missing: tuple[ServerPart, ...], detail: str = ""):
        super().__init__(detail or ", ".join(p.value for p in missing))
        self.missing = missing


class AssistantDisabledError(NCError):
    kind = ErrorKind.ASSISTANT_DISABLED


class AssistantNotInstalledError(AssistantDisabledError):
    """The server has no ``assistant`` capability (architecture.md F6)."""

    kind = ErrorKind.ASSISTANT_NOT_INSTALLED


class KeyringError(NCError):
    kind = ErrorKind.KEYRING


class NotLoggedInError(NCError):
    kind = ErrorKind.NOT_LOGGED_IN


class LoginExpiredError(NCError):
    kind = ErrorKind.LOGIN_EXPIRED


class LoginCancelledError(NCError):
    """Not shown to the user."""

    kind = ErrorKind.INTERNAL


class OperationCancelled(NCError):
    """Raised by api.py when the cancel event is set between steps. Not shown."""

    kind = ErrorKind.INTERNAL


# ===========================================================================
# Conversation state machine: events in, effects out (conversation.py)
# ===========================================================================
# ``token`` ties an async result to the operation that started it. The state
# machine increments its token whenever it starts a new async operation or
# stops; events whose token differs from the current one are ignored.


# ---- events ---------------------------------------------------------------
@dataclass(frozen=True)
class Toggle:
    """Hotkey / tray / --toggle: start when idle, otherwise stop."""

    source: StartSource


@dataclass(frozen=True)
class Start:
    """Start only (ignored unless IDLE). Used by the wake word and window."""

    source: StartSource


@dataclass(frozen=True)
class Stop:
    """Stop and end, in any state. Esc while CONFIRMING = Cancel."""

    source: StopSource


@dataclass(frozen=True)
class PrepareDone:
    token: int
    session_id: int


@dataclass(frozen=True)
class PrepareFailed:
    token: int
    error: AppError


@dataclass(frozen=True)
class SpeechStarted:
    token: int


@dataclass(frozen=True)
class RecordingFinished:
    token: int
    result: RecordResult
    path: Path | None  # valid file for SPEECH_ENDED / MAX_LENGTH, else None


@dataclass(frozen=True)
class AnswerReceived:
    """The answer text of the running turn, before its speech is there. TurnDone follows."""

    token: int
    user_transcript: str | None
    answer_text: str  # not empty


@dataclass(frozen=True)
class TurnDone:
    token: int
    result: TurnResult


@dataclass(frozen=True)
class TurnFailed:
    token: int
    error: AppError


@dataclass(frozen=True)
class PlaybackFinished:
    token: int
    result: PlaybackResult


@dataclass(frozen=True)
class ConfirmChoice:
    """Confirm button / Enter (True) or Cancel button (False)."""

    confirm: bool


@dataclass(frozen=True)
class TimerFired:
    kind: TimerKind
    token: int


Event = Union[
    Toggle, Start, Stop, PrepareDone, PrepareFailed, SpeechStarted, RecordingFinished,
    AnswerReceived, TurnDone, TurnFailed, PlaybackFinished, ConfirmChoice, TimerFired,
]


# ---- effects --------------------------------------------------------------
@dataclass(frozen=True)
class ConversationStarted:
    """First effect of every conversation (controller pauses the wake word,
    presents the window, notifies observers)."""

    source: StartSource


@dataclass(frozen=True)
class SetStage:
    stage: Stage
    speech_detected: bool = False  # LISTENING only: VAD heard the user


@dataclass(frozen=True)
class PrepareConversation:
    """Check server parts (cached) and create a new chat session."""

    token: int


@dataclass(frozen=True)
class StartRecording:
    token: int


@dataclass(frozen=True)
class CancelRecording:
    pass


@dataclass(frozen=True)
class SubmitTurn:
    token: int
    session_id: int
    audio_path: Path


@dataclass(frozen=True)
class SubmitConfirmation:
    token: int
    session_id: int
    confirm: bool  # v1 only ever sends True (Cancel ends without a request)


@dataclass(frozen=True)
class PlayAnswer:
    token: int
    path: Path


@dataclass(frozen=True)
class StopPlayback:
    """Silence the answer or the phrase now, and drop a sound that waits for the phrase."""


@dataclass(frozen=True)
class CancelNetwork:
    """Set the cancel event of the running network job; its result is dropped."""


@dataclass(frozen=True)
class PlayEarcon:
    earcon: Earcon


@dataclass(frozen=True)
class SayPhrase:
    """Play a phrase from this computer, or what replaces it. PlayAnswer and PlayEarcon
    wait for its end; StopPlayback ends it at once."""

    phrase: Phrase


@dataclass(frozen=True)
class ShowUserText:
    text: str


@dataclass(frozen=True)
class ShowAssistantText:
    text: str


@dataclass(frozen=True)
class ShowConfirmation:
    prompt: str
    actions: tuple[PendingAction, ...]


@dataclass(frozen=True)
class HideConfirmation:
    pass


@dataclass(frozen=True)
class ShowError:
    error: AppError


@dataclass(frozen=True)
class StartTimer:
    kind: TimerKind
    ms: int
    token: int


@dataclass(frozen=True)
class CancelTimer:
    kind: TimerKind


@dataclass(frozen=True)
class ConversationEnded:
    """Last effect of every conversation."""

    reason: EndReason
    error: AppError | None = None


Effect = Union[
    ConversationStarted, SetStage, PrepareConversation, StartRecording, CancelRecording,
    SubmitTurn, SubmitConfirmation, PlayAnswer, StopPlayback, CancelNetwork, PlayEarcon, SayPhrase,
    ShowUserText, ShowAssistantText, ShowConfirmation, HideConfirmation, ShowError,
    StartTimer, CancelTimer, ConversationEnded,
]


# ===========================================================================
# Interfaces between packages (implemented by WP2/WP3/WP4, used by WP1)
# ===========================================================================


class CancelToken(Protocol):
    """threading.Event satisfies this."""

    def is_set(self) -> bool: ...
    def set(self) -> None: ...
    def wait(self, timeout: float | None = None) -> bool:
        """Sleep up to ``timeout`` s; returns True early when set (use between polls)."""


class AudioBackend(Protocol):
    """Implemented by audio.GstAudioBackend (WP3); faked in tests/fakes.py.
    MAIN THREAD ONLY. Callbacks are invoked on the main thread, never
    synchronously re-entrant except where stated."""

    def start_recording(
        self,
        path: Path,
        on_speech_started: Callable[[], None],
        on_done: Callable[[RecordResult, Path | None], None],
    ) -> None:
        """Open the mic and record one utterance into ``path``.
        ``on_done`` fires exactly once, after the mic is released. If the mic
        cannot be opened, ``on_done(RecordResult.ERROR, None)`` may be called
        synchronously from inside start_recording()."""

    def cancel_recording(self) -> None:
        """Close the mic now. on_done(CANCELLED, None) follows. No-op if idle."""

    def play_file(self, path: Path, on_done: Callable[[PlaybackResult], None]) -> None:
        """Play an audio file (any format playbin decodes). on_done exactly once."""

    def stop_playback(self) -> None:
        """Stop now. on_done(STOPPED) follows synchronously. No-op if idle."""

    def play_earcon(self, earcon: Earcon) -> None:
        """Fire and forget. Must not block. Never records (mic is closed)."""

    def shutdown(self) -> None:
        """Release everything (app quit)."""


AnswerCallback = Callable[[Union[str, None], str], None]  # user transcript, answer text


class AssistantBackend(Protocol):
    """Implemented by api.NCClient (WP2). BLOCKING: call from worker threads only."""

    def check_server(self) -> ServerCheck: ...

    def create_session(self, title: str | None) -> int: ...

    def run_voice_turn(
        self,
        session_id: int,
        audio_path: Path,
        answer_dir: Path,
        cancel: CancelToken,
        on_uploaded: Callable[[UploadedFile], None],
        on_answer: AnswerCallback | None = None,
    ) -> TurnResult:
        """Upload, add message, generate, poll, fetch transcript, download audio.
        ``on_uploaded`` is called from the worker thread right after the upload
        succeeded (so the file is tracked for cleanup even if later steps fail).
        ``on_answer`` is called from the worker thread as soon as there is an answer text,
        because its speech can take much longer.
        Raises NCError subclasses; OperationCancelled when ``cancel`` is set."""

    def run_confirmation_turn(
        self,
        session_id: int,
        confirm: bool,
        answer_dir: Path,
        cancel: CancelToken,
        on_answer: AnswerCallback | None = None,
    ) -> TurnResult: ...


class PhraseSource(Protocol):
    """Implemented by phrases.PhraseCache. MAIN THREAD ONLY, never asks the server."""

    def pick(self, phrase: Phrase) -> Path | None:
        """The sound file to play now, or None if there is none."""

    def discard(self, path: Path, *, keep: bool = False) -> None:
        """The file could not be played. ``keep``: perhaps not because of the file."""


class SpeechMaker(Protocol):
    """Implemented by api.NCClient (WP2). BLOCKING: worker threads only."""

    def make_speech(self, text: str, cancel: CancelToken) -> tuple[bytes, str]:
        """Let the server speak ``text``: (audio, content type). Raises NCError subclasses."""


class FileStore(Protocol):
    """Implemented by api.NCClient (WP2), used by cleanup.py (WP1).
    BLOCKING: worker threads only."""

    def delete_node_path(self, file_path: str) -> DeleteOutcome:
        """WebDAV DELETE of '/<uid>/files/<path>'. 404 -> GONE.
        Raises AuthError / NetworkError / ServerError."""

    def find_node(self, file_id: int) -> RemoteFile | None:
        """WebDAV SEARCH by oc:fileid; None if not found. A server can give an old id to
        another file or folder, so check the result before deleting it."""

    def assistant_folder_path(self) -> str:
        """GET api/v1/assistant-folder-path -> '/<uid>/files/<folder>'."""

    def list_folder(self, folder_path: str) -> list[RemoteFile]:
        """WebDAV PROPFIND Depth 1 of a node path; excludes the folder itself."""


class TaskRunner(Protocol):
    """Implemented by worker.Worker (WP1); tests use fakes.ImmediateRunner."""

    def submit(
        self,
        fn: Callable[[], T],
        on_done: Callable[[T], None],
        on_error: Callable[[BaseException], None],
    ) -> None:
        """Run ``fn`` off the main thread; deliver the result or exception
        on the main thread (GLib.idle_add)."""

    def post(self, fn: Callable[[], None]) -> None:
        """Run ``fn`` on the main thread. For a running job: ``fn`` runs before the
        result of the job is delivered."""


class Scheduler(Protocol):
    """Implemented by worker.GLibScheduler (WP1); tests use fakes.FakeScheduler."""

    def call_later(self, ms: int, fn: Callable[[], None]) -> int:
        """Run ``fn`` once on the main thread after ``ms``. Returns a handle."""

    def cancel(self, handle: int) -> None: ...

    def call_every(self, seconds: int, fn: Callable[[], None]) -> int:
        """Run ``fn`` on the main thread every ``seconds`` until cancelled."""


class ConversationObserver:
    """Base class with no-op methods. ui.window.ConversationWindow, tray
    glue and app.py subclass it; controller.Controller calls these on the
    main thread in effect order."""

    def conversation_started(self, source: StartSource) -> None:
        pass

    def stage_changed(self, stage: Stage, speech_detected: bool) -> None:
        pass

    def user_text(self, text: str) -> None:
        pass

    def assistant_text(self, text: str) -> None:
        pass

    def confirmation_requested(self, prompt: str, actions: tuple[PendingAction, ...]) -> None:
        pass

    def confirmation_hidden(self) -> None:
        pass

    def error(self, error: AppError) -> None:
        pass

    def conversation_ended(self, reason: EndReason, error: AppError | None) -> None:
        pass

