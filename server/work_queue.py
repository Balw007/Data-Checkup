"""Runs heavy work away from the event loop, a little at a time."""
from __future__ import annotations

import asyncio
import logging
import os
import threading
import traceback
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable

from fastapi import HTTPException

logger = logging.getLogger("uvicorn.error")

BUSY = "DataCheckup is busy right now. Please try again in a minute."
UNEXPECTED = "Something unexpected went wrong with this file. It has not been kept."


def _guarded(fn: Callable, *args: Any) -> Any:
    """Turn unforeseen errors into a clear message, logged without anyone's data."""
    try:
        return fn(*args)
    except HTTPException:
        raise
    except Exception as exc:
        # The exception's own message is left out, because it may quote cell values.
        frames = traceback.extract_tb(exc.__traceback__)
        where = " > ".join(f"{os.path.basename(f.filename)}:{f.lineno}" for f in frames[-6:])
        logger.error("Unexpected %s in %s at %s", type(exc).__name__, fn.__name__, where)
        raise HTTPException(500, UNEXPECTED) from None


class WorkQueue:
    """A few worker threads, and a firm limit on how much may wait for them."""

    def __init__(self, workers: int, max_pending: int, name: str) -> None:
        self._pool = ThreadPoolExecutor(workers, thread_name_prefix=name)
        self._max_pending = max_pending
        self._pending = 0
        self._lock = threading.Lock()

    def _done(self, _: Any) -> None:
        with self._lock:
            self._pending -= 1

    async def run(self, fn: Callable, *args: Any) -> Any:
        with self._lock:
            if self._pending >= self._max_pending:
                raise HTTPException(503, BUSY, headers={"Retry-After": "30"})
            self._pending += 1
        future = self._pool.submit(_guarded, fn, *args)
        future.add_done_callback(self._done)
        return await asyncio.wrap_future(future)
