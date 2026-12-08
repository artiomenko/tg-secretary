"""Bot-owned sqlite state (state/bot.db): connections, contacts, message index, drafts, kv.

Only metadata lives here; message text lives in history/*.md (see agent/CONTRACT.md).
The FTS cache tables are created and owned by secretary/fts.py on the same file.
Operations are tiny, so a synchronous sqlite3 connection is used from the event loop.
"""
from __future__ import annotations

import sqlite3
import time
from dataclasses import dataclass, fields
from pathlib import Path
from typing import Any, Iterable

SCHEMA = """
CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT);

-- bot chat messages to delete at delete_at (cards that were handled, short notes, command answers)
CREATE TABLE IF NOT EXISTS dm_cleanup (msg_id INTEGER PRIMARY KEY, delete_at REAL NOT NULL);

CREATE TABLE IF NOT EXISTS connections (
    id TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL,
    is_enabled INTEGER NOT NULL DEFAULT 1,
    can_reply INTEGER NOT NULL DEFAULT 0,
    updated REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS contacts (
    tg_id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    username TEXT,
    mode TEXT NOT NULL,
    connection_id TEXT,
    last_msg_id INTEGER NOT NULL DEFAULT 0,
    last_msg_ts REAL NOT NULL DEFAULT 0,
    last_incoming_ts REAL NOT NULL DEFAULT 0,
    created REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS messages (
    contact_id INTEGER NOT NULL,
    msg_id INTEGER NOT NULL,
    ts REAL NOT NULL,
    from_owner INTEGER NOT NULL,
    deleted INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (contact_id, msg_id)
);

CREATE TABLE IF NOT EXISTS drafts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    contact_id INTEGER NOT NULL,
    chat_id INTEGER NOT NULL,
    connection_id TEXT NOT NULL,
    source_msg_id INTEGER NOT NULL,
    text TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL,
    owner_msg_id INTEGER,
    created REAL NOT NULL,
    updated REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS drafts_contact_status ON drafts (contact_id, status);
CREATE INDEX IF NOT EXISTS drafts_owner_msg ON drafts (owner_msg_id);

-- messages imported from a Telegram Desktop export (CONTRACT §11), per export chat key
CREATE TABLE IF NOT EXISTS import_msgs (
    msg_id INTEGER PRIMARY KEY,
    chat_key TEXT NOT NULL,
    ts REAL NOT NULL,
    from_owner INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS import_msgs_key ON import_msgs (chat_key);

-- the last unanswered incoming message each contact was nudged about (one nudge per message)
CREATE TABLE IF NOT EXISTS nudges (
    contact_id INTEGER PRIMARY KEY,
    msg_id INTEGER NOT NULL,
    ts REAL NOT NULL
);
"""

DRAFT_STATUSES = ("generating", "pending", "sent", "skipped", "cancelled", "expired", "failed")


@dataclass
class Connection:
    id: str
    user_id: int
    is_enabled: bool
    can_reply: bool
    updated: float


@dataclass
class Contact:
    tg_id: int      # Telegram user id = the contact key everywhere (files, journal, agent state)
    name: str
    username: str | None
    mode: str
    connection_id: str | None
    last_msg_id: int
    last_msg_ts: float
    last_incoming_ts: float
    created: float
    chat_type: str = "private"  # private (Business chat) | group | supergroup (bot is a member; tg_id < 0)

    @property
    def is_group(self) -> bool:
        return self.chat_type != "private"


@dataclass
class Draft:
    id: int
    contact_id: int
    chat_id: int
    connection_id: str
    source_msg_id: int
    text: str
    status: str
    owner_msg_id: int | None
    created: float
    updated: float
    copy_only: bool = False     # suggestion outside the reply window: shown to copy, never sent
    owner_msg_ts: float | None = None   # when the card (owner_msg_id) was posted; refreshed before 48 h


def _row_to(cls: type, row: sqlite3.Row | None) -> Any:
    if row is None:
        return None
    kwargs = {f.name: row[f.name] for f in fields(cls)}
    for f in fields(cls):
        if f.type in ("bool",) and kwargs[f.name] is not None:
            kwargs[f.name] = bool(kwargs[f.name])
    return cls(**kwargs)


class BotDB:
    def __init__(self, path: str | Path):
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self.conn.executescript(SCHEMA)
        self._ensure_column("drafts", "copy_only", "INTEGER NOT NULL DEFAULT 0")
        self._ensure_column("drafts", "owner_msg_ts", "REAL")
        # 1 = sent by the bot with draft text the owner did not change (not the owner's own wording)
        self._ensure_column("messages", "by_bot", "INTEGER NOT NULL DEFAULT 0")
        self._ensure_column("contacts", "chat_type", "TEXT NOT NULL DEFAULT 'private'")

    def _ensure_column(self, table: str, column: str, decl: str) -> None:
        cols = {r["name"] for r in self.conn.execute(f"PRAGMA table_info({table})")}
        if column not in cols:
            self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")

    def close(self) -> None:
        self.conn.close()

    # ---- kv -------------------------------------------------------------
    def kv_get(self, key: str, default: str | None = None) -> str | None:
        row = self.conn.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
        return row["value"] if row else default

    def kv_set(self, key: str, value: str) -> None:
        self.conn.execute(
            "INSERT INTO kv(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )

    @property
    def paused(self) -> bool:
        return self.kv_get("paused", "0") == "1"

    @paused.setter
    def paused(self, value: bool) -> None:
        self.kv_set("paused", "1" if value else "0")

    # ---- connections ------------------------------------------------------
    def upsert_connection(self, id: str, user_id: int, is_enabled: bool, can_reply: bool) -> None:
        self.conn.execute(
            """INSERT INTO connections(id, user_id, is_enabled, can_reply, updated) VALUES(?,?,?,?,?)
               ON CONFLICT(id) DO UPDATE SET user_id=excluded.user_id, is_enabled=excluded.is_enabled,
               can_reply=excluded.can_reply, updated=excluded.updated""",
            (id, user_id, int(is_enabled), int(can_reply), time.time()),
        )

    def get_connection(self, id: str) -> Connection | None:
        return _row_to(Connection, self.conn.execute("SELECT * FROM connections WHERE id=?", (id,)).fetchone())

    def list_connections(self) -> list[Connection]:
        return [_row_to(Connection, r) for r in self.conn.execute("SELECT * FROM connections ORDER BY updated DESC")]

    # ---- contacts ---------------------------------------------------------
    def get_contact(self, contact_id: int) -> Contact | None:
        return _row_to(Contact, self.conn.execute(
            "SELECT * FROM contacts WHERE tg_id=?", (int(contact_id),)).fetchone())

    def insert_contact(self, tg_id: int, name: str, username: str | None, mode: str,
                       connection_id: str | None, chat_type: str = "private") -> Contact:
        now = time.time()
        self.conn.execute(
            """INSERT INTO contacts(tg_id, name, username, mode, connection_id, created, chat_type)
               VALUES(?,?,?,?,?,?,?)""",
            (tg_id, name, username, mode, connection_id, now, chat_type),
        )
        return self.get_contact(tg_id)

    _CONTACT_MUTABLE = {"name", "username", "mode", "connection_id", "last_msg_id", "last_msg_ts", "last_incoming_ts",
                        "chat_type"}

    def update_contact(self, contact_id: int, **values: Any) -> None:
        bad = set(values) - self._CONTACT_MUTABLE
        if bad:
            raise ValueError(f"cannot update contact fields {bad}")
        if not values:
            return
        cols = ", ".join(f"{k}=?" for k in values)
        self.conn.execute(f"UPDATE contacts SET {cols} WHERE tg_id=?", (*values.values(), int(contact_id)))

    def list_contacts(self) -> list[Contact]:
        """Newest activity first."""
        return [_row_to(Contact, r) for r in self.conn.execute("SELECT * FROM contacts ORDER BY last_msg_ts DESC")]

    # ---- message index (no text) -----------------------------------------
    def record_message(self, contact_id: int, msg_id: int, ts: float, from_owner: bool) -> None:
        self.conn.execute(
            """INSERT INTO messages(contact_id, msg_id, ts, from_owner) VALUES(?,?,?,?)
               ON CONFLICT(contact_id, msg_id) DO NOTHING""",
            (int(contact_id), msg_id, ts, int(from_owner)),
        )

    def last_incoming_msg_id(self, contact_id: int) -> int | None:
        """Id of the contact's newest non-deleted incoming message (None if there is none)."""
        row = self.conn.execute(
            "SELECT MAX(msg_id) FROM messages WHERE contact_id=? AND from_owner=0 AND deleted=0",
            (int(contact_id),)).fetchone()
        return int(row[0]) if row and row[0] is not None else None

    def mark_by_bot(self, contact_id: int, msg_id: int) -> None:
        """Flag a message as bot wording (unedited draft / auto reply): not an example of the owner's style."""
        self.conn.execute("UPDATE messages SET by_bot=1 WHERE contact_id=? AND msg_id=?", (int(contact_id), int(msg_id)))

    def bot_msg_ids(self, contact_id: int) -> set[int]:
        return {int(r["msg_id"]) for r in self.conn.execute(
            "SELECT msg_id FROM messages WHERE contact_id=? AND by_bot=1", (int(contact_id),))}

    def sent_draft_texts(self, contact_id: int) -> set[str]:
        """Texts of drafts sent to the contact (covers bot sends recorded before `by_bot` existed)."""
        return {r["text"].strip() for r in self.conn.execute(
            "SELECT text FROM drafts WHERE contact_id=? AND status='sent'", (int(contact_id),)) if r["text"]}

    def mark_deleted(self, contact_id: int, msg_ids: Iterable[int]) -> None:
        self.conn.executemany(
            "UPDATE messages SET deleted=1 WHERE contact_id=? AND msg_id=?",
            [(int(contact_id), m) for m in msg_ids],
        )

    def count_after(self, contact_id: int, msg_id: int) -> int:
        """Non-deleted messages with id > msg_id (used for 'Unsummarized')."""
        row = self.conn.execute(
            "SELECT COUNT(*) AS n FROM messages WHERE contact_id=? AND msg_id>? AND deleted=0",
            (int(contact_id), msg_id),
        ).fetchone()
        return int(row["n"])

    def find_message_contact(self, msg_id: int, candidates: Iterable[int] | None = None) -> int | None:
        """Best-effort lookup of which contact a message id belongs to."""
        if candidates:
            for c in candidates:
                if self.conn.execute("SELECT 1 FROM messages WHERE contact_id=? AND msg_id=?",
                                     (int(c), msg_id)).fetchone():
                    return int(c)
            return None
        row = self.conn.execute("SELECT contact_id FROM messages WHERE msg_id=? LIMIT 1", (msg_id,)).fetchone()
        return int(row["contact_id"]) if row else None

    # ---- drafts -----------------------------------------------------------
    def create_draft(self, contact_id: int, chat_id: int, connection_id: str, source_msg_id: int,
                     status: str = "generating", text: str = "", copy_only: bool = False) -> Draft:
        now = time.time()
        cur = self.conn.execute(
            """INSERT INTO drafts(contact_id, chat_id, connection_id, source_msg_id, text, status, created, updated,
                                   copy_only)
               VALUES(?,?,?,?,?,?,?,?,?)""",
            (int(contact_id), chat_id, connection_id, source_msg_id, text, status, now, now, int(copy_only)),
        )
        return self.get_draft(cur.lastrowid)

    def get_draft(self, draft_id: int) -> Draft | None:
        return _row_to(Draft, self.conn.execute("SELECT * FROM drafts WHERE id=?", (draft_id,)).fetchone())

    def get_draft_by_owner_msg(self, owner_msg_id: int) -> Draft | None:
        return _row_to(Draft, self.conn.execute(
            "SELECT * FROM drafts WHERE owner_msg_id=? ORDER BY id DESC LIMIT 1", (owner_msg_id,)).fetchone())

    _DRAFT_MUTABLE = {"text", "status", "owner_msg_id", "source_msg_id", "owner_msg_ts"}

    def update_draft(self, draft_id: int, **values: Any) -> None:
        bad = set(values) - self._DRAFT_MUTABLE
        if bad:
            raise ValueError(f"cannot update draft fields {bad}")
        if "status" in values and values["status"] not in DRAFT_STATUSES:
            raise ValueError(f"bad draft status {values['status']}")
        values["updated"] = time.time()
        if values.get("owner_msg_id") and "owner_msg_ts" not in values:
            values["owner_msg_ts"] = values["updated"]      # a new card was posted
        cols = ", ".join(f"{k}=?" for k in values)
        self.conn.execute(f"UPDATE drafts SET {cols} WHERE id=?", (*values.values(), draft_id))

    def open_drafts(self, contact_id: int | None = None) -> list[Draft]:
        """Drafts in status generating/pending (optionally for one contact), oldest first."""
        q = "SELECT * FROM drafts WHERE status IN ('generating','pending')"
        args: tuple = ()
        if contact_id is not None:
            q += " AND contact_id=?"
            args = (int(contact_id),)
        return [_row_to(Draft, r) for r in self.conn.execute(q + " ORDER BY id", args)]

    def closable_drafts(self, contact_id: int) -> list[Draft]:
        """open_drafts() plus failed ones: everything the owner answering the chat makes obsolete."""
        return [_row_to(Draft, r) for r in self.conn.execute(
            "SELECT * FROM drafts WHERE status IN ('generating','pending','failed') AND contact_id=? ORDER BY id",
            (int(contact_id),))]

    def waiting_drafts(self) -> list[Draft]:
        """Drafts that wait for the owner (pending / failed with a card), oldest first."""
        return [_row_to(Draft, r) for r in self.conn.execute(
            "SELECT * FROM drafts WHERE status IN ('pending','failed') AND owner_msg_id IS NOT NULL ORDER BY id")]

    # ---- bot chat cleanup ------------------------------------------------------
    def schedule_cleanup(self, msg_id: int, delete_at: float) -> None:
        """Delete bot chat message msg_id at delete_at (an earlier time already set wins)."""
        self.conn.execute(
            """INSERT INTO dm_cleanup(msg_id, delete_at) VALUES(?,?)
               ON CONFLICT(msg_id) DO UPDATE SET delete_at=MIN(delete_at, excluded.delete_at)""",
            (int(msg_id), float(delete_at)))

    def cancel_cleanup(self, msg_id: int) -> None:
        self.conn.execute("DELETE FROM dm_cleanup WHERE msg_id=?", (int(msg_id),))

    def due_cleanups(self, now: float, limit: int = 100) -> list[int]:
        return [int(r["msg_id"]) for r in self.conn.execute(
            "SELECT msg_id FROM dm_cleanup WHERE delete_at<=? ORDER BY delete_at LIMIT ?", (now, limit))]

    def drop_cleanups(self, ids: Iterable[int]) -> None:
        self.conn.executemany("DELETE FROM dm_cleanup WHERE msg_id=?", [(int(i),) for i in ids])

    # ---- unanswered chats / nudges ---------------------------------------------
    def unanswered(self, now: float, after_s: float, lookback_s: float) -> list[tuple[Contact, int, float]]:
        """Private contacts (mode != ignore; groups are never nudged) whose newest non-deleted message is incoming and was sent
        between now-lookback_s and now-after_s, as (contact, msg_id, ts), newest first."""
        rows = self.conn.execute(
            """SELECT c.*, m.msg_id AS u_msg_id, m.ts AS u_ts FROM contacts c
               JOIN messages m ON m.contact_id = c.tg_id AND m.deleted = 0
               WHERE c.mode != 'ignore' AND c.chat_type = 'private' AND m.rowid = (
                   SELECT m2.rowid FROM messages m2 WHERE m2.contact_id = c.tg_id AND m2.deleted = 0
                   ORDER BY m2.ts DESC, m2.msg_id DESC LIMIT 1)
                 AND m.from_owner = 0 AND m.ts >= ? AND m.ts <= ?
               ORDER BY m.ts DESC""",
            (now - lookback_s, now - after_s)).fetchall()
        return [(_row_to(Contact, r), int(r["u_msg_id"]), float(r["u_ts"])) for r in rows]

    def nudged(self, contact_id: int) -> int | None:
        row = self.conn.execute("SELECT msg_id FROM nudges WHERE contact_id=?", (int(contact_id),)).fetchone()
        return int(row["msg_id"]) if row else None

    def mark_nudged(self, contact_id: int, msg_id: int) -> None:
        self.conn.execute(
            """INSERT INTO nudges(contact_id, msg_id, ts) VALUES(?,?,?)
               ON CONFLICT(contact_id) DO UPDATE SET msg_id=excluded.msg_id, ts=excluded.ts""",
            (int(contact_id), int(msg_id), time.time()))

    # ---- imported messages (Telegram export, CONTRACT §11) -------------------
    def add_import_msgs(self, chat_key: str, rows: Iterable[tuple[int, float, bool]]) -> None:
        """rows = (msg_id, ts, from_owner); existing ids keep their chat."""
        self.conn.executemany(
            "INSERT INTO import_msgs(msg_id, chat_key, ts, from_owner) VALUES(?,?,?,?) "
            "ON CONFLICT(msg_id) DO NOTHING",
            [(int(m), chat_key, float(ts), int(o)) for m, ts, o in rows])

    def import_key_for(self, msg_ids: Iterable[int]) -> str | None:
        """Export chat key of the first of msg_ids that was imported, else None."""
        for mid in msg_ids:
            row = self.conn.execute("SELECT chat_key FROM import_msgs WHERE msg_id=?", (int(mid),)).fetchone()
            if row:
                return str(row["chat_key"])
        return None

    def import_keys_with_messages(self, msg_ids: Iterable[int]) -> dict[str, int]:
        """export chat key -> number of the given message ids imported for it."""
        out: dict[str, int] = {}
        ids = [int(m) for m in msg_ids]
        for i in range(0, len(ids), 500):
            part = ids[i:i + 500]
            for r in self.conn.execute(
                    f"SELECT chat_key, COUNT(*) AS n FROM import_msgs WHERE msg_id IN ({','.join('?' * len(part))}) "
                    "GROUP BY chat_key", part):
                out[str(r["chat_key"])] = out.get(str(r["chat_key"]), 0) + int(r["n"])
        return out

    def import_msgs(self, chat_key: str) -> list[tuple[int, float, bool]]:
        return [(int(r["msg_id"]), float(r["ts"]), bool(r["from_owner"])) for r in self.conn.execute(
            "SELECT msg_id, ts, from_owner FROM import_msgs WHERE chat_key=? ORDER BY msg_id", (chat_key,))]

    def contacts_with_messages(self, msg_ids: Iterable[int]) -> dict[int, int]:
        """contact id -> number of the given message ids recorded for it."""
        out: dict[int, int] = {}
        ids = [int(m) for m in msg_ids]
        for i in range(0, len(ids), 500):
            part = ids[i:i + 500]
            for r in self.conn.execute(
                    f"SELECT contact_id, COUNT(*) AS n FROM messages WHERE msg_id IN ({','.join('?' * len(part))}) "
                    "GROUP BY contact_id", part):
                out[int(r["contact_id"])] = out.get(int(r["contact_id"]), 0) + int(r["n"])
        return out

    def message_ids(self, contact_id: int) -> set[int]:
        return {int(r[0]) for r in self.conn.execute(
            "SELECT msg_id FROM messages WHERE contact_id=?", (int(contact_id),))}

    def forget_messages(self, contact_id: int, msg_ids: Iterable[int]) -> None:
        """Remove message index rows (used when an adoption of imported messages is undone)."""
        self.conn.executemany("DELETE FROM messages WHERE contact_id=? AND msg_id=?",
                              [(int(contact_id), int(m)) for m in msg_ids])
