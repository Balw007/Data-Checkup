"""Limits, sized for a 512 MB server. Override any with an environment variable."""
from __future__ import annotations

import os


def _positive_int(name: str, default: int) -> int:
    value = int(os.environ.get(name, default))
    if value < 1:
        raise ValueError(f"{name} must be at least 1.")
    return value


# Largest file a visitor can upload.
MAX_UPLOAD_MB = _positive_int("MAX_UPLOAD_MB", 5)
# Small files can expand enormously, so the opened table is limited as well.
MAX_EXPANDED_MB = _positive_int("MAX_EXPANDED_MB", 50)
MAX_CELLS = _positive_int("MAX_CELLS", 1_000_000)
MAX_COLUMNS = _positive_int("MAX_COLUMNS", 500)
# Memory for all stored datasets together; the oldest are dropped first.
MAX_STORED_MB = _positive_int("MAX_STORED_MB", 60)
MAX_DATASETS = _positive_int("MAX_DATASETS", 20)
RETENTION_MINUTES = _positive_int("RETENTION_MINUTES", 60)
# Uploads and downloads processed at once, and how many may be running or waiting.
ANALYSIS_WORKERS = _positive_int("ANALYSIS_WORKERS", 1)
MAX_PENDING = _positive_int("MAX_PENDING", 6)
