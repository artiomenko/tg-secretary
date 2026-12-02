"""INDEX.md generation (CONTRACT §5).  [INTERFACE — implemented by agent B]"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import threading
from datetime import datetime

from . import kb
from .common import mdfile
from .common.config import Paths
from .history import HistoryStore
from .store import BotDB

log = logging.getLogger(__name__)

DASH = "—"


def _cell(text: str) -> str:
    return " ".join(str(text).split()).replace("|", "\\|")


def _fmt_ts(ts: float) -> str:
    if not ts:
        return DASH
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")


def render_index(db: BotDB, paths: Paths, history: HistoryStore, journal_seq: int) -> str:
    """Build INDEX.md text exactly as in CONTRACT §5 (uses kb.read_agent_state for agent seq and
    summarized_through; db.count_after for Unsummarized; latest month of history for the link;
    card link only if the card file exists). Pipe characters in names are escaped."""
    state = kb.read_agent_state(paths)
    now = datetime.now().strftime("%Y-%m-%d %H:%M")
    out = [
        "# Contacts index",
        f"_Updated {now} · journal seq {journal_seq} · agent seq {state.journal_seq}_",
        "",
        "| Contact | ID | Mode | Last message | Unsummarized | History | Card |",
        "|---|---|---|---|---|---|---|",
    ]
    for c in db.list_contacts():          # newest activity first
        label = _cell(c.name)
        if c.username:
            label += f" (@{_cell(c.username)})"
        cid = c.tg_id
        unsummarized = db.count_after(cid, state.summarized_for(cid))
        months = history.months(cid)
        hist = f"[{months[-1]}]({paths.rel(paths.history_file(cid, months[-1]))})" if months else DASH
        card_path = paths.card(cid)
        card = f"[card]({paths.rel(card_path)})" if card_path.exists() else DASH
        out.append(f"| {label} | {cid} | {c.mode} | {_fmt_ts(c.last_msg_ts)} | {unsummarized} | {hist} | {card} |")
    return "\n".join(out) + "\n"


class IndexWriter:
    """Debounced INDEX.md writer: mark_dirty() is cheap; run() rewrites at most every
    `interval` seconds when dirty (atomic write) in a worker thread. flush() writes immediately if
    dirty; it is serialized by a lock, so run()'s threaded flush and a direct flush never overlap."""

    def __init__(self, db: BotDB, paths: Paths, history: HistoryStore, journal_seq_getter, interval: float):
        self.db = db
        self.paths = paths
        self.history = history
        self.journal_seq_getter = journal_seq_getter
        self.interval = max(float(interval), 0.01)
        self._dirty = True          # write once at startup so INDEX.md reflects the current state
        self.writes = 0
        self._lock = threading.Lock()

    @property
    def dirty(self) -> bool:
        return self._dirty

    def mark_dirty(self) -> None:
        self._dirty = True

    def flush(self) -> None:
        with self._lock:
            if not self._dirty:
                return
            self._dirty = False
            try:
                text = render_index(self.db, self.paths, self.history, int(self.journal_seq_getter()))
                mdfile.write_atomic(self.paths.index_md, text)
                self.writes += 1
            except Exception:
                self._dirty = True
                log.exception("failed to write %s", self.paths.index_md)

    async def run(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=self.interval)
            if self._dirty:
                await asyncio.to_thread(self.flush)
