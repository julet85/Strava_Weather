"""
Processed-activity tracker.

Strava may re-deliver a webhook event (e.g., on transient failures). We want
to avoid appending a second summary block to an activity we've already
processed. Even though the enrichment logic itself replaces any existing
block (so it's idempotent in content), tracking processed IDs lets us skip
unnecessary API calls and provides a clear audit trail.

This is deliberately a tiny JSON file rather than SQLite. With env-vars-only
config and a single athlete, a database would be overkill.
"""

from __future__ import annotations

import json
import logging
import os
import threading
from pathlib import Path

logger = logging.getLogger(__name__)


class ProcessedStore:
    """Thread-safe persistent set of processed activity IDs."""

    def __init__(self, path: str, max_entries: int = 1000) -> None:
        self._path = Path(path)
        # Cap the file so it doesn't grow unbounded over years of riding.
        self._max_entries = max_entries
        self._lock = threading.Lock()
        self._ids: list[int] = self._load()

    def _load(self) -> list[int]:
        if not self._path.exists():
            return []
        try:
            with self._path.open("r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, list):
                return [int(x) for x in data]
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            # A corrupt state file should not take the service down. Log
            # loudly and start fresh.
            logger.warning("Could not read state file %s: %s", self._path, exc)
        return []

    def _save_locked(self) -> None:
        """Persist the list to disk. Caller must hold the lock."""
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._path.with_suffix(self._path.suffix + ".tmp")
            with tmp.open("w", encoding="utf-8") as f:
                json.dump(self._ids, f)
            os.replace(tmp, self._path)
        except OSError as exc:
            # Best-effort: if the volume is read-only or full, log and move on.
            logger.warning("Could not write state file %s: %s", self._path, exc)

    def contains(self, activity_id: int) -> bool:
        with self._lock:
            return activity_id in self._ids

    def add(self, activity_id: int) -> None:
        with self._lock:
            if activity_id in self._ids:
                return
            self._ids.append(activity_id)
            # Trim from the front (oldest) if over the cap.
            if len(self._ids) > self._max_entries:
                self._ids = self._ids[-self._max_entries:]
            self._save_locked()
