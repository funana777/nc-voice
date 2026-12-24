# SPDX-License-Identifier: AGPL-3.0-or-later
"""Deletes the app's own uploaded recordings after 48 hours.

The ledger remembers every upload. A folder scan in every run also finds our own
recordings that the ledger missed (for example after a crash).
"""

from __future__ import annotations

import dataclasses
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
        self._replace(file_id, server, user_id, file_path=new_path)

    def update_created_at(self, file_id: int, server: str, user_id: str, created_at: float) -> None:
        """Correct a time that was taken from a wrong clock."""
        self._replace(file_id, server, user_id, created_at=created_at)

    def _replace(self, file_id: int, server: str, user_id: str, **changes: Any) -> None:
        with self._lock:
            self._write([
                dataclasses.replace(e, **changes) if self._same(e, file_id, server, user_id) else e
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


def _upload_token(file_path: str, retention: RetentionDesign) -> str | None:
    """The unique part "nc-voice-<32 hex>" of a recording's name."""
    name = file_path.rpartition("/")[2]
    match = re.search(re.escape(retention.upload_name_prefix) + r"[0-9a-f]{32}", name)
    return match[0] if match else None


def _delete_entry(ledger: Ledger, store: FileStore, entry: LedgerEntry, retention: RetentionDesign) -> DeleteOutcome:
    """Delete one recording, also if the user moved it.

    A file id alone does not prove that a file is ours: after a restored backup or a
    new installation the server gives old ids to other files. So the name must match too.
    """
    if store.delete_node_path(entry.file_path) is DeleteOutcome.DELETED:
        return DeleteOutcome.DELETED
    found = store.find_node(entry.file_id)
    if found is None:
        return DeleteOutcome.GONE
    token = _upload_token(entry.file_path, retention)
    if found.is_dir or token is None or _upload_token(found.file_path, retention) != token:
        log.warning("File %d is not our recording any more; it is left alone", entry.file_id)
        return DeleteOutcome.GONE
    ledger.update_path(entry.file_id, entry.server, entry.user_id, found.file_path)
    return store.delete_node_path(found.file_path)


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
            if (entry.server, entry.user_id) != (server, user_id):
                continue
            if entry.created_at > now:  # the clock was ahead: the 48 hours start now
                ledger.update_created_at(entry.file_id, server, user_id, now)
            if entry.created_at > cutoff:
                continue
            try:
                outcome = _delete_entry(ledger, store, entry, retention)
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
        self._auth_refused = False  # the last run ended with a 401

    def start(self, store: FileStore, server: str, user_id: str,
              on_auth_error: Callable[[], None] | None = None) -> None:
        """Run now and then every cleanup_interval_s."""
        self.stop()
        self._account = (store, server, user_id)
        self._on_auth_error = on_auth_error
        self._run_every(self._retention.cleanup_interval_s)
        self.run_now()

    def stop(self) -> None:
        """No more runs. A job that is already running finishes silently."""
        self._generation += 1
        self._account = None
        self._on_auth_error = None
        self._auth_refused = False
        if self._timer is not None:
            self._scheduler.cancel(self._timer)
            self._timer = None

    def _run_every(self, seconds: int) -> None:
        if self._timer is not None:
            self._scheduler.cancel(self._timer)
        self._timer = self._scheduler.call_every(seconds, self.run_now)

    def run_now(self) -> None:
        """Start one run, unless one is still running or no account is set."""
        if self._running or self._account is None:
            return
        store, server, user_id = self._account
        generation = self._generation
        self._running = True
        # Every run scans the folder: a recording that the ledger missed may still be too
        # young now, or the server may be unreachable.
        self._runner.submit(
            lambda: run_cleanup(self._ledger, store, server=server, user_id=user_id, now=self._clock(),
                                retention=self._retention, scan_folder=True),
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
            self.run_now()  # start() may have been called while the old job was running
            return
        if report is None or report.aborted_auth == self._auth_refused:
            return
        # A 401 can pass, for example when the server's user directory is down for a moment.
        # So keep trying, but rarely, and tell the user only the first time.
        self._auth_refused = report.aborted_auth
        self._run_every(self._retention.auth_retry_s if self._auth_refused else self._retention.cleanup_interval_s)
        if self._auth_refused and self._on_auth_error is not None:
            self._on_auth_error()
