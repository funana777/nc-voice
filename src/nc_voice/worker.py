# SPDX-License-Identifier: AGPL-3.0-or-later
"""Background jobs and timers that report back on the GLib main loop."""

from __future__ import annotations

import logging
from concurrent.futures import ThreadPoolExecutor
from typing import Callable, TypeVar

from gi.repository import GLib

T = TypeVar("T")
log = logging.getLogger(__name__)


def _call_logged(fn: Callable[..., None], *args: object) -> None:
    try:
        fn(*args)
    except Exception:
        log.exception("Unhandled error in a main-loop callback")


def run_on_main(fn: Callable[..., None], *args: object) -> None:
    """Run ``fn(*args)`` once on the main loop. Safe to call from any thread."""

    def once() -> bool:
        _call_logged(fn, *args)
        return GLib.SOURCE_REMOVE

    GLib.idle_add(once)


class Worker:
    """Thread pool for blocking work (implements types.TaskRunner)."""

    def __init__(self, max_workers: int = 4) -> None:
        self._executor = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="ncv-worker")

    def submit(self, fn: Callable[[], T], on_done: Callable[[T], None],
               on_error: Callable[[BaseException], None]) -> None:
        """Run ``fn`` in the pool, then on_done(result) or on_error(exc) on the main loop."""

        def job() -> None:
            try:
                result = fn()
            except BaseException as exc:  # noqa: BLE001 - every failure must reach on_error
                run_on_main(on_error, exc)
            else:
                run_on_main(on_done, result)

        try:
            self._executor.submit(job)
        except RuntimeError as exc:  # already shut down
            run_on_main(on_error, exc)

    def post(self, fn: Callable[[], None]) -> None:
        """Run ``fn`` on the main loop, before the result of the job that calls this."""
        run_on_main(fn)

    def shutdown(self) -> None:
        """Drop queued jobs and do not wait for running ones."""
        self._executor.shutdown(wait=False, cancel_futures=True)


class GLibScheduler:
    """Main-loop timers (implements types.Scheduler). Main thread only."""

    def __init__(self) -> None:
        self._active: set[int] = set()

    def call_later(self, ms: int, fn: Callable[[], None]) -> int:
        """Run ``fn`` once after ``ms`` milliseconds."""

        def fire() -> bool:
            self._active.discard(handle)
            _call_logged(fn)
            return GLib.SOURCE_REMOVE

        handle = GLib.timeout_add(ms, fire)
        self._active.add(handle)
        return handle

    def call_every(self, seconds: int, fn: Callable[[], None]) -> int:
        """Run ``fn`` every ``seconds`` until cancelled."""

        def fire() -> bool:
            _call_logged(fn)
            return GLib.SOURCE_CONTINUE

        handle = GLib.timeout_add_seconds(seconds, fire)
        self._active.add(handle)
        return handle

    def cancel(self, handle: int) -> None:
        """Remove a pending timer. Unknown or finished handles are ignored."""
        if handle in self._active:
            self._active.discard(handle)
            GLib.source_remove(handle)
