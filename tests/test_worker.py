# SPDX-License-Identifier: AGPL-3.0-or-later
"""Worker and GLibScheduler on a real GLib main loop."""

import threading

import pytest

pytest.importorskip("gi")
from gi.repository import GLib  # noqa: E402

from nc_voice.worker import GLibScheduler, Worker, run_on_main  # noqa: E402


def run_loop(until, timeout_ms=5000):
    """Iterate the main context until ``until()`` is true."""
    context = GLib.MainContext.default()
    expired = []
    guard = GLib.timeout_add(timeout_ms, lambda: expired.append(1) or GLib.SOURCE_REMOVE)
    while not until() and not expired:
        context.iteration(True)
    assert not expired, "timeout"
    GLib.source_remove(guard)


@pytest.fixture
def worker():
    w = Worker(max_workers=2)
    yield w
    w.shutdown()


def test_result_is_delivered_on_the_main_thread(worker):
    seen = {}

    def job():
        seen["job"] = threading.current_thread().name
        return 42

    worker.submit(job, lambda r: seen.update(result=r, callback=threading.current_thread()),
                  lambda e: seen.update(error=e))
    assert "result" not in seen  # only the main loop delivers
    run_loop(lambda: "result" in seen or "error" in seen)
    assert seen["result"] == 42
    assert seen["job"].startswith("ncv-worker")
    assert seen["callback"] is threading.main_thread()


def test_posted_calls_run_on_the_main_thread_before_the_result(worker):
    seen = []

    def job():
        worker.post(lambda: seen.append(("posted", threading.current_thread())))
        return "result"

    worker.submit(job, lambda r: seen.append(r), seen.append)
    run_loop(lambda: "result" in seen)
    assert seen == [("posted", threading.main_thread()), "result"]


def test_exception_is_delivered_on_the_main_thread(worker):
    seen = []
    error = ValueError("boom")

    def job():
        raise error

    worker.submit(job, lambda r: seen.append(("done", r)),
                  lambda e: seen.append((e, threading.current_thread())))
    run_loop(lambda: seen)
    assert seen == [(error, threading.main_thread())]


def test_failing_callback_is_logged_and_does_not_call_on_error(worker, caplog):
    errors, later = [], []

    def bad(_):
        raise RuntimeError("callback bug")

    worker.submit(lambda: 1, bad, errors.append)
    run_loop(lambda: "callback bug" in caplog.text)
    worker.submit(lambda: 2, later.append, errors.append)
    run_loop(lambda: later)
    assert (errors, later) == ([], [2])


def test_submit_after_shutdown_reports_an_error(worker):
    worker.shutdown()
    errors = []
    worker.submit(lambda: 1, lambda r: pytest.fail("must not run"), errors.append)
    run_loop(lambda: errors)
    assert isinstance(errors[0], RuntimeError)


def test_run_on_main_runs_once_with_arguments():
    seen = []
    thread = threading.Thread(target=run_on_main, args=(lambda *a: seen.append((a, threading.current_thread())), 1, 2))
    thread.start()
    thread.join(5)
    run_loop(lambda: seen)
    while GLib.MainContext.default().iteration(False):
        pass
    assert seen == [((1, 2), threading.main_thread())]


def test_call_later_fires_once_and_cancel_works():
    scheduler, seen = GLibScheduler(), []
    cancelled = scheduler.call_later(5, lambda: seen.append("cancelled"))
    first = scheduler.call_later(5, lambda: seen.append("first"))
    scheduler.cancel(cancelled)
    scheduler.call_later(60, lambda: seen.append("last"))
    run_loop(lambda: "last" in seen)
    assert seen == ["first", "last"]
    scheduler.cancel(first)  # already fired: no GLib warning, no error
    scheduler.cancel(987654)


def test_call_every_repeats_until_cancelled_and_survives_errors(monkeypatch, caplog):
    # Real seconds would be slow: run the seconds timer with milliseconds.
    monkeypatch.setattr(GLib, "timeout_add_seconds", GLib.timeout_add)
    scheduler, seen = GLibScheduler(), []

    def tick():
        seen.append(1)
        if len(seen) == 1:
            raise RuntimeError("first tick fails")
        if len(seen) == 3:
            scheduler.cancel(handle)

    handle = scheduler.call_every(5, tick)
    run_loop(lambda: len(seen) >= 3)
    done = []
    scheduler.call_later(40, lambda: done.append(1))
    run_loop(lambda: done)
    assert len(seen) == 3
    assert "first tick fails" in caplog.text
