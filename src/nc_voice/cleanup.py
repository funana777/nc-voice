# SPDX-License-Identifier: AGPL-3.0-or-later
"""Deletes the app's own uploaded recordings after 48 hours.

The ledger remembers every upload. A folder scan at start also finds our own
recordings that the ledger missed (for example after a crash).
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from pathlib import Path
from typing import Any, Callable, Iterable

from . import config
from .types import (
    AuthError,
    CleanupReport,
    DeleteOutcome,
    FileStore,
    LedgerEntry,
    LedgerKind,
    NCError,
    RetentionDesign,
    Scheduler,
    TaskRunner,
)

log = logging.getLogger(__name__)


def _entry_to_json(entry: LedgerEntry) -> dict[str, Any]:
    return {
        "kind": entry.kind.value,
        "fileId": entry.file_id,
        "filePath": entry.file_path,
        "createdAt": entry.created_at,
        "server": entry.server,
        "userId": entry.user_id,
    }


def _entry_from_json(data: dict[str, Any]) -> LedgerEntry:
    return LedgerEntry(
        kind=LedgerKind(data["kind"]),
        file_id=int(data["fileId"]),
        file_path=str(data["filePath"]),
        created_at=float(data["createdAt"]),
        server=str(data["server"]),
        user_id=str(data["userId"]),
    )


class Ledger:
    """Uploaded files that still have to be deleted, in a small JSON file.

    Thread-safe: one lock around every read-modify-write, so an upload that
    finishes during a cleanup run is never lost.
    """

    def __init__(self, path: Path | None = None) -> None:
        """Default path: config.ledger_path()."""
        self._path = path or config.ledger_path()
        self._lock = threading.Lock()

    def add(self, entry: LedgerEntry) -> None:
        """Remember an upload (replaces an entry for the same file)."""
        with self._lock:
            entries = [e for e in self._read() if not self._same(e, entry.file_id, entry.server, entry.user_id)]
            self._write([*entries, entry])

    def entries(self) -> list[LedgerEntry]:
        """All entries, of every account."""
        with self._lock:
            return self._read()

    def remove(self, file_ids: Iterable[int], server: str, user_id: str) -> None:
        """Forget files of one account."""
        ids = set(file_ids)
        with self._lock:
            entries = self._read()
            kept = [e for e in entries if not (e.file_id in ids and e.server == server and e.user_id == user_id)]
            if len(kept) != len(entries):
                self._write(kept)

    def update_path(self, file_id: int, server: str, user_id: str, new_path: str) -> None:
        """Store the new place of a file that the user moved."""
        with self._lock:
            self._write([
                LedgerEntry(e.kind, e.file_id, new_path, e.created_at, e.server, e.user_id)
                if self._same(e, file_id, server, user_id) else e
                for e in self._read()
            ])

    @staticmethod
    def _same(entry: LedgerEntry, file_id: int, server: str, user_id: str) -> bool:
        return (entry.file_id, entry.server, entry.user_id) == (file_id, server, user_id)

    # The lock is held for the two methods below.

    def _read(self) -> list[LedgerEntry]:
        try:
            items = json.loads(self._path.read_text(encoding="utf-8"))["entries"]
            return [_entry_from_json(item) for item in items]
        except FileNotFoundError:
            return []
        except (ValueError, KeyError, TypeError, AttributeError, OverflowError) as exc:
            backup = self._backup_path()
            self._path.rename(backup)
            log.warning("The list of recordings was corrupt (%s); moved to %s", type(exc).__name__, backup)
            return []

    def _backup_path(self) -> Path:
        stamp = int(time.time())
        while True:
            backup = self._path.with_name(f"{self._path.name}.corrupt-{stamp}")
            if not backup.exists():
                return backup
            stamp += 1

    def _write(self, entries: list[LedgerEntry]) -> None:
        data = {"version": 1, "entries": [_entry_to_json(e) for e in entries]}
        config.write_private_file(self._path, json.dumps(data, indent=2) + "\n")


def _orphan_pattern(retention: RetentionDesign) -> re.Pattern[str]:
    """Names of our own uploads: "<server date> nc-voice-<32 hex>.<ext>" (api-contract.md section 2)."""
    return re.compile(
        r"\d{4}-\d{2}-\d{2}_\d{2}\.\d{2}\.\d{2} "
        + re.escape(retention.upload_name_prefix)
        + r"[0-9a-f]{32}\.(wav|ogg|webm)",
        re.ASCII,
    )


def _delete_entry(ledger: Ledger, store: FileStore, entry: LedgerEntry) -> DeleteOutcome:
    """Delete one recording, also if the user moved it."""
    if store.delete_node_path(entry.file_path) is DeleteOutcome.DELETED:
        return DeleteOutcome.DELETED
    moved_to = store.find_node_path(entry.file_id)
    if moved_to is None:
        return DeleteOutcome.GONE
    ledger.update_path(entry.file_id, entry.server, entry.user_id, moved_to)
    return store.delete_node_path(moved_to)


def run_cleanup(ledger: Ledger, store: FileStore, *, server: str, user_id: str, now: float,
                retention: RetentionDesign = config.RETENTION, scan_folder: bool = False) -> CleanupReport:
    """Delete this account's recordings that are at least ``retention_s`` old. BLOCKING.

    Network and server errors keep the entry for the next run. A 401 stops the
    run at once (``aborted_auth``). Entries of other accounts are not touched.
    """
    report = CleanupReport()
    cutoff = now - retention.retention_s
    try:
        for entry in ledger.entries():
            if (entry.server, entry.user_id) != (server, user_id) or entry.created_at > cutoff:
                continue
            try:
                outcome = _delete_entry(ledger, store, entry)
            except AuthError:
                raise
            except NCError as exc:
                log.info("Recording %d not deleted yet (%s), will retry", entry.file_id, exc.kind.value)
                report.kept_for_retry += 1
                continue
            ledger.remove([entry.file_id], server, user_id)
            if outcome is DeleteOutcome.DELETED:
                report.deleted += 1
            else:
                report.gone += 1
        if scan_folder:
            _delete_orphans(ledger, store, server, user_id, cutoff, retention, report)
    except AuthError:
        log.warning("Cleanup stopped: the login is no longer valid")
        report.aborted_auth = True
    return report


def _delete_orphans(ledger: Ledger, store: FileStore, server: str, user_id: str, cutoff: float,
                    retention: RetentionDesign, report: CleanupReport) -> None:
    pattern = _orphan_pattern(retention)
    try:
        files = store.list_folder(store.assistant_folder_path())
    except AuthError:
        raise
    except NCError as exc:
        log.info("Could not look for old recordings in the Assistant folder (%s)", exc.kind.value)
        return
    # Read after the listing: every listed file that the ledger tracks is left to the ledger.
    tracked = {e.file_id for e in ledger.entries() if (e.server, e.user_id) == (server, user_id)}
    for file in files:
        name = file.file_path.rpartition("/")[2]
        if file.is_dir or file.file_id in tracked or file.last_modified > cutoff or not pattern.fullmatch(name):
            continue
        try:
            if store.delete_node_path(file.file_path) is DeleteOutcome.DELETED:
                report.orphans_deleted += 1
        except AuthError:
            raise
        except NCError as exc:
            log.info("Old recording not deleted (%s)", exc.kind.value)


class CleanupService:
    """Runs the cleanup at start and then regularly. MAIN THREAD."""

    def __init__(self, ledger: Ledger, runner: TaskRunner, scheduler: Scheduler,
                 retention: RetentionDesign = config.RETENTION, clock: Callable[[], float] = time.time) -> None:
        self._ledger = ledger
        self._runner = runner
        self._scheduler = scheduler
        self._retention = retention
        self._clock = clock
        self._account: tuple[FileStore, str, str] | None = None
        self._on_auth_error: Callable[[], None] | None = None
        self._timer: int | None = None
        self._generation = 0  # a result from before stop()/start() is not reported
        self._running = False
        self._scan_wanted = False  # the first run of an account scans the folder

    def start(self, store: FileStore, server: str, user_id: str,
              on_auth_error: Callable[[], None] | None = None) -> None:
        """Run now (with the folder scan) and then every cleanup_interval_s."""
        self.stop()
        self._account = (store, server, user_id)
        self._on_auth_error = on_auth_error
        self._scan_wanted = True
        self._timer = self._scheduler.call_every(self._retention.cleanup_interval_s, self.run_now)
        self.run_now()

    def stop(self) -> None:
        """No more runs. A job that is already running finishes silently."""
        self._generation += 1
        self._account = None
        self._on_auth_error = None
        self._scan_wanted = False
        if self._timer is not None:
            self._scheduler.cancel(self._timer)
            self._timer = None

    def run_now(self) -> None:
        """Start one run, unless one is still running or no account is set."""
        if self._running or self._account is None:
            return
        store, server, user_id = self._account
        scan_folder, self._scan_wanted = self._scan_wanted, False
        generation = self._generation
        self._running = True
        self._runner.submit(
            lambda: run_cleanup(self._ledger, store, server=server, user_id=user_id, now=self._clock(),
                                retention=self._retention, scan_folder=scan_folder),
            lambda report: self._finished(generation, report, None),
            lambda exc: self._finished(generation, None, exc),
        )

    def _finished(self, generation: int, report: CleanupReport | None, exc: BaseException | None) -> None:
        self._running = False
        if exc is not None:
            log.error("Cleanup failed", exc_info=exc)
        elif report is not None:
            log.info("Cleanup: %s", report)
        if generation != self._generation:
            if self._scan_wanted:  # start() was called while the old job was running
                self.run_now()
            return
        if report is not None and report.aborted_auth:
            on_auth_error = self._on_auth_error
            self.stop()  # every further run would fail until the user logs in again
            if on_auth_error is not None:
                on_auth_error()
