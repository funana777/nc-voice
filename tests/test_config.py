# SPDX-License-Identifier: AGPL-3.0-or-later
"""Behaviour values, texts, paths and the exception -> AppError mapping."""

import os
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest

from nc_voice import config
from nc_voice import types as t

SRC = Path(config.__file__).parents[1]


def test_values_of_the_architecture():
    assert config.APP_ID == "io.github.funana777.NCVoice"
    assert config.KEYRING_SCHEMA == "io.github.funana777.NCVoice.AppPassword"
    assert config.VOICE == t.VoiceDesign(50, -38.0, -45.0, 12.0, 300, -35.0, 200, 1200, 30_000, 8_000,
                                         6.0, 3_000, 6.0, 16_000, 24_000)
    assert config.RECORDING_FORMAT is t.AudioFormat.WAV
    assert config.CONVERSATION == t.ConversationDesign(60_000, "NC Voice %Y-%m-%d %H:%M", (15_000, 30_000, 60_000))
    assert config.NETWORK == t.NetworkDesign(
        "NC Voice (Linux)", 10.0, 30.0, 120.0, 1.0, 600.0, 2.0, 1200.0, 10.0, 3, 3, 2, 2, 0.5,
        (502, 503, 504), ("GET", "HEAD", "PROPFIND", "DELETE", "OPTIONS", "SEARCH"), 5.0, 600.0, 120.0, 30.0, 5.0)
    assert (config.PHRASES.max_play_ms, config.PHRASES.max_age_s) == (5_000, 30 * 86_400)
    assert config.SPEECH_MAX_CHARS == 4000
    assert config.RETENTION == t.RetentionDesign(172_800, 1_800, "nc-voice-", 14_400)
    assert config.WAKE_WORD.grammar == ("hey next cloud", "[unk]")
    assert config.WAKE_WORD.phrase == ("hey", "next", "cloud")
    assert config.WAKE_WORD.model.sha256 == "30f26242c4eb449f948e42cb302dd7a686cb29a3423a8367f99ff41780942498"
    assert set(config.WAKE_WORD.phrase).isdisjoint(config.WAKE_WORD.neighbour_words)
    assert (config.WAKE_WORD.check_after_chunks, config.WAKE_WORD.check_window_ms) == ((3, 5), 3_000)
    assert config.WAKE_WORD.max_word_gap_ms == 200
    assert (config.WAKE_WORD.chunk_ms, config.WAKE_WORD.cooldown_ms) == (100, 1500)
    assert config.HOTKEY_DEFAULT == "<Super><Alt>space"
    assert config.HOTKEY_ALTERNATIVE == "<Control><Super>space"
    assert config.HOTKEY_DCONF_PATH.endswith("/custom-keybindings/nc-voice/")
    assert config.MUTE_HOTKEY_DEFAULT == "<Super><Alt>m"
    assert config.MUTE_HOTKEY_ALTERNATIVE == "<Control><Super>m"
    assert config.MUTE_HOTKEY_DCONF_PATH.endswith("/custom-keybindings/nc-voice-mute/")
    assert config.EARCONS.sounds[t.Earcon.ATTENTION].notes == ((880.0, 120), (0.0, 70), (880.0, 120))


@pytest.mark.parametrize("table, enum", [
    (config.STAGES, t.Stage),
    (config.EARCONS.sounds, t.Earcon),
    (config.PHRASES.texts, t.Phrase),
    (config.ERROR_MESSAGES, t.ErrorKind),
    (config.TRAY, t.TrayState),
    (config.MISSING_PART_MESSAGES, t.ServerPart),
    (config.AUDIO_FORMAT_FILES, t.AudioFormat),
])
def test_tables_cover_every_enum_member(table, enum):
    assert set(table) == set(enum)
    assert all(table.values())


def test_required_parts_are_all_parts():
    assert config.REQUIRED_PARTS == tuple(t.ServerPart)


def test_only_listening_shows_the_microphone():
    assert [s for s, info in config.STAGES.items() if info.mic_on] == [t.Stage.LISTENING]


def test_xdg_directories_follow_the_environment(xdg_dirs):
    assert config.settings_path() == xdg_dirs["XDG_CONFIG_HOME"] / "nc-voice/settings.json"
    assert config.ledger_path() == xdg_dirs["XDG_STATE_HOME"] / "nc-voice/ledger.json"
    assert config.models_dir() == xdg_dirs["XDG_DATA_HOME"] / "nc-voice/models"
    assert config.venv_dir() == xdg_dirs["XDG_DATA_HOME"] / "nc-voice/venv"
    assert not config.user_config_dir().exists()
    assert config.phrases_dir() == xdg_dirs["XDG_CACHE_HOME"] / "nc-voice/phrases"
    assert not config.models_dir().exists() and not config.phrases_dir().exists()
    for directory in (config.recordings_dir(), config.answers_dir()):
        assert directory.parent == xdg_dirs["XDG_CACHE_HOME"] / "nc-voice"
        assert stat.S_IMODE(directory.stat().st_mode) == 0o700


@pytest.mark.parametrize("value", [None, "", "relative/dir"])
def test_xdg_fallback_to_home(monkeypatch, tmp_path, value):
    monkeypatch.setenv("HOME", str(tmp_path))
    if value is None:
        monkeypatch.delenv("XDG_STATE_HOME")
    else:
        monkeypatch.setenv("XDG_STATE_HOME", value)
    assert config.user_state_dir() == tmp_path / ".local/state/nc-voice"


def test_data_dir_override(monkeypatch, tmp_path):
    monkeypatch.setenv("NC_VOICE_DATA_DIR", str(tmp_path))
    assert config.data_dir() == tmp_path
    monkeypatch.setenv("NC_VOICE_DATA_DIR", str(tmp_path / "missing"))
    assert config.data_dir() != tmp_path / "missing"


def test_write_private_file_is_atomic(tmp_path, monkeypatch):
    path = tmp_path / "sub" / "file.json"
    config.write_private_file(path, b"bytes \xff")
    assert path.read_bytes() == b"bytes \xff"
    config.write_private_file(path, "old")
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700

    def crash(*_):
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", crash)
    with pytest.raises(OSError):
        config.write_private_file(path, "new")
    assert path.read_text() == "old"
    assert os.listdir(path.parent) == ["file.json"]


def test_session_title(monkeypatch):
    now = time.mktime((2026, 12, 24, 10, 15, 0, 0, 0, -1))
    assert config.session_title(now) == "NC Voice 2026-12-24 10:15"
    monkeypatch.setattr(config, "CONVERSATION", t.ConversationDesign(1, None, 1))
    assert config.session_title(now) is None


def test_missing_parts_message_keeps_the_required_order():
    parts = (t.ServerPart.CONTEXT_AGENT, t.ServerPart.SPEECH_TO_TEXT)
    assert config.missing_parts_message(parts) == (
        "Speech to text is not set up on your server. Context Agent is not set up on your server.")


def test_make_app_error_missing_parts():
    error = config.make_app_error(t.MissingPartsError((t.ServerPart.TEXT_TO_SPEECH,)))
    assert error.kind is t.ErrorKind.MISSING_PARTS
    assert error.message == "Text to speech is not set up on your server."
    assert error.missing == (t.ServerPart.TEXT_TO_SPEECH,)


def test_make_app_error_task_failed_prefers_the_server_text():
    assert config.make_app_error(t.TaskFailedError("x", user_message="Quota used up.")).message == "Quota used up."
    assert config.make_app_error(t.TaskFailedError("x")).message == "The Assistant could not answer."


def test_make_app_error_uses_the_kind_of_the_instance():
    exc = t.NCError("no capability")
    exc.kind = t.ErrorKind.ASSISTANT_NOT_INSTALLED
    error = config.make_app_error(exc)
    assert error.kind is t.ErrorKind.ASSISTANT_NOT_INSTALLED
    assert error.message == "The Assistant app is not installed on your server."
    assert error.detail == "no capability"


@pytest.mark.parametrize("text", [
    "https://alice:hunter2@nc.example/x",
    "Authorization: Basic hunter2",
    "Bearer hunter2",
    "token=hunter2&x=1",
    "{'appPassword': 'hunter2'}",
    'password="hunter2"',
])
def test_make_app_error_unknown_exception_has_no_secrets(text):
    error = config.make_app_error(ValueError(text))
    assert error.kind is t.ErrorKind.INTERNAL
    assert error.message == "Something went wrong."
    assert error.detail.startswith("ValueError")
    assert "hunter2" not in error.detail


def test_pure_modules_do_not_import_gi_or_requests():
    code = ("import sys; import nc_voice.config, nc_voice.conversation, nc_voice.settings, nc_voice.cleanup, "
            "nc_voice.controller; sys.exit(bool({'gi', 'requests'} & set(sys.modules)))")
    result = subprocess.run([sys.executable, "-c", code], env={**os.environ, "PYTHONPATH": str(SRC)},
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
