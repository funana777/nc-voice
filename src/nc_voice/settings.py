# SPDX-License-Identifier: AGPL-3.0-or-later
"""Non-secret settings in settings.json. The app password lives only in the keyring."""

from __future__ import annotations

import dataclasses
import json
import logging
import threading
from pathlib import Path

from . import config
from .types import Settings

log = logging.getLogger(__name__)

# Settings field -> (JSON key, type)
_FIELDS: dict[str, tuple[str, type]] = {
    "server": ("server", str),
    "login_name": ("loginName", str),
    "user_id": ("userId", str),
    "ca_file": ("caFile", str),
    "wake_word_enabled": ("wakeWordEnabled", bool),
    "say_phrases": ("sayPhrases", bool),
}
_FORBIDDEN_KEYS = {"apppassword", "app_password"}


class SettingsStore:
    """Loads and saves Settings. Thread-safe."""

    def __init__(self, path: Path | None = None) -> None:
        """Default path: config.settings_path()."""
        self._path = path or config.settings_path()
        self._lock = threading.RLock()

    def load(self) -> Settings:
        """Read the file. A missing or corrupt file gives the defaults."""
        with self._lock:
            try:
                data = json.loads(self._path.read_text(encoding="utf-8"))
            except FileNotFoundError:
                return Settings()
            except (OSError, ValueError) as exc:
                # Only the type: a JSON or decoding error can quote file content.
                log.warning("Cannot read settings, using defaults (%s)", type(exc).__name__)
                return Settings()
        if not isinstance(data, dict):
            log.warning("Settings file is not a JSON object, using defaults")
            return Settings()
        values = {}
        for field, (key, kind) in _FIELDS.items():
            value = data.get(key)
            if value is None:
                continue
            if isinstance(value, kind):
                values[field] = value
            else:
                log.warning("Ignoring setting %s: wrong type", key)
        return Settings(**values)

    def save(self, settings: Settings) -> None:
        """Write atomically with mode 0600."""
        self._write({key: getattr(settings, field) for field, (key, _) in _FIELDS.items()})

    def update(self, **changes: object) -> Settings:
        """Change some fields and save. Returns the new settings."""
        with self._lock:
            settings = dataclasses.replace(self.load(), **changes)
            self.save(settings)
            return settings

    def clear_account(self) -> Settings:
        """Forget the account; keep the other settings."""
        return self.update(server=None, login_name=None, user_id=None)

    def _write(self, data: dict[str, object]) -> None:
        if any(key.lower() in _FORBIDDEN_KEYS for key in data):
            raise ValueError("the app password must never be written to the settings file")
        with self._lock:
            config.write_private_file(self._path, json.dumps(data, indent=2) + "\n")
