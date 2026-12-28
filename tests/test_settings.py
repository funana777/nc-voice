# SPDX-License-Identifier: AGPL-3.0-or-later
"""settings.json: round trip, robustness, no secrets."""

import json
import os
import stat
import threading

import pytest

from nc_voice import config
from nc_voice.settings import SettingsStore
from nc_voice.types import Settings

FULL = Settings("https://nc", "alice@example.com", "alice", "/etc/ca.pem", True, False)


def test_missing_file_gives_defaults():
    assert SettingsStore().load() == Settings()
    assert not config.settings_path().exists()


@pytest.mark.parametrize("content", [b"{broken", b"[1]", b"", b"\xff\xfe", b"null"])
def test_corrupt_file_gives_defaults_and_a_warning(content, caplog):
    config.settings_path().parent.mkdir()
    config.settings_path().write_bytes(content)
    assert SettingsStore().load() == Settings()
    assert "using defaults" in caplog.text


def test_round_trip_and_json_keys():
    SettingsStore().save(FULL)
    assert SettingsStore().load() == FULL
    assert json.loads(config.settings_path().read_text()) == {
        "server": "https://nc", "loginName": "alice@example.com", "userId": "alice",
        "caFile": "/etc/ca.pem", "wakeWordEnabled": True, "sayPhrases": False}


def test_file_of_an_older_version():
    SettingsStore().save(FULL)
    old = json.loads(config.settings_path().read_text())
    del old["sayPhrases"]
    config.settings_path().write_text(json.dumps(old))
    loaded = SettingsStore().load()
    assert loaded.say_phrases and loaded.wake_word_enabled and loaded.server == "https://nc"


def test_private_modes():
    SettingsStore().save(FULL)
    assert stat.S_IMODE(config.settings_path().stat().st_mode) == 0o600
    assert stat.S_IMODE(config.settings_path().parent.stat().st_mode) == 0o700


def test_unknown_keys_and_wrong_types_are_ignored():
    config.settings_path().parent.mkdir()
    config.settings_path().write_text(json.dumps(
        {"server": "https://nc", "loginName": 5, "wakeWordEnabled": "yes", "future": 1}))
    assert SettingsStore().load() == Settings(server="https://nc")


def test_crash_while_saving_keeps_the_old_file(monkeypatch):
    store = SettingsStore()
    store.save(FULL)

    def crash(*_):
        raise OSError("crash")

    monkeypatch.setattr(os, "replace", crash)
    with pytest.raises(OSError):
        store.save(Settings())
    monkeypatch.undo()
    assert store._path.exists()
    assert store.load() == FULL
    assert os.listdir(store._path.parent) == ["settings.json"]


def test_never_writes_an_app_password():
    store = SettingsStore()
    with pytest.raises(TypeError):
        store.update(app_password="x")
    for key in ("appPassword", "app_password"):
        with pytest.raises(ValueError):
            store._write({key: "x"})
    assert not config.settings_path().exists()


def test_update_and_clear_account():
    store = SettingsStore()
    store.save(FULL)
    assert store.update(ca_file=None).ca_file is None
    store.update(ca_file="/ca.pem")
    cleared = store.clear_account()
    assert cleared == store.load() == Settings(ca_file="/ca.pem", wake_word_enabled=True, say_phrases=False)


def test_concurrent_updates_are_not_lost():
    store = SettingsStore()
    fields = {"server": "s", "login_name": "l", "user_id": "u", "ca_file": "c", "wake_word_enabled": True}
    barrier = threading.Barrier(len(fields))

    def change(name, value):
        barrier.wait(5)
        store.update(**{name: value})

    threads = [threading.Thread(target=change, args=item) for item in fields.items()]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(5)
    assert store.load() == Settings(**fields)
