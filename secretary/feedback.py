"""Draft corrections: what the reply LLM suggested vs. what the owner actually sent.

Bot-owned, append-only JSONL at state/feedback.jsonl (agent/CONTRACT.md §1). One line per correction:
  {"ts": <unix>, "contact_id": <id>, "draft_id": <id>, "kind": "edited"|"manual",
   "suggested": "<draft text>", "actual": "<owner's text>"}
  edited -> the owner pressed Edit and sent their own version of the draft;
  manual -> the owner ignored the open draft and answered in the chat themselves.
Near-identical pairs are not recorded (an unchanged Send teaches nothing). Message text lives here and
not in bot.db, which holds metadata only.
"""
from __future__ import annotations

import json
import logging
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from rapidfuzz import fuzz

log = logging.getLogger(__name__)

SAME_RATIO = 95          # rapidfuzz ratio at/above which suggestion and actual count as the same
TEXT_MAX = 2000          # stored characters per side
KINDS = ("edited", "manual")


@dataclass
class Correction:
    ts: float
    contact_id: int
    draft_id: int
    kind: str
    suggested: str
    actual: str


def _norm(text: str) -> str:
    return " ".join((text or "").split())


def same_text(a: str, b: str) -> bool:
    a, b = _norm(a), _norm(b)
    return a == b or fuzz.ratio(a, b) >= SAME_RATIO


class FeedbackLog:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self._lock = threading.Lock()
        self._cache: list[Correction] | None = None
        self._mtime: float | None = None

    def add(self, contact_id: int, draft_id: int, kind: str, suggested: str, actual: str) -> bool:
        """Append a correction. Returns False (and writes nothing) if empty or near-identical."""
        if kind not in KINDS:
            raise ValueError(f"unknown correction kind {kind!r}")
        suggested, actual = (suggested or "").strip(), (actual or "").strip()
        if not suggested or not actual or same_text(suggested, actual):
            return False
        rec = {"ts": round(time.time(), 3), "contact_id": int(contact_id), "draft_id": int(draft_id),
               "kind": kind, "suggested": suggested[:TEXT_MAX], "actual": actual[:TEXT_MAX]}
        line = json.dumps(rec, ensure_ascii=False) + "\n"
        try:
            with self._lock:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                with self.path.open("a", encoding="utf-8", newline="\n") as f:
                    f.write(line)
                self._cache = None
        except OSError:
            log.warning("cannot write %s", self.path, exc_info=True)
            return False
        return True

    def all(self) -> list[Correction]:
        """All corrections, oldest first (cached until the file changes; bad lines are skipped)."""
        try:
            mtime = self.path.stat().st_mtime
        except FileNotFoundError:
            return []
        with self._lock:
            if self._cache is not None and self._mtime == mtime:
                return self._cache
            out: list[Correction] = []
            try:
                text = self.path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                log.warning("cannot read %s", self.path, exc_info=True)
                return []
            for raw in text.splitlines():
                try:
                    d = json.loads(raw)
                    out.append(Correction(float(d["ts"]), int(d["contact_id"]), int(d.get("draft_id", 0)),
                                          str(d["kind"]), str(d["suggested"]), str(d["actual"])))
                except (ValueError, KeyError, TypeError):
                    continue
            self._cache, self._mtime = out, mtime
            return out

    def recent(self, contact_id: int | None = None, n: int = 5) -> list[Correction]:
        """Newest first; only this contact's when contact_id is given."""
        if n <= 0:
            return []
        items = [c for c in reversed(self.all()) if contact_id is None or c.contact_id == contact_id]
        return items[:n]
