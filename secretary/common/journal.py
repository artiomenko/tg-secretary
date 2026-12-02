"""Append-only change journal (journal.jsonl).

See agent/CONTRACT.md §4. One compact JSON object per line (ensure_ascii=False),
`seq` strictly increasing by 1 starting at 1. Keys order: seq, ts, event, contact, then
file/msg (if given), then extras.
"""
from __future__ import annotations

import json
import os
import threading
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator

EVENTS = ("contact_new", "new", "edit", "delete", "rename", "mode_change", "sync_request",
          "import", "import_pending", "import_topics")

_CORE = ("seq", "ts", "event", "contact", "file", "msg")
_TAIL_BYTES = 64 * 1024
_BAD_LINE = (ValueError, KeyError, TypeError)


@dataclass
class JournalEvent:
    seq: int
    ts: str                      # ISO-8601 local time with offset, seconds precision
    event: str
    contact: str                 # contact id (Telegram user id as a string)
    file: str | None = None      # relative to data_dir, forward slashes
    msg: int | None = None
    extra: dict[str, Any] = field(default_factory=dict)

    def to_json(self) -> str:
        d: dict[str, Any] = {"seq": self.seq, "ts": self.ts, "event": self.event, "contact": self.contact}
        if self.file is not None:
            d["file"] = self.file
        if self.msg is not None:
            d["msg"] = self.msg
        d.update({k: v for k, v in self.extra.items() if k not in _CORE})
        return json.dumps(d, ensure_ascii=False, separators=(",", ":"))

    @classmethod
    def from_json(cls, line: str) -> "JournalEvent":
        d = json.loads(line)
        if not isinstance(d, dict):
            raise ValueError("journal line is not a JSON object")
        msg = d.get("msg")
        return cls(
            seq=int(d["seq"]),
            ts=str(d.get("ts", "")),
            event=str(d["event"]),
            contact=str(d.get("contact", "")),
            file=d.get("file"),
            msg=None if msg is None else int(msg),
            extra={k: v for k, v in d.items() if k not in _CORE},
        )


class Journal:
    def __init__(self, path: Path):
        """Determines last_seq by reading the tail of the file (efficient for large files);
        tolerates a trailing partial line (ignored) left by a crash."""
        self.path = Path(path)
        self._lock = threading.Lock()
        self._last_seq = self._scan_last_seq()

    def _scan_last_seq(self) -> int:
        try:
            with open(self.path, "rb") as f:
                size = f.seek(0, os.SEEK_END)
                start = max(0, size - _TAIL_BYTES)
                f.seek(start)
                chunk = f.read()
        except FileNotFoundError:
            return 0
        lines = chunk.split(b"\n")
        lines.pop()                 # text after the last '\n': empty or a crash-truncated line
        if start > 0 and lines:
            lines.pop(0)            # likely cut in the middle by the seek
        for raw in reversed(lines):
            try:
                return JournalEvent.from_json(raw.decode("utf-8")).seq
            except (*_BAD_LINE, UnicodeDecodeError):
                continue
        if start > 0:               # no valid line in the tail: fall back to a full scan
            last = 0
            for ev in self.read_from(0):
                last = ev.seq
            return last
        return 0

    @property
    def last_seq(self) -> int:
        return self._last_seq

    def append(self, event: str, contact: str, *, file: str | None = None, msg: int | None = None,
               **extra: Any) -> JournalEvent:
        """Validate event in EVENTS, assign seq=last_seq+1, write line, flush + fsync."""
        if event not in EVENTS:
            raise ValueError(f"unknown journal event {event!r}")
        with self._lock:
            ev = JournalEvent(
                seq=self._last_seq + 1,
                ts=datetime.now().astimezone().isoformat(timespec="seconds"),
                event=event, contact=contact, file=file, msg=msg, extra=dict(extra),
            )
            data = (ev.to_json() + "\n").encode("utf-8")
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with open(self.path, "a+b") as f:
                if f.seek(0, os.SEEK_END) > 0:
                    f.seek(-1, os.SEEK_END)
                    if f.read(1) != b"\n":       # terminate a partial line left by a crash
                        data = b"\n" + data
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            self._last_seq = ev.seq
            return ev

    def read_from(self, after_seq: int = 0) -> Iterator[JournalEvent]:
        """Yield events with seq > after_seq in order; skip malformed lines."""
        try:
            f = open(self.path, "r", encoding="utf-8", errors="replace")
        except FileNotFoundError:
            return
        with f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    ev = JournalEvent.from_json(line)
                except _BAD_LINE:
                    continue
                if ev.seq > after_seq:
                    yield ev
