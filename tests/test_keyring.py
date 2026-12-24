# SPDX-License-Identifier: AGPL-3.0-or-later
"""The real GNOME keyring through libsecret's async API.

Needs an unlocked keyring on the session bus, for example:

    dbus-run-session -- bash -c 'export HOME=$(mktemp -d) XDG_DATA_HOME=$HOME/.local/share
      mkdir -p "$XDG_DATA_HOME/keyrings"
      echo -n test | gnome-keyring-daemon --daemonize --unlock --components=secrets
      python3 -m pytest tests/test_keyring.py'
"""

from __future__ import annotations

import uuid

import pytest

pytestmark = pytest.mark.keyring

SERVER = "https://cloud.example.com"


def wait(call, *args):
    """Run one async Keyring call on a main loop and return its callback arguments."""
    from gi.repository import GLib

    loop, results = GLib.MainLoop(), []

    def on_done(*result):
        results.append(result)
        loop.quit()

    timeout = GLib.timeout_add_seconds(10, loop.quit)
    call(*args, on_done)
    assert results == [], "the callback must not run inside the call"
    loop.run()
    assert len(results) == 1, "no answer from the keyring"
    GLib.source_remove(timeout)
    return results[0]


@pytest.fixture
def keyring():
    from nc_voice.account import Keyring

    return Keyring()


@pytest.fixture
def login(keyring):
    """A login name that no other entry uses; its entry is removed afterwards."""
    name = f"test-{uuid.uuid4().hex}@example.com"
    yield name
    wait(keyring.clear, SERVER, name)


def test_store_lookup_overwrite_clear(keyring, login):
    assert wait(keyring.lookup, SERVER, login) == (None, None)
    assert wait(keyring.store, SERVER, login, "päss-1") == (None,)
    assert wait(keyring.lookup, SERVER, login) == ("päss-1", None)
    assert wait(keyring.store, SERVER + "/", login, "pass-2") == (None,)
    assert wait(keyring.lookup, SERVER, login) == ("pass-2", None)
    assert wait(keyring.clear, SERVER, login) == (None,)
    assert wait(keyring.lookup, SERVER, login) == (None, None)


def test_accounts_are_kept_apart(keyring, login):
    wait(keyring.store, SERVER, login, "secret")
    assert wait(keyring.lookup, SERVER, login + "x") == (None, None)
    assert wait(keyring.lookup, "https://other.example.com", login) == (None, None)
    assert wait(keyring.clear, "https://other.example.com", login) == (None,)
    assert wait(keyring.lookup, SERVER, login) == ("secret", None)


def test_clear_without_an_entry(keyring, login):
    assert wait(keyring.clear, SERVER, login) == (None,)
