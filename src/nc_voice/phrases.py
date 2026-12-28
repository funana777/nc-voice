# SPDX-License-Identifier: AGPL-3.0-or-later
"""The short phrases that the app says while the user waits.

The user's own server speaks them once, in the background. The sound files stay on this
computer, so playing one needs no server. No gi: the TaskRunner is injected.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import Callable

from . import config
from .types import (
    GenerationTimeout,
    OperationCancelled,
    Phrase,
    PhraseDesign,
    SpeechMaker,
    TaskFailedError,
    TaskRunner,
)

log = logging.getLogger(__name__)


class PhraseCache:
    """Sound files of the phrases, for one account at a time. MAIN THREAD API."""

    def __init__(self, runner: TaskRunner, *, design: PhraseDesign = config.PHRASES,
                 clock: Callable[[], float] = time.time) -> None:
        self._runner = runner
        self._design = design
        self._clock = clock
        self._folder = config.phrases_dir()
        self._account: tuple[str, str] | None = None  # None: no phrases
        self._last: dict[Phrase, str] = {}
        self._cancel = threading.Event()  # of the newest job
        # A job writes only while it holds this lock and is not cancelled. So no file of
        # an old account appears after forget().
        self._lock = threading.Lock()

    def start(self, source: SpeechMaker, server: str, user_id: str) -> None:
        """Use the phrases of this account, and fetch missing and old ones in the background."""
        self.stop()
        self._account = account = (server, user_id)
        self._cancel = cancel = threading.Event()
        self._runner.submit(lambda: self._refresh(source, account, cancel), lambda _none: None, self._failed)

    def stop(self) -> None:
        """No phrases from now on. The files stay."""
        self._cancel.set()
        self._account = None

    def forget(self) -> None:
        """No phrases from now on, and delete all files."""
        self.stop()
        with self._lock:
            self._delete_files(keep=set())

    def pick(self, phrase: Phrase) -> Path | None:
        """The file to play now, or None. Never the same words twice in a row, if there is a choice."""
        if self._account is None:
            return None
        texts = self._design.texts[phrase]
        last = self._last.pop(phrase, None)
        after = texts.index(last) + 1 if last is not None else 0
        for text in (*texts[after:], *texts[:after]):
            path = self._path(self._account, text)
            if os.path.isfile(path) and (text != last or len(texts) == 1):
                self._last[phrase] = text
                return path
        return None

    def discard(self, path: Path, *, keep: bool = False) -> None:
        """This file could not be played: fetch it again at a later start.

        ``keep``: perhaps the file is good, so it is used until then."""
        try:
            if keep:
                os.utime(path, (0, 0))  # counts as old, see _is_fresh
            else:
                path.unlink(missing_ok=True)
        except OSError as exc:
            log.warning("Could not discard a phrase: %s", exc.strerror)

    # --- files and server ----------------------------------------------------

    def _path(self, account: tuple[str, str], text: str) -> Path:
        return self._folder / hashlib.sha256(json.dumps([*account, text]).encode()).hexdigest()

    def _refresh(self, source: SpeechMaker, account: tuple[str, str], cancel: threading.Event) -> None:
        """WORKER THREAD. One request after the other."""
        paths = {text: self._path(account, text) for texts in self._design.texts.values() for text in texts}
        with self._lock:
            self._check(cancel)
            self._delete_files(keep=set(paths.values()))  # of other accounts and older versions
        for text, path in paths.items():
            if self._is_fresh(path):
                continue
            try:
                data, _mime = source.make_speech(text, cancel)
            except (TaskFailedError, GenerationTimeout) as exc:
                log.warning("No sound for a phrase: %s", exc.detail)
                continue  # the server works, so the next phrase may succeed
            with self._lock:
                self._check(cancel)
                config.ensure_private_dirs(self._folder)
                config.write_private_file(path, data)

    def _is_fresh(self, path: Path) -> bool:
        try:
            age = self._clock() - path.stat().st_mtime
        except FileNotFoundError:
            return False
        return 0 <= age < self._design.max_age_s

    def _delete_files(self, keep: set[Path]) -> None:
        try:
            files = [path for path in self._folder.iterdir() if path not in keep]
        except FileNotFoundError:
            return
        except OSError as exc:
            log.warning("Could not read the folder of the phrases: %s", exc.strerror)
            return
        for path in files:
            self.discard(path)

    @staticmethod
    def _check(cancel: threading.Event) -> None:
        if cancel.is_set():
            raise OperationCancelled("the phrases are not needed any more")

    @staticmethod
    def _failed(exc: BaseException) -> None:
        if not isinstance(exc, OperationCancelled):
            log.warning("Could not fetch the phrases: %s", config.make_app_error(exc).detail)
