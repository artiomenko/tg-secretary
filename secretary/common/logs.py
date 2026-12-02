"""Logging setup shared by the bot and the LLM router (no aiogram import here)."""
from __future__ import annotations

import contextlib
import logging
import logging.handlers
import os
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any


class SafeRotatingFileHandler(logging.handlers.RotatingFileHandler):
    """RotatingFileHandler that survives a failed rollover (Windows: another process holds the log
    open, so the rename fails). Keeps appending to the current file and retries the rotation after
    the file grew by another maxBytes/10 or `retry_seconds` passed."""

    retry_seconds = 60.0

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._retry_at = 0.0          # monotonic time before which no new attempt is made ...
        self._retry_size = 0          # ... unless the file reached this size

    def _size(self) -> int:
        try:
            return os.path.getsize(self.baseFilename)
        except OSError:
            return 0

    def doRollover(self) -> None:
        if self._retry_at and time.monotonic() < self._retry_at and self._size() < self._retry_size:
            return
        try:
            super().doRollover()
            self._retry_at = 0.0
        except OSError as e:
            self._retry_at = time.monotonic() + self.retry_seconds
            self._retry_size = self._size() + max(int(self.maxBytes // 10), 1)
            if self.stream is None or getattr(self.stream, "closed", False):
                self.stream = self._open()
            with contextlib.suppress(Exception):
                self.stream.write(f"{datetime.now():%Y-%m-%d %H:%M:%S} WARNING secretary: "
                                  f"log rotation postponed: {e}{self.terminator}")


def setup_file_logging(path: Path) -> None:
    """Root logger -> `path` (1 MB x 3, rotation-safe) + stderr when there is one. Idempotent."""
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s", "%Y-%m-%d %H:%M:%S")
    for h in list(root.handlers):
        if getattr(h, "_secretary", False):
            root.removeHandler(h)
            h.close()
    path.parent.mkdir(parents=True, exist_ok=True)
    handlers: list[logging.Handler] = [
        SafeRotatingFileHandler(path, maxBytes=1_000_000, backupCount=3, encoding="utf-8")]
    if sys.stderr is not None:
        handlers.append(logging.StreamHandler(sys.stderr))
    for h in handlers:
        h.setFormatter(fmt)
        h._secretary = True  # type: ignore[attr-defined]
        root.addHandler(h)
