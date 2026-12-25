"""In-memory dataset store.

Uploaded dataframes are kept in memory only, keyed by an unguessable id. They
are removed when the visitor deletes them, when they expire, or when the store
is full and they are the oldest. The store lives inside one process, so the app
must run with a single worker process.
"""
from __future__ import annotations

import threading
import time
import uuid
from dataclasses import dataclass, field

import pandas as pd

from datacheckup.config import MAX_DATASETS, MAX_STORED_MB, RETENTION_MINUTES
from datacheckup.findings import Finding


class DatasetTooLargeError(ValueError):
    """Raised when one dataset alone would exceed the whole store."""


@dataclass
class Entry:
    df: pd.DataFrame  # typed for analysis
    original: pd.DataFrame  # values exactly as uploaded, used for export
    filename: str
    size_bytes: int
    load_findings: list[Finding] = field(default_factory=list)
    created_at: float = field(default_factory=time.monotonic)


def size_bytes(df: pd.DataFrame, original: pd.DataFrame) -> int:
    """Memory used by both frames. Errs high where they share a column."""
    return int(sum(f.memory_usage(deep=True).sum() for f in (df, original)))


class DatasetStore:
    def __init__(
        self,
        max_bytes: int = MAX_STORED_MB * 1024 * 1024,
        max_datasets: int = MAX_DATASETS,
        expiry_seconds: float = RETENTION_MINUTES * 60,
    ) -> None:
        self.expiry_seconds = expiry_seconds
        self._max_bytes = max_bytes
        self._max_datasets = max_datasets
        self._entries: dict[str, Entry] = {}  # oldest first
        self._lock = threading.Lock()

    def __len__(self) -> int:
        return len(self._entries)

    def _evict_expired_locked(self) -> None:
        cutoff = time.monotonic() - self.expiry_seconds
        for key in [k for k, v in self._entries.items() if v.created_at <= cutoff]:
            del self._entries[key]

    def evict_expired(self) -> None:
        with self._lock:
            self._evict_expired_locked()

    def check_fits(self, df: pd.DataFrame, original: pd.DataFrame) -> int:
        size = size_bytes(df, original)
        if size > self._max_bytes:
            raise DatasetTooLargeError("This file is too large to analyze once opened.")
        return size

    def put(
        self,
        df: pd.DataFrame,
        original: pd.DataFrame,
        filename: str,
        load_findings: list[Finding] | None = None,
        upload_id: str | None = None,
    ) -> str:
        size = self.check_fits(df, original)
        upload_id = upload_id or uuid.uuid4().hex
        with self._lock:
            self._evict_expired_locked()
            used = sum(e.size_bytes for e in self._entries.values())
            while self._entries and (
                used + size > self._max_bytes or len(self._entries) >= self._max_datasets
            ):
                used -= self._entries.pop(next(iter(self._entries))).size_bytes
            self._entries[upload_id] = Entry(df, original, filename, size, load_findings or [])
        return upload_id

    def get(self, upload_id: str) -> Entry:
        with self._lock:
            self._evict_expired_locked()
            return self._entries[upload_id]

    def delete(self, upload_id: str) -> None:
        with self._lock:
            self._entries.pop(upload_id, None)


store = DatasetStore()
