# SPDX-License-Identifier: AGPL-3.0-or-later
"""Ledger and 48 h deletion."""

import json
import stat
import threading

import pytest

from fakes import DeferredRunner, FakeFileStore, FakeScheduler, ImmediateRunner
from nc_voice import config
from nc_voice.cleanup import CleanupService, Ledger, run_cleanup
from nc_voice.types import LedgerEntry, LedgerKind, NetworkError, ServerError

HOUR = 3600
NOW = 2_000_000_000.0
SERVER, USER = "https://nc", "alice"
FOLDER = "/alice/files/Assistant"
HEX = "0123456789abcdef" * 2
OURS = f"{FOLDER}/2026-12-20_10.11.12 nc-voice-{HEX}.wav"


def entry(file_id, age_h, *, path=None, server=SERVER, user=USER):
    return LedgerEntry(LedgerKind.INPUT, file_id, path or f"{FOLDER}/{file_id}.wav", NOW - age_h * HOUR, server, user)


def clean(ledger, store, **kw):
    return run_cleanup(ledger, store, server=SERVER, user_id=USER, now=NOW, **kw)


def ids(ledger):
    return [e.file_id for e in ledger.entries()]


# --- Ledger ---------------------------------------------------------------------


def test_ledger_round_trip_and_format():
    ledger = Ledger()
    assert ledger.entries() == []
    ledger.add(entry(1, 0))
    ledger.add(entry(2, 1))
    assert Ledger().entries() == [entry(1, 0), entry(2, 1)]
    data = json.loads(config.ledger_path().read_text())
    assert data["version"] == 1
    assert data["entries"][0] == {"kind": "input", "fileId": 1, "filePath": f"{FOLDER}/1.wav",
                                  "createdAt": NOW, "server": SERVER, "userId": USER}
    assert stat.S_IMODE(config.ledger_path().stat().st_mode) == 0o600
    assert stat.S_IMODE(config.ledger_path().parent.stat().st_mode) == 0o700


def test_ledger_remove_and_update_only_touch_the_account():
    ledger = Ledger()
    ledger.add(entry(1, 0))
    ledger.add(entry(1, 0, user="bob"))
    ledger.add(entry(1, 0, server="https://other"))
    ledger.update_path(1, SERVER, USER, "/alice/files/new.wav")
    assert [e.file_path for e in ledger.entries()] == ["/alice/files/new.wav", f"{FOLDER}/1.wav", f"{FOLDER}/1.wav"]
    ledger.remove([1, 7], SERVER, USER)
    assert [(e.server, e.user_id) for e in ledger.entries()] == [(SERVER, "bob"), ("https://other", USER)]


@pytest.mark.parametrize("content", [b"{oops", b"[]", b'{"entries": [{"kind": "input"}]}', b"\xff", b'{"entries": 3}'])
def test_corrupt_ledger_is_renamed_and_treated_as_empty(content, caplog):
    path = config.ledger_path()
    path.parent.mkdir()
    path.write_bytes(content)
    ledger = Ledger()
    assert ledger.entries() == []
    backups = list(path.parent.glob("ledger.json.corrupt-*"))
    assert [b.read_bytes() for b in backups] == [content]
    assert "corrupt" in caplog.text
    ledger.add(entry(1, 0))
    assert ids(ledger) == [1]


def test_parallel_adds_and_removes_are_not_lost():
    ledger = Ledger()
    for i in range(10):
        ledger.add(entry(i, 0))
    barrier = threading.Barrier(2)

    def add():
        barrier.wait(5)
        for i in range(100, 120):
            ledger.add(entry(i, 0))

    def remove():
        barrier.wait(5)
        for i in range(10):
            ledger.remove([i], SERVER, USER)

    threads = [threading.Thread(target=add), threading.Thread(target=remove)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(20)
    assert ids(ledger) == list(range(100, 120))


# --- run_cleanup -------------------------------------------------------------------


def test_deletes_from_48_hours_on_and_keeps_younger():
    ledger = Ledger()
    store = FakeFileStore({f"{FOLDER}/{i}.wav": (i, 0) for i in (1, 2, 3)})
    ledger.add(entry(1, 49))
    ledger.add(entry(2, 48))
    ledger.add(entry(3, 47.99))
    report = clean(ledger, store)
    assert (report.deleted, report.gone, report.kept_for_retry) == (2, 0, 0)
    assert list(store.files) == [f"{FOLDER}/3.wav"]
    assert ids(ledger) == [3]


def test_gone_file_is_searched_by_id_and_then_forgotten():
    ledger, store = Ledger(), FakeFileStore()
    ledger.add(entry(1, 50))
    report = clean(ledger, store)
    assert (report.deleted, report.gone) == (0, 1)
    assert ("find", 1) in store.calls
    assert ids(ledger) == []


def test_moved_file_is_found_and_deleted():
    ledger, store = Ledger(), FakeFileStore({f"/alice/files/Music/my nc-voice-{HEX}.wav": (1, 0)})
    ledger.add(entry(1, 50, path=OURS))
    assert clean(ledger, store).deleted == 1
    assert store.files == {} and ids(ledger) == []


def test_moved_file_keeps_its_new_path_when_the_delete_fails():
    new_path = f"/alice/files/Music/my nc-voice-{HEX}.wav"
    ledger, store = Ledger(), FakeFileStore({new_path: (1, 0)})
    store.path_errors[new_path] = NetworkError("offline")
    ledger.add(entry(1, 50, path=OURS))
    assert clean(ledger, store).kept_for_retry == 1
    assert ledger.entries()[0].file_path == new_path


@pytest.mark.parametrize("path, is_dir, ledger_path", [
    ("/alice/files/Documents/thesis.odt", False, None),
    ("/alice/files/Documents/thesis.odt", False, f"{FOLDER}/1.wav"),  # no token in the ledger
    (f"/alice/files/nc-voice-{HEX[::-1]}.wav", False, None),
    (f"/alice/files/nc-voice-{HEX}", True, None),
    ("/alice/files/Photos", True, None),
])
def test_file_id_that_belongs_to_something_else_now_is_left_alone(path, is_dir, ledger_path):
    ledger, store = Ledger(), FakeFileStore()
    (store.dirs if is_dir else store.files)[path] = (1, 0)
    ledger.add(entry(1, 50, path=ledger_path or OURS))
    report = clean(ledger, store)
    assert (report.deleted, report.gone) == (0, 1)
    assert path in {**store.dirs, **store.files} and ids(ledger) == []


def test_entry_from_a_clock_that_was_ahead_expires_48_hours_from_now():
    ledger, path = Ledger(), f"{FOLDER}/1.wav"
    store = FakeFileStore({path: (1, 0)})
    ledger.add(entry(1, -24 * 365))
    ledger.add(entry(1, -24 * 365, user="bob"))
    clean(ledger, store)
    assert [e.created_at for e in ledger.entries()] == [NOW, NOW + 24 * 365 * HOUR]
    assert run_cleanup(ledger, store, server=SERVER, user_id=USER, now=NOW + 48 * HOUR).deleted == 1
    assert store.files == {}


def test_network_and_server_errors_keep_only_the_failed_entry():
    ledger = Ledger()
    store = FakeFileStore({f"{FOLDER}/{i}.wav": (i, 0) for i in (1, 2, 3)})
    store.path_errors = {f"{FOLDER}/1.wav": NetworkError("x"), f"{FOLDER}/2.wav": ServerError("x")}
    for i in (1, 2, 3):
        ledger.add(entry(i, 50))
    report = clean(ledger, store)
    assert (report.deleted, report.kept_for_retry) == (1, 2)
    assert ids(ledger) == [1, 2]
    store.path_errors = {}
    assert clean(ledger, store).deleted == 2


def test_auth_error_stops_at_once():
    ledger, store = Ledger(), FakeFileStore()
    store.fail_auth()
    ledger.add(entry(1, 50))
    ledger.add(entry(2, 50))
    report = clean(ledger, store, scan_folder=True)
    assert report.aborted_auth
    assert len(store.calls) == 1
    assert ids(ledger) == [1, 2]


def test_other_accounts_are_untouched():
    ledger = Ledger()
    ledger.add(entry(1, 99, user="bob"))
    ledger.add(entry(2, 99, server="https://other"))
    store = FakeFileStore({f"{FOLDER}/1.wav": (1, 0), f"{FOLDER}/2.wav": (2, 0)})
    clean(ledger, store)
    assert store.calls == []
    assert ids(ledger) == [1, 2]


def test_entry_added_during_the_run_is_not_lost():
    ledger = Ledger()
    path = f"{FOLDER}/1.wav"
    store = FakeFileStore({path: (1, 0)})
    ledger.add(entry(1, 50))

    def upload_finishes():  # from another thread, so a lock held during the call would deadlock
        thread = threading.Thread(target=ledger.add, args=(entry(2, 0),))
        thread.start()
        thread.join(5)
        assert not thread.is_alive(), "the ledger lock is held during a network call"

    store.hooks[path] = upload_finishes
    assert clean(ledger, store).deleted == 1
    assert ids(ledger) == [2]


def test_orphan_scan_deletes_only_our_old_uploads():
    old, young = NOW - 49 * HOUR, NOW - 47 * HOUR
    stamp = "2026-12-20_10.11.12 "
    ours = f"{FOLDER}/{stamp}nc-voice-{HEX}.wav"
    keep = {
        f"{FOLDER}/notes.wav": (2, old),
        f"{FOLDER}/{stamp}nc-voice-{HEX[::-1]}.wav": (3, young),
        f"{FOLDER}/nc-voice-{HEX}.wav": (4, old),  # no date prefix
        f"{FOLDER}/{stamp}nc-voice-{HEX}.wav.txt": (5, old),
        f"{FOLDER}/{stamp}nc-voice-{HEX[:-1]}.wav": (6, old),
        f"{FOLDER}/{stamp}recording.wav": (7, old),
        f"{FOLDER}/copy {stamp}nc-voice-{HEX}.wav": (8, old),
    }
    store = FakeFileStore({ours: (1, old), **keep})
    store.dirs[f"{FOLDER}/{stamp}nc-voice-{HEX}.ogg"] = (9, old)
    report = clean(Ledger(), store, scan_folder=True)
    assert report.orphans_deleted == 1
    assert store.files == keep
    assert [c for c in store.calls if c[0] == "delete"] == [("delete", ours)]


def test_orphan_scan_leaves_tracked_files_to_the_ledger():
    path = f"{FOLDER}/2026-12-20_10.11.12 nc-voice-{HEX}.wav"
    store = FakeFileStore({path: (1, NOW - 49 * HOUR)})  # server clock is behind
    ledger = Ledger()
    ledger.add(entry(1, 47, path=path))
    assert clean(ledger, store, scan_folder=True).orphans_deleted == 0
    assert path in store.files


def test_orphan_scan_errors_are_ignored():
    store = FakeFileStore()
    store.fail_network()
    report = clean(Ledger(), store, scan_folder=True)
    assert (report.orphans_deleted, report.aborted_auth) == (0, False)
    store.fail_auth()
    assert clean(Ledger(), store, scan_folder=True).aborted_auth


# --- CleanupService ---------------------------------------------------------------------


def scans(store):
    return sum(1 for call in store.calls if call[0] == "list_folder")


def test_service_scans_the_folder_now_and_every_interval():
    ledger, store, scheduler, runner = Ledger(), FakeFileStore(), FakeScheduler(), ImmediateRunner()
    now = [NOW]
    service = CleanupService(ledger, runner, scheduler, clock=lambda: now[0])
    ledger.add(entry(1, 47))
    store.files[f"{FOLDER}/1.wav"] = (1, 0)
    service.start(store, SERVER, USER)
    assert (runner.submitted, scans(store), ids(ledger)) == (1, 1, [1])
    now[0] += 2 * HOUR
    scheduler.advance(config.RETENTION.cleanup_interval_s * 1000 - 1)
    assert runner.submitted == 1
    scheduler.advance(1)
    assert (runner.submitted, scans(store), ids(ledger)) == (2, 2, [])
    service.stop()
    scheduler.advance(10 * HOUR * 1000)
    service.run_now()
    assert runner.submitted == 2


def test_recording_missing_in_the_ledger_is_deleted_without_a_restart():
    store, scheduler, now = FakeFileStore({OURS: (1, NOW - 47 * HOUR)}), FakeScheduler(), [NOW]
    service = CleanupService(Ledger(), ImmediateRunner(), scheduler, clock=lambda: now[0])
    service.start(store, SERVER, USER)
    assert store.files
    now[0] += 2 * HOUR
    scheduler.advance(config.RETENTION.cleanup_interval_s * 1000)
    assert store.files == {}


def test_service_never_overlaps():
    scheduler, runner = FakeScheduler(), DeferredRunner()
    service = CleanupService(Ledger(), runner, scheduler, clock=lambda: NOW)
    service.start(FakeFileStore(), SERVER, USER)
    scheduler.advance(3 * config.RETENTION.cleanup_interval_s * 1000)
    service.run_now()
    assert runner.pending == 1
    runner.run_next()
    service.run_now()
    assert runner.pending == 1


def test_service_runs_the_new_account_after_the_old_job():
    scheduler, runner, first, second = FakeScheduler(), DeferredRunner(), FakeFileStore(), FakeFileStore()
    service = CleanupService(Ledger(), runner, scheduler, clock=lambda: NOW)
    service.start(first, SERVER, USER)
    service.start(second, SERVER, "bob")
    assert runner.pending == 1
    runner.run_all()
    assert (scans(first), scans(second)) == (1, 1)
    assert scheduler.pending == 1


def test_service_reports_an_auth_error_once_and_tries_again_later():
    scheduler, runner, store, calls = FakeScheduler(), ImmediateRunner(), FakeFileStore(), []
    store.fail_auth()
    service = CleanupService(Ledger(), runner, scheduler, clock=lambda: NOW)
    service.start(store, SERVER, USER, on_auth_error=lambda: calls.append(1))
    scheduler.advance(10 * HOUR * 1000)  # few tries: the server slows down clients with failed logins
    assert (calls, runner.submitted, scheduler.pending) == ([1], 3, 1)
    store.error = None
    scheduler.advance(2 * HOUR * 1000)
    assert runner.submitted == 4
    scheduler.advance(config.RETENTION.cleanup_interval_s * 1000)  # back to normal
    assert (calls, runner.submitted) == ([1], 5)
    store.fail_auth()
    scheduler.advance(config.RETENTION.cleanup_interval_s * 1000)
    assert (calls, runner.submitted) == ([1, 1], 6)


def test_auth_error_after_logout_is_not_reported():
    scheduler, runner, store, calls = FakeScheduler(), DeferredRunner(), FakeFileStore(), []
    store.fail_auth()
    service = CleanupService(Ledger(), runner, scheduler, clock=lambda: NOW)
    service.start(store, SERVER, USER, on_auth_error=lambda: calls.append(1))
    service.stop()
    runner.run_all()
    assert calls == []


def test_service_continues_after_an_unexpected_error(caplog):
    scheduler, runner, store = FakeScheduler(), ImmediateRunner(), FakeFileStore()
    store.error = RuntimeError("bug")
    service = CleanupService(Ledger(), runner, scheduler, clock=lambda: NOW)
    service.start(store, SERVER, USER)
    assert "Cleanup failed" in caplog.text
    scheduler.advance(config.RETENTION.cleanup_interval_s * 1000)
    assert runner.submitted == 2
