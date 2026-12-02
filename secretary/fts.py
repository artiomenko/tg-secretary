"""SQLite FTS5 search cache over kb/ (and optionally history/).

Rebuildable cache stored in state/bot.db (own tables: fts_files(path PK, mtime, size),
fts_chunks(rowid, path, kind, key, section) + fts5 virtual table with the chunk text).
Chunks: one per `## Section` for kb cards/topics (Profile..Recent; Timeline split into
groups of ~10 bullets), one per ~20 resolved messages for history files (if include_history).
Tokenizer: unicode61 remove_diacritics 2 (works for Cyrillic).
"""
from __future__ import annotations

import logging
import re
import sqlite3
import threading
from dataclasses import dataclass
from pathlib import Path

from .common import mdfile
from .common.config import Paths
from .history import parse_lines, resolve

log = logging.getLogger(__name__)

HISTORY_CHUNK = 20
TIMELINE_CHUNK = 10
MAX_QUERY_TERMS = 16

_SCHEMA = """
CREATE TABLE IF NOT EXISTS fts_files (path TEXT PRIMARY KEY, mtime INTEGER NOT NULL, size INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS fts_chunks (
    id INTEGER PRIMARY KEY,
    path TEXT NOT NULL,
    kind TEXT NOT NULL,
    key TEXT NOT NULL,
    section TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS fts_chunks_path ON fts_chunks (path);
"""
_FTS_TABLE = ("CREATE VIRTUAL TABLE IF NOT EXISTS fts_text USING fts5("
              "text, tokenize='unicode61 remove_diacritics 2')")

_COMMENT_RE = re.compile(r"<!--.*?-->", re.S)
_WORD_RE = re.compile(r"\w+", re.U)

STOPWORDS = frozenset("""
a an and are as at be but by can could do does for from had has have he her his how i if in into is it
its me my no not of on or our she so than that the their them then there these they this to too us was
we were what when where which who why will with would you your yes ok okay hi hello thanks please also
и в во не что он на я с со как а то все она так его но да ты к у же вы за бы по только ее её мне было
вот от меня еще ещё нет о из ему теперь когда даже ну вдруг ли если уже или ни быть был него до вас
нибудь опять уж вам ведь там потом себя ничего ей может они тут где есть надо ней для мы тебя их чем
была сам чтоб без будто чего раз тоже себе под будет ж тогда кто этот того потому этого какой совсем
ним здесь этом один почти мой тем чтобы нее сейчас были куда зачем всех никогда можно при наконец два
об другой хоть после над больше тот через эти нас про всего них какая много разве три эту моя впрочем
хорошо свою этой перед иногда лучше чуть том нельзя такой им более всегда конечно всю между это
привет спасибо пожалуйста здравствуйте добрый день
""".split())


@dataclass
class Hit:
    path: str          # relative to data_dir, forward slashes
    kind: str          # "contact" | "topic" | "history"
    key: str           # contact id (decimal string) for "contact"/"history", topic slug for "topic"
    section: str       # section heading, or "YYYY-MM #m<first>-#m<last>" for history chunks
    snippet: str       # fts5 snippet() with [ ] markers, ~30 tokens
    text: str          # full chunk text (callers trim to budget)
    score: float       # bm25, lower is better


def build_match(query: str) -> str:
    """Free text -> safe FTS5 MATCH expression ('' if nothing searchable).
    Only `\\w+` runs survive, each is double-quoted, so FTS5 syntax in the input is inert."""
    seen: list[str] = []
    for tok in _WORD_RE.findall(query or ""):
        tok = tok.lower().replace("_", " ").strip()
        if len(tok) < 2 or tok in STOPWORDS or tok.isdigit() and len(tok) < 3 or tok in seen:
            continue
        seen.append(tok)
        if len(seen) >= MAX_QUERY_TERMS:
            break
    parts = []
    for tok in seen:
        q = '"' + tok.replace('"', "") + '"'
        parts.append(q + "*" if len(tok) >= 4 else q)
    return " OR ".join(parts)


def _clean_body(text: str) -> str:
    text = _COMMENT_RE.sub("", text)
    return "\n".join(line.rstrip() for line in text.split("\n")).strip()


def _kb_chunks(text: str, kind: str) -> list[tuple[str, str]]:
    doc = mdfile.parse(text)
    meta = doc.meta or {}
    title = str(meta.get("name") or meta.get("title") or "")
    aliases = meta.get("aliases") or []
    header = title
    if isinstance(aliases, list) and aliases:
        header += " (" + ", ".join(str(a) for a in aliases) + ")"
    out: list[tuple[str, str]] = []
    for name, body in doc.sections.items():
        body = _clean_body(body)
        if not body:
            continue
        if kind == "topic" and name == "Timeline":
            lines = [ln for ln in body.split("\n") if ln.strip()]
            for i in range(0, len(lines), TIMELINE_CHUNK):
                part = "\n".join(lines[i:i + TIMELINE_CHUNK])
                out.append((name, f"{header} — {name}\n{part}" if header else part))
            continue
        out.append((name, f"{header} — {name}\n{body}" if header else body))
    return out


def _history_chunks(text: str, month: str) -> list[tuple[str, str]]:
    msgs = resolve(parse_lines(text))
    out: list[tuple[str, str]] = []
    for i in range(0, len(msgs), HISTORY_CHUNK):
        group = msgs[i:i + HISTORY_CHUNK]
        body = "\n".join(f"[{m.ts:%Y-%m-%d %H:%M}] {m.author}: {m.text}" for m in group)
        out.append((f"{month} #m{group[0].msg_id}-#m{group[-1].msg_id}", body))
    return out


class FtsIndex:
    """Thread-safe for "refresh() in a worker thread while the event loop calls search()":
    every use of the connection runs under an internal lock; refresh() takes it per file, so a
    search waits for at most one file's re-indexing. Concurrent refresh()/rebuild() calls are
    serialized. Prefer FtsIndex.open(db_path, paths) so the index has its own sqlite connection."""

    def __init__(self, conn: sqlite3.Connection, paths: Paths, *, include_history: bool = True):
        """Create tables if missing. Verify FTS5 availability (raise RuntimeError with a clear message)."""
        self.conn = conn
        self.paths = paths
        self.include_history = include_history
        self._lock = threading.RLock()          # guards every use of self.conn
        self._refresh_lock = threading.Lock()   # serializes refresh()/rebuild()
        self._owns_conn = False
        try:
            with self._lock:
                cols = {r[1] for r in conn.execute("PRAGMA table_info(fts_chunks)")}
                if cols and "key" not in cols:      # pre-v2 cache keyed by slug: rebuildable, drop it
                    conn.executescript("DROP TABLE IF EXISTS fts_chunks; DROP TABLE IF EXISTS fts_files; "
                                       "DROP TABLE IF EXISTS fts_text;")
                conn.executescript(_SCHEMA)
                conn.execute(_FTS_TABLE)
        except sqlite3.OperationalError as e:
            if "fts5" in str(e).lower():
                raise RuntimeError(
                    f"SQLite FTS5 is not available in this Python build (sqlite {sqlite3.sqlite_version}): {e}"
                ) from e
            raise

    @classmethod
    def open(cls, db_path: Path | str, paths: Paths, include_history: bool = True) -> "FtsIndex":
        """Open the index on its OWN sqlite connection (check_same_thread=False, autocommit,
        WAL, busy_timeout 5000), safe to refresh from a worker thread. Call close() when done."""
        conn = sqlite3.connect(str(db_path), check_same_thread=False, isolation_level=None)
        try:
            conn.execute("PRAGMA busy_timeout=5000")
            if str(db_path) != ":memory:":
                conn.execute("PRAGMA journal_mode=WAL")
            idx = cls(conn, paths, include_history=include_history)
        except Exception:
            conn.close()
            raise
        idx._owns_conn = True
        return idx

    def close(self) -> None:
        """Close the connection if this index opened it (FtsIndex.open); otherwise a no-op."""
        if self._owns_conn:
            with self._lock:
                self.conn.close()

    # ---- indexing -----------------------------------------------------------
    def _candidates(self) -> dict[str, tuple[Path, str, str]]:
        """rel path -> (abs path, kind, key): key = contact id string or topic slug."""
        out: dict[str, tuple[Path, str, str]] = {}
        for kind, d in (("contact", self.paths.contacts_dir), ("topic", self.paths.topics_dir)):
            if d.is_dir():
                for p in d.glob("*.md"):
                    out[self.paths.rel(p)] = (p, kind, p.stem)
        if self.include_history and self.paths.history_dir.is_dir():
            for d in self.paths.history_dir.iterdir():
                if d.name == "_import" and d.is_dir():      # parked export chats (CONTRACT §11)
                    for sub in d.iterdir():
                        if sub.is_dir():
                            for p in sub.glob("*.md"):
                                out[self.paths.rel(p)] = (p, "history", f"_import/{sub.name}")
                elif d.is_dir():
                    for p in d.glob("*.md"):
                        out[self.paths.rel(p)] = (p, "history", d.name)
        return out

    def _begin(self) -> bool:
        if self.conn.in_transaction:
            return False
        self.conn.execute("BEGIN")
        return True

    def _delete_path(self, rel: str) -> None:
        self.conn.execute("DELETE FROM fts_text WHERE rowid IN (SELECT id FROM fts_chunks WHERE path=?)", (rel,))
        self.conn.execute("DELETE FROM fts_chunks WHERE path=?", (rel,))

    def _index_file(self, rel: str, path: Path, kind: str, key: str, mtime: int, size: int) -> None:
        try:
            text = path.read_text(encoding="utf-8-sig")
        except (OSError, UnicodeDecodeError) as e:
            log.warning("fts: cannot read %s: %s", path, e)
            return
        chunks = _history_chunks(text, path.stem) if kind == "history" else _kb_chunks(text, kind)
        with self._lock:                        # one file per lock hold: searches wait at most this long
            own = self._begin()
            try:
                self._delete_path(rel)
                for section, body in chunks:
                    cur = self.conn.execute("INSERT INTO fts_chunks(path, kind, key, section) VALUES(?,?,?,?)",
                                            (rel, kind, key, section))
                    self.conn.execute("INSERT INTO fts_text(rowid, text) VALUES(?, ?)", (cur.lastrowid, body))
                self.conn.execute(
                    "INSERT INTO fts_files(path, mtime, size) VALUES(?,?,?) "
                    "ON CONFLICT(path) DO UPDATE SET mtime=excluded.mtime, size=excluded.size",
                    (rel, mtime, size))
                if own:
                    self.conn.execute("COMMIT")
            except Exception:
                if own and self.conn.in_transaction:
                    self.conn.execute("ROLLBACK")
                raise

    def refresh(self) -> int:
        """Re-chunk files whose (mtime, size) changed, drop rows for deleted files.
        Returns number of files (re)indexed. Safe to run in a worker thread
        (`await asyncio.to_thread(fts.refresh)`) while other threads search."""
        with self._refresh_lock:
            return self._refresh()

    def rebuild(self) -> int:
        """Drop all indexed rows and re-index every file. Returns number of files indexed."""
        with self._refresh_lock:
            with self._lock:
                own = self._begin()
                try:
                    self.conn.execute("DELETE FROM fts_text")
                    self.conn.execute("DELETE FROM fts_chunks")
                    self.conn.execute("DELETE FROM fts_files")
                    if own:
                        self.conn.execute("COMMIT")
                except Exception:
                    if own and self.conn.in_transaction:
                        self.conn.execute("ROLLBACK")
                    raise
            return self._refresh()

    def _refresh(self) -> int:
        with self._lock:
            known = {r[0]: (r[1], r[2]) for r in self.conn.execute("SELECT path, mtime, size FROM fts_files")}
        count = 0
        cands = self._candidates()
        for rel, (path, kind, key) in cands.items():
            try:
                st = path.stat()
            except OSError:
                continue
            sig = (st.st_mtime_ns, st.st_size)
            if known.get(rel) == sig:
                continue
            self._index_file(rel, path, kind, key, *sig)
            count += 1
        for rel in (r for r in known if r not in cands):
            with self._lock:
                own = self._begin()
                try:
                    self._delete_path(rel)
                    self.conn.execute("DELETE FROM fts_files WHERE path=?", (rel,))
                    if own:
                        self.conn.execute("COMMIT")
                except Exception:
                    if own and self.conn.in_transaction:
                        self.conn.execute("ROLLBACK")
                    raise
        return count

    # ---- search -------------------------------------------------------------
    def search(self, query: str, *, keys: list[str | int] | None = None, kinds: list[str] | None = None,
               limit: int = 8, scopes: list[tuple[str, str | int]] | None = None) -> list[Hit]:
        """Free-text query -> safe FTS5 MATCH expression (quote each word token, OR-join, ignore
        tokens < 2 chars and a small stopword list; prefix match with '*' for tokens >= 4 chars).
        Optional filters by key (contact id string / topic slug) and kind; `scopes` = exact
        (kind, key) pairs a hit must match
        (ANDed with the other filters). An empty filter list or empty/stopword-only query -> []."""
        match = build_match(query)
        if not match or limit <= 0:
            return []
        if (keys is not None and not keys or kinds is not None and not kinds
                or scopes is not None and not scopes):
            return []
        sql = ("SELECT c.path, c.kind, c.key, c.section, "
               "snippet(fts_text, 0, '[', ']', '…', 30), fts_text.text, bm25(fts_text) AS score "
               "FROM fts_text JOIN fts_chunks c ON c.id = fts_text.rowid WHERE fts_text MATCH ?")
        args: list = [match]
        if keys:
            sql += f" AND c.key IN ({','.join('?' * len(keys))})"
            args += [str(k) for k in keys]
        if kinds:
            sql += f" AND c.kind IN ({','.join('?' * len(kinds))})"
            args += list(kinds)
        if scopes:
            pairs = list(dict.fromkeys((str(k), str(s)) for k, s in scopes))
            sql += " AND (" + " OR ".join("(c.kind = ? AND c.key = ?)" for _ in pairs) + ")"
            for k, s in pairs:
                args += [k, s]
        sql += " ORDER BY score LIMIT ?"
        args.append(int(limit))
        try:
            with self._lock:
                rows = self.conn.execute(sql, args).fetchall()
        except sqlite3.OperationalError as e:
            log.warning("fts search failed for %r: %s", match, e)
            return []
        return [Hit(r[0], r[1], r[2], r[3], r[4], r[5], float(r[6])) for r in rows]
