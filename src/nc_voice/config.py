# SPDX-License-Identifier: AGPL-3.0-or-later
"""The one place for behaviour values, user-facing texts and paths.

Standard library only (no ``gi``), so pure modules and their tests can use it.
The values are listed in docs/architecture.md section 4.1.
"""

from __future__ import annotations

import os
import re
import tempfile
import time
from pathlib import Path

from .types import (
    AppError,
    AudioFormat,
    ConversationDesign,
    Download,
    Earcon,
    EarconDesign,
    EarconSpec,
    ErrorKind,
    MissingPartsError,
    NCError,
    NetworkDesign,
    Phrase,
    PhraseDesign,
    RetentionDesign,
    ServerPart,
    Stage,
    StageInfo,
    TaskFailedError,
    TrayState,
    VoiceDesign,
    WakeWordDesign,
)

# ---------------------------------------------------------------------------
# Identity
# ---------------------------------------------------------------------------

APP_ID = "io.github.funana777.NCVoice"
APP_NAME = "NC Voice"
DIR_NAME = "nc-voice"
KEYRING_SCHEMA = "io.github.funana777.NCVoice.AppPassword"

# ---------------------------------------------------------------------------
# Voice, sounds, conversation
# ---------------------------------------------------------------------------

VOICE = VoiceDesign(
    level_interval_ms=50,
    speech_start_db=-38.0,
    speech_keep_db=-45.0,
    noise_margin_db=12.0,
    calibration_ms=300,
    noise_floor_max_db=-35.0,
    min_speech_ms=200,
    end_silence_ms=1200,
    max_utterance_ms=30_000,
    no_speech_timeout_ms=8_000,
    steady_range_db=6.0,
    steady_noise_ms=3_000,
    speech_above_noise_db=6.0,
    sample_rate=16_000,
    opus_bitrate=24_000,
)

RECORDING_FORMAT = AudioFormat.WAV

# (file extension, MIME type) of an upload in each format
AUDIO_FORMAT_FILES = {
    AudioFormat.WAV: ("wav", "audio/wav"),
    AudioFormat.OGG_OPUS: ("ogg", "audio/ogg"),
    AudioFormat.WEBM_OPUS: ("webm", "audio/webm"),
}

# Content-Type of a downloaded answer -> file extension (unknown -> "bin"; playbin sniffs anyway)
ANSWER_MIME_EXT = {
    "audio/mpeg": "mp3",
    "audio/mp3": "mp3",
    "audio/wav": "wav",
    "audio/x-wav": "wav",
    "audio/wave": "wav",
    "audio/ogg": "ogg",
    "audio/opus": "ogg",
    "audio/webm": "webm",
    "audio/flac": "flac",
    "audio/x-flac": "flac",
    "audio/aac": "aac",
    "audio/mp4": "m4a",
}

EARCONS = EarconDesign(
    sample_rate=48_000,
    volume_dbfs=-18.0,
    attack_ms=8,
    second_harmonic=0.15,
    tail_ms=30,
    sounds={
        Earcon.GOT_IT: EarconSpec(((660.0, 90), (880.0, 130))),  # rising
        Earcon.GOODBYE: EarconSpec(((880.0, 110), (660.0, 110), (494.0, 220))),  # falling
        Earcon.ATTENTION: EarconSpec(((880.0, 120), (0.0, 70), (880.0, 120))),  # two equal beeps
        Earcon.LISTENING: EarconSpec(((988.0, 80),)),  # one short high beep
        Earcon.AWAKE: EarconSpec(((380.0, 100),), glide=2.4),  # a soft plop, like a drop of water
        Earcon.ERROR: EarconSpec(((440.0, 160), (330.0, 260))),  # low falling
    },
)

# An earcon counts as "still playing" for its own length plus this time, which
# covers starting the output and draining its buffer (architecture.md F9).
EARCON_SETTLE_MS = 250

CONVERSATION = ConversationDesign(
    confirm_timeout_ms=60_000,
    session_title_format="NC Voice %Y-%m-%d %H:%M",
    long_waits_ms=(15_000, 30_000, 60_000),
)

# Spoken by the user's own server beforehand (phrases.py). English only in this version.
PHRASES = PhraseDesign(
    texts={
        Phrase.GOT_IT: ("Okay, one moment.", "Let me check.", "I'm on it."),
        Phrase.STILL_WORKING: ("Still working on it.", "This takes a bit longer.", "I'm still on it."),
    },
    max_play_ms=5_000,
    max_age_s=30 * 24 * 3600,
)

# ---------------------------------------------------------------------------
# Network, retention
# ---------------------------------------------------------------------------

NETWORK = NetworkDesign(
    user_agent="NC Voice (Linux)",
    connect_timeout_s=10.0,
    read_timeout_s=30.0,
    upload_read_timeout_s=120.0,
    poll_interval_s=1.0,
    generation_timeout_s=600.0,
    login_poll_interval_s=2.0,
    login_timeout_s=1200.0,
    login_network_error_wait_s=10.0,
    retry_total=3,
    retry_connect=3,
    retry_read=2,
    retry_status=2,
    retry_backoff_factor=0.5,
    retry_status_forcelist=(502, 503, 504),
    retry_methods=("GET", "HEAD", "PROPFIND", "DELETE", "OPTIONS", "SEARCH"),
    # Nextcloud sends "Retry-After: 120" in maintenance mode.
    retry_after_max_s=5.0,
    server_check_max_age_s=600.0,
    # Also the normal state while the server turns the answer into speech.
    undelivered_answer_wait_s=120.0,
    speech_timeout_s=30.0,
    revoke_timeout_s=5.0,
)

# Longest text that is sent to text to speech. Common speech services accept 4096 characters.
SPEECH_MAX_CHARS = 4000

RETENTION = RetentionDesign(
    retention_s=48 * 3600,
    cleanup_interval_s=30 * 60,
    upload_name_prefix="nc-voice-",
    auth_retry_s=4 * 3600,
)

# ---------------------------------------------------------------------------
# Wake word, hotkey
# ---------------------------------------------------------------------------

# What "import vosk" needs, apart from requests, which the app has already. "srt" is
# published only as a source archive. After a change here, download everything once for real.
_PYPI = "https://files.pythonhosted.org/packages/"
_TQDM_AND_SRT = (
    Download(
        _PYPI + "62/3b/1be88874b4a3ba59026e1eb28bf3a1e9b56641162e86cbfd38baeb3282d9/tqdm-4.70.2-py3-none-any.whl",
        "5420da0446299e28e4ffacbf567e78f76c304202c830ce2d8333284137ec592e",
        80_326,
    ),
    Download(
        _PYPI + "66/b7/4a1bc231e0681ebf339337b0cd05b91dc6a0d701fa852bb812e244b7a030/srt-3.5.3.tar.gz",
        "4884315043a4f0740fd1f878ed6caa376ac06d70e135f306a6dc44632eed0cc0",
        28_296,
        module="srt-3.5.3/srt.py",
    ),
)

_VOSK = {  # by processor
    "x86_64": Download(
        _PYPI + "fc/ca/83398cfcd557360a3d7b2d732aee1c5f6999f68618d1645f38d53e14c9ff/"
        "vosk-0.3.45-py3-none-manylinux_2_12_x86_64.manylinux2010_x86_64.whl",
        "25e025093c4399d7278f543568ed8cc5460ac3a4bf48c23673ace1e25d26619f",
        7_173_758,
    ),
    "aarch64": Download(
        _PYPI + "a4/23/3130a69fa0bf4f5566a52e415c18cd854bf561547bb6505666a6eb1bb625/"
        "vosk-0.3.45-py3-none-manylinux2014_aarch64.whl",
        "54efb47dd890e544e9e20f0316413acec7f8680d04ec095c6140ab4e70262704",
        2_368_543,
    ),
}
# The only file that depends on the Python version. Ubuntu 24.04 has Python 3.12, 25.10 has 3.13,
# 26.04 has 3.14.
_CFFI = {
    ("312", "x86_64"): Download(
        _PYPI + "b1/db/dceb9dd5b231e1da801793f8acc9f3c52a7e1afe40bb1aae37e02b0faad5/"
        "cffi-2.1.1-cp312-cp312-manylinux2014_x86_64.manylinux_2_17_x86_64.whl",
        "c1453022f490d2459a11819d83ad1d586e9ff65a12ac3e705ffebd46d3685dcf",
        221_822,
    ),
    ("312", "aarch64"): Download(
        _PYPI + "44/de/f98430906df1545ffde0d543dd124a7a439bc2cd32b36b9c53f805df7333/"
        "cffi-2.1.1-cp312-cp312-manylinux2014_aarch64.manylinux_2_17_aarch64.whl",
        "68e62fe11f30d5ca8289242866f0a5291402d8529ca2178ab8afc5c9694ae890",
        222_389,
    ),
    ("313", "x86_64"): Download(
        _PYPI + "95/95/86342356ff5953b3fb06f7ef7c5bee212d45e770abc7218d451b9148313c/"
        "cffi-2.1.1-cp313-cp313-manylinux2014_x86_64.manylinux_2_17_x86_64.whl",
        "a931079504ecc49efed7744c476a5c343a92fabf66dec2db95edb1b2fdc770e2",
        221_824,
    ),
    ("313", "aarch64"): Download(
        _PYPI + "37/6f/3b5ce4c3b2192d250f04908f2bfd91ef34552ec8f7716a5d4abdb8d67bb2/"
        "cffi-2.1.1-cp313-cp313-manylinux2014_aarch64.manylinux_2_17_aarch64.whl",
        "f16c709686a78c727bbbf059f92b0bf41c6fc60deec706d2dc19f529175a6125",
        222_369,
    ),
    ("314", "x86_64"): Download(
        _PYPI + "e9/02/4e7d553a7ac4b4238b38b3c1b80d486e9d4436f8d2acbf87a0997fe3f402/"
        "cffi-2.1.1-cp314-cp314-manylinux2014_x86_64.manylinux_2_17_x86_64.whl",
        "b0431303acaea1089ad4b3e9ce4e6518193def1118d4073ca848635ee4ea2e96",
        221_525,
    ),
    ("314", "aarch64"): Download(
        _PYPI + "67/b8/b42132ca113dc567d37684437b46ca1dafc885902b02a110a02d5b511857/"
        "cffi-2.1.1-cp314-cp314-manylinux2014_aarch64.manylinux_2_17_aarch64.whl",
        "58acb8ab8e295e6c5ea12f888cbb13cf21511ef2a3303a23f4325c29d17fe5c1",
        222_328,
    ),
}

WAKE_WORD = WakeWordDesign(
    grammar=("hey next cloud", "[unk]"),
    phrase=("hey", "next", "cloud"),
    # Measured with about 1500 synthetic phrases in ten voices; tests/test_wakeword.py
    # repeats a part of that.
    neighbour_words=(
        "week", "year", "month", "door", "question", "friday", "time", "one", "please", "what", "the",
        "there", "to", "you", "max", "nick", "texas", "text", "class", "crowd", "nexus",
    ),
    check_after_chunks=(3, 5),
    check_window_ms=3_000,
    max_word_gap_ms=200,
    model_name="vosk-model-small-en-us-0.15",
    model=Download(
        "https://alphacephei.com/vosk/models/vosk-model-small-en-us-0.15.zip",
        "30f26242c4eb449f948e42cb302dd7a686cb29a3423a8367f99ff41780942498",
        41_205_931,
    ),
    engine={
        f"cpython-{python}-{machine}-linux-gnu": (_VOSK[machine], cffi, *_TQDM_AND_SRT)
        for (python, machine), cffi in _CFFI.items()
    },
    vosk_version="0.3.45",
    sample_rate=16_000,
    chunk_ms=100,
    cooldown_ms=1500,
    mic_retry_s=(5, 15, 60),
)

HOTKEY_DEFAULT = "<Super><Alt>space"
HOTKEY_ALTERNATIVE = "<Control><Super>space"
HOTKEY_NAME = "NC Voice: start or stop conversation"
HOTKEY_DCONF_PATH = "/org/gnome/settings-daemon/plugins/media-keys/custom-keybindings/nc-voice/"

MUTE_REPEAT_S = 1.0  # GNOME runs a custom shortcut again and again while the keys are held
MUTE_HOTKEY_DEFAULT = "<Super><Alt>m"
MUTE_HOTKEY_ALTERNATIVE = "<Control><Super>m"
MUTE_HOTKEY_NAME = "NC Voice: mute or unmute the microphone"
MUTE_HOTKEY_DCONF_PATH = "/org/gnome/settings-daemon/plugins/media-keys/custom-keybindings/nc-voice-mute/"

# ---------------------------------------------------------------------------
# Server parts, stages, tray
# ---------------------------------------------------------------------------

REQUIRED_PARTS = (
    ServerPart.SPEECH_TO_TEXT,
    ServerPart.CHAT_MODEL,
    ServerPart.TEXT_TO_SPEECH,
    ServerPart.CONTEXT_AGENT,
    ServerPart.CONTEXT_AGENT_AUDIO,
)

STAGES = {
    Stage.IDLE: StageInfo(
        "Ready", "Press the shortcut to start talking.", "io.github.funana777.NCVoice-symbolic", False
    ),
    Stage.STARTING: StageInfo(
        "Starting", "Connecting to your Nextcloud…", "network-transmit-receive-symbolic", False
    ),
    Stage.LISTENING: StageInfo(
        "Listening", "Speak now. Press Esc to stop.", "audio-input-microphone-symbolic", True
    ),
    Stage.MUTED: StageInfo(
        "Muted", "Unmute to go on talking. Press Esc to stop.",
        "io.github.funana777.NCVoice-muted-symbolic", False
    ),
    Stage.THINKING: StageInfo(
        "Thinking", "Got it. The Assistant is working on it.", "content-loading-symbolic", False
    ),
    Stage.SPEAKING: StageInfo("Speaking", "Press Esc to stop.", "audio-speakers-symbolic", False),
    Stage.CONFIRMING: StageInfo(
        "Confirm", "Press Enter to confirm or Esc to cancel.", "dialog-question-symbolic", False
    ),
    Stage.ERROR: StageInfo("Stopped", "", "dialog-error-symbolic", False),
}

# (icon name, StatusNotifierItem Status, tooltip)
TRAY = {
    TrayState.IDLE: ("io.github.funana777.NCVoice-symbolic", "Active", "NC Voice"),
    TrayState.WAKE_WORD: (
        "io.github.funana777.NCVoice-wakeword-symbolic",
        "Active",
        "NC Voice – listening for “Hey Nextcloud” (on this device)",
    ),
    TrayState.MIC_ON: (
        "io.github.funana777.NCVoice-listening-symbolic",
        "NeedsAttention",
        "NC Voice – microphone on",
    ),
    TrayState.BUSY: ("io.github.funana777.NCVoice-symbolic", "Active", "NC Voice – conversation running"),
    TrayState.MUTED: ("io.github.funana777.NCVoice-muted-symbolic", "Active", "NC Voice – microphone muted"),
}

# ---------------------------------------------------------------------------
# Texts
# ---------------------------------------------------------------------------

MISSING_PART_MESSAGES = {
    ServerPart.SPEECH_TO_TEXT: "Speech to text is not set up on your server.",
    ServerPart.CHAT_MODEL: "The chat model is not set up on your server.",
    ServerPart.TEXT_TO_SPEECH: "Text to speech is not set up on your server.",
    ServerPart.CONTEXT_AGENT: "Context Agent is not set up on your server.",
    ServerPart.CONTEXT_AGENT_AUDIO: "Your Nextcloud server is too old for voice chat.",
}

ERROR_MESSAGES = {
    ErrorKind.NOT_LOGGED_IN: "Log in to your Nextcloud first.",
    ErrorKind.AUTH: "Your login is no longer valid. Please log in again.",
    ErrorKind.TLS: "The certificate of your server is not trusted.",
    ErrorKind.NETWORK: "Cannot reach your Nextcloud server.",
    ErrorKind.TIMEOUT: "The Assistant did not answer.",
    ErrorKind.ANSWER_LOST: (
        "The answer could not be delivered. The Assistant may already have done what you asked. "
        "Check in Nextcloud before you ask again."
    ),
    ErrorKind.WRONG_ADDRESS: "No Nextcloud found at this address. Please check the server address.",
    ErrorKind.SERVER: "Your Nextcloud server reported an error.",
    ErrorKind.SERVER_BUSY: "The Assistant is still busy with an earlier request.",
    ErrorKind.TASK_FAILED: "The Assistant could not answer.",
    ErrorKind.MISSING_PARTS: "Your server is not ready for voice chat.",
    ErrorKind.ASSISTANT_DISABLED: "The Assistant is turned off for your account on your server.",
    ErrorKind.ASSISTANT_NOT_INSTALLED: "The Assistant app is not installed on your server.",
    ErrorKind.MIC_UNAVAILABLE: "Microphone not available.",
    ErrorKind.NOTHING_HEARD: (
        "I did not hear anything. Is the right microphone selected, and is it loud enough?"
    ),
    ErrorKind.KEYRING: "Could not use the keyring.",
    ErrorKind.PROTOCOL: "Unexpected answer from your server.",
    ErrorKind.LOGIN_EXPIRED: "The login took too long. Please try again.",
    ErrorKind.INTERNAL: "Something went wrong.",
}

TEXT_EMPTY_ANSWER = "The Assistant gave no answer."
TEXT_VOICE_MESSAGE = "(voice message)"  # shown when the transcript is unavailable
TEXT_CONFIRMED_ACTION = "You already confirmed the action. It may still be carried out."
TEXT_KEYRING_LOCKED = "Your keyring is locked. Unlock it to use NC Voice."
CONFIRM_PROMPT = "The Assistant wants to: {actions}. Confirm?"  # actions joined with "; "
CONFIRM_ACTION_FALLBACK = "do an action"  # if an action has an empty name


# ---------------------------------------------------------------------------
# Paths (read from the environment on every call, same rules as GLib)
# ---------------------------------------------------------------------------


def _xdg(variable: str, *fallback: str) -> Path:
    """Base directory from ``variable``; relative values are invalid and ignored."""
    value = os.environ.get(variable, "")
    base = Path(value) if value and os.path.isabs(value) else Path.home().joinpath(*fallback)
    return base / DIR_NAME


def user_config_dir() -> Path:
    """$XDG_CONFIG_HOME or ~/.config, + /nc-voice (not created)."""
    return _xdg("XDG_CONFIG_HOME", ".config")


def user_state_dir() -> Path:
    """$XDG_STATE_HOME or ~/.local/state, + /nc-voice (not created)."""
    return _xdg("XDG_STATE_HOME", ".local", "state")


def user_cache_dir() -> Path:
    """$XDG_CACHE_HOME or ~/.cache, + /nc-voice (not created)."""
    return _xdg("XDG_CACHE_HOME", ".cache")


def user_data_dir() -> Path:
    """$XDG_DATA_HOME or ~/.local/share, + /nc-voice (not created)."""
    return _xdg("XDG_DATA_HOME", ".local", "share")


def settings_path() -> Path:
    """The settings file (no secrets)."""
    return user_config_dir() / "settings.json"


def ledger_path() -> Path:
    """The list of uploaded recordings that must be deleted after 48 h."""
    return user_state_dir() / "ledger.json"


def ensure_private_dir(path: Path) -> Path:
    """Create ``path`` with mode 0700 if it does not exist, and return it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.mkdir(mode=0o700, exist_ok=True)
    return path


def ensure_private_dirs(path: Path) -> Path:
    """Like ``ensure_private_dir``, but a missing parent is private too."""
    ensure_private_dir(path.parent)
    return ensure_private_dir(path)


def recordings_dir() -> Path:
    """Local recordings that wait for their upload (created 0700)."""
    return ensure_private_dirs(user_cache_dir() / "recordings")


def answers_dir() -> Path:
    """Downloaded spoken answers, deleted after playback (created 0700)."""
    return ensure_private_dirs(user_cache_dir() / "answers")


def phrases_dir() -> Path:
    """Sound files of the phrases, kept until logout (not created)."""
    return user_cache_dir() / "phrases"


def models_dir() -> Path:
    """Wake-word models (not created)."""
    return user_data_dir() / "models"


def engine_dir() -> Path:
    """Downloaded speech engines, one folder per Python version and processor (not created)."""
    return user_data_dir() / "engine"


def venv_dir() -> Path:
    """Optional virtual environment with vosk (the launcher uses the same path)."""
    return user_data_dir() / "venv"


def data_dir() -> Path | None:
    """Directory with icons and the desktop file, or None.

    $NC_VOICE_DATA_DIR if set and existing, else <repo>/data, else /usr/share/nc-voice.
    """
    candidates = [Path(__file__).resolve().parents[2] / "data", Path("/usr/share") / DIR_NAME]
    override = os.environ.get("NC_VOICE_DATA_DIR")
    if override:
        candidates.insert(0, Path(override))
    return next((path for path in candidates if path.is_dir()), None)


def write_private_file(path: Path, content: str | bytes) -> None:
    """Atomically replace ``path`` with ``content``: mode 0600, directory created 0700.

    Readers see either the old or the new content, also after a crash.
    """
    ensure_private_dir(path.parent)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)  # 0600
    try:
        with os.fdopen(fd, "wb") as tmp:
            tmp.write(content.encode("utf-8") if isinstance(content, str) else content)
            tmp.flush()
            os.fsync(tmp.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        Path(tmp_name).unlink(missing_ok=True)
        raise


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def session_title(now: float | None = None) -> str | None:
    """Title of a new chat session, or None to let the server choose one."""
    if CONVERSATION.session_title_format is None:
        return None
    return time.strftime(CONVERSATION.session_title_format, time.localtime(now))


def missing_parts_message(parts: tuple[ServerPart, ...]) -> str:
    """One sentence per missing server part, in REQUIRED_PARTS order."""
    return " ".join(MISSING_PART_MESSAGES[part] for part in REQUIRED_PARTS if part in parts)


_SECRET_PATTERNS = (
    (re.compile(r"(://)[^/\s@'\"]+@"), r"\1***@"),
    (re.compile(r"\b(Basic|Bearer)\s+[^\s'\"]+", re.IGNORECASE), r"\1 ***"),
    (
        re.compile(r"((?:token|password|appPassword|app_password)['\"]?\s*[=:]\s*['\"]?)[^\s'\"&,)}]+", re.IGNORECASE),
        r"\1***",
    ),
)


def _redact(text: str) -> str:
    for pattern, replacement in _SECRET_PATTERNS:
        text = pattern.sub(replacement, text)
    return text


def make_app_error(exc: BaseException) -> AppError:
    """Map any exception to the short text that the user sees.

    ``detail`` is for logs. For unknown exceptions it is the redacted repr.
    """
    if isinstance(exc, MissingPartsError):
        message = missing_parts_message(exc.missing) or ERROR_MESSAGES[ErrorKind.MISSING_PARTS]
        return AppError(ErrorKind.MISSING_PARTS, message, detail=exc.detail, missing=exc.missing)
    if isinstance(exc, TaskFailedError):
        message = exc.user_message or ERROR_MESSAGES[ErrorKind.TASK_FAILED]
        return AppError(ErrorKind.TASK_FAILED, message, detail=exc.detail)
    if isinstance(exc, NCError):
        return AppError(exc.kind, ERROR_MESSAGES[exc.kind], detail=exc.detail)
    return AppError(ErrorKind.INTERNAL, ERROR_MESSAGES[ErrorKind.INTERNAL], detail=_redact(repr(exc)))


def user_agent() -> str:
    """HTTP User-Agent. No version: the server shows it as the app password's name."""
    return NETWORK.user_agent
