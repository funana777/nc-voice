# SPDX-License-Identifier: AGPL-3.0-or-later
"""The cache of spoken phrases: fetching, keeping, choosing and deleting them."""

import os
import stat
import threading
import time

import pytest

from fakes import DeferredRunner, ImmediateRunner
from nc_voice import config
from nc_voice.phrases import PhraseCache
from nc_voice.types import (
    AuthError,
    GenerationTimeout,
    NetworkError,
    OperationCancelled,
    Phrase,
    ServerError,
    TaskFailedError,
)

ALICE, BOB = ("https://nc", "alice"), ("https://nc", "bob")
GOT_IT = config.PHRASES.texts[Phrase.GOT_IT]
TEXTS = [*GOT_IT, *config.PHRASES.texts[Phrase.STILL_WORKING]]
DAY = 86_400


class Server:
    """Speaks a phrase as its own text. ``errors``: text -> exception."""

    def __init__(self, voice=""):
        self.voice, self.errors, self.asked = voice, {}, []
        self.hook = lambda: None

    def make_speech(self, text, cancel):
        if cancel.is_set():  # like the real client
            raise OperationCancelled("cancelled")
        self.asked.append(text)
        self.hook()
        if text in self.errors:
            raise self.errors[text]
        return (self.voice + text).encode(), "audio/mpeg"


def files():
    folder = config.phrases_dir()
    return sorted(folder.iterdir()) if folder.exists() else []


def cache(runner=None, **kw):
    return PhraseCache(runner or ImmediateRunner(), **kw)


def spoken(phrases, phrase=Phrase.GOT_IT):
    path = phrases.pick(phrase)
    return None if path is None else path.read_text()


def test_texts():
    assert GOT_IT == ("Okay, one moment.", "Let me check.", "I'm on it.")
    assert config.PHRASES.texts[Phrase.STILL_WORKING] == (
        "Still working on it.", "This takes a bit longer.", "I'm still on it.")


def test_phrases_are_fetched_once_and_kept_private():
    server, phrases = Server(), cache()
    phrases.start(server, *ALICE)
    assert server.asked == TEXTS and len(files()) == len(TEXTS)
    assert all(stat.S_IMODE(path.stat().st_mode) == 0o600 for path in files())
    assert stat.S_IMODE(config.phrases_dir().stat().st_mode) == 0o700
    assert stat.S_IMODE(config.phrases_dir().parent.stat().st_mode) == 0o700
    cache().start(server, *ALICE)  # the next start of the app
    assert server.asked == TEXTS


def test_start_only_queues_a_job_and_uses_what_is_there():
    cache().start(Server(), *ALICE)
    runner, server = DeferredRunner(), Server()
    phrases = cache(runner)
    phrases.start(server, *ALICE)
    assert runner.pending == 1 and server.asked == []
    assert spoken(phrases) == GOT_IT[0]


def test_never_the_same_phrase_twice_in_a_row():
    phrases = cache()
    phrases.start(Server(), *ALICE)
    said = [spoken(phrases) for _ in range(7)]
    assert set(said) == set(GOT_IT)
    assert all(a != b for a, b in zip(said, said[1:]))
    assert [spoken(phrases, Phrase.STILL_WORKING) for _ in range(4)] == [
        "Still working on it.", "This takes a bit longer.", "I'm still on it.", "Still working on it."]


def test_only_one_phrase_left_is_not_repeated_either():
    server, phrases = Server(), cache()
    server.errors = {text: TaskFailedError("failed") for text in GOT_IT[1:]}
    phrases.start(server, *ALICE)
    assert [spoken(phrases) for _ in range(4)] == [GOT_IT[0], None, GOT_IT[0], None]


@pytest.mark.parametrize("age, fetched", [(29 * DAY, False), (31 * DAY, True), (-DAY, True)])
def test_old_phrases_are_spoken_again(age, fetched):
    """The user may have chosen another voice. A clock that was wrong counts as old."""
    cache().start(Server("old "), *ALICE)
    phrases = cache(clock=lambda: time.time() + age)
    phrases.start(Server("new "), *ALICE)
    assert spoken(phrases) == ("new " if fetched else "old ") + GOT_IT[0]
    assert len(files()) == len(TEXTS)


def test_old_phrase_stays_if_it_cannot_be_replaced():
    cache().start(Server("old "), *ALICE)
    server = Server()
    server.errors = {GOT_IT[0]: NetworkError("offline")}
    phrases = cache(clock=lambda: time.time() + 31 * DAY)
    phrases.start(server, *ALICE)
    assert spoken(phrases) == "old " + GOT_IT[0]


@pytest.mark.parametrize("error, asked", [
    (TaskFailedError("failed"), len(TEXTS)), (GenerationTimeout("slow"), len(TEXTS)),  # the others may work
    (NetworkError("offline"), 1), (ServerError("429", status=429), 1), (AuthError("401", status=401), 1),
    (RuntimeError("bug"), 1),
])
def test_failures_are_only_logged_and_tried_again_at_the_next_start(error, asked, caplog):
    server, phrases = Server(), cache()
    server.errors = {TEXTS[0]: error}
    phrases.start(server, *ALICE)
    assert len(server.asked) == asked and len(files()) == asked - 1
    assert caplog.records and caplog.records[-1].levelname == "WARNING"
    server.errors, server.asked = {}, []
    phrases.start(server, *ALICE)
    assert len(server.asked) == len(TEXTS) + 1 - asked and len(files()) == len(TEXTS)


def test_unwritable_folder_is_only_logged(monkeypatch, caplog):
    def full(*_):
        raise OSError(28, "No space left")

    monkeypatch.setattr(config, "write_private_file", full)
    phrases = cache()
    phrases.start(Server(), *ALICE)
    assert spoken(phrases) is None and "Could not fetch the phrases" in caplog.text


def test_damaged_phrase_is_fetched_again_at_the_next_start():
    server, phrases = Server(), cache()
    phrases.start(server, *ALICE)
    phrases.discard(phrases.pick(Phrase.GOT_IT))
    assert spoken(phrases) == GOT_IT[1] and len(files()) == len(TEXTS) - 1
    server.asked = []
    phrases.start(server, *ALICE)
    assert server.asked == [GOT_IT[0]]


def test_phrase_that_is_perhaps_good_is_used_until_the_next_start():
    server, phrases = Server("old "), cache()
    phrases.start(server, *ALICE)
    for _ in range(4):  # for example, no sound output for a while
        phrases.discard(phrases.pick(Phrase.GOT_IT), keep=True)
    assert len(files()) == len(TEXTS) and spoken(phrases) == "old " + GOT_IT[1]
    server.voice, server.asked = "new ", []
    phrases.start(server, *ALICE)
    assert server.asked == list(GOT_IT) and spoken(phrases).startswith("new ")


def test_forget_deletes_everything():
    server, phrases = Server(), cache()
    phrases.start(server, *ALICE)
    phrases.forget()
    assert files() == [] and phrases.pick(Phrase.GOT_IT) is None
    phrases.forget()  # nothing there


def test_stop_keeps_the_files():
    phrases = cache()
    phrases.start(Server(), *ALICE)
    phrases.stop()
    assert len(files()) == len(TEXTS) and phrases.pick(Phrase.GOT_IT) is None


@pytest.mark.parametrize("raises", [False, True])
def test_logout_while_fetching_leaves_nothing(raises):
    """The answer of the server arrives after the logout."""
    server, phrases = Server(), cache()

    def logout():
        if len(server.asked) == 2:
            assert len(files()) == 1
            phrases.forget()
            if raises:
                raise OperationCancelled("cancelled")

    server.hook = logout
    phrases.start(server, *ALICE)
    assert files() == [] and server.asked == TEXTS[:2]


def test_forget_waits_for_a_file_that_is_being_written(monkeypatch):
    server, phrases, writing, go_on = Server(), cache(), threading.Event(), threading.Event()
    write = config.write_private_file

    def slow_write(path, data):
        writing.set()
        go_on.wait(5)
        write(path, data)

    monkeypatch.setattr(config, "write_private_file", slow_write)
    job = threading.Thread(target=phrases.start, args=(server, *ALICE))
    job.start()
    assert writing.wait(5)
    threading.Timer(0.1, go_on.set).start()
    phrases.forget()
    assert files() == []
    job.join(5)
    assert files() == [] and server.asked == TEXTS[:1]


def test_another_account_never_hears_or_keeps_the_old_phrases():
    runner = DeferredRunner()
    phrases = cache(runner)
    phrases.start(Server("alice "), *ALICE)
    runner.run_all()
    phrases.start(Server("bob "), *BOB)
    assert phrases.pick(Phrase.GOT_IT) is None  # not there yet
    runner.run_all()
    assert spoken(phrases).startswith("bob ")
    assert len(files()) == len(TEXTS)  # the old ones are gone


def test_account_switch_while_fetching():
    runner, alice, bob = DeferredRunner(), Server("alice "), Server("bob ")
    phrases = cache(runner)
    alice.hook = lambda: phrases.start(bob, *BOB)
    phrases.start(alice, *ALICE)
    runner.run_all()
    assert len(alice.asked) == 1 and bob.asked == TEXTS
    assert {path.read_text().split()[0] for path in files()} == {"bob"}


def test_leftovers_of_a_crash_and_of_older_versions_are_deleted():
    config.ensure_private_dirs(config.phrases_dir())
    for name in (".abc.x1.tmp", "0" * 64):
        (config.phrases_dir() / name).write_bytes(b"x")
    cache().start(Server(), *ALICE)
    assert len(files()) == len(TEXTS) and all(os.path.getsize(path) > 1 for path in files())
