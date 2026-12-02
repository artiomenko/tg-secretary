"""Imported Telegram-export history: shared state, history merging, and live adoption.

CONTRACT §11. The importer (secretary/importer.py) writes chats it could match to a contact
straight into history/<id>/ and parks the others under history/_import/<key>/. The running bot
*adopts* a parked chat (moves it into history/<id>/ and journals an `import` event) when:
  1. a live update carries a message id that belongs to that chat (the contact replied to,
     edited or deleted an old message) — exact match, or
  2. a new contact's display name equals the chat name / an author name of exactly one parked
     chat — name match, or
  3. the owner links it by hand (/link).
"""
from __future__ import annotations

import json
import logging
import re
import shutil
import threading
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Iterable

import yaml

from . import kb
from .common import mdfile
from .common.config import Config, Paths
from .common.journal import Journal, JournalEvent
from .common.slug import transliterate
from .store import BotDB, Contact

log = logging.getLogger(__name__)

IMPORT_DIR = "_import"
STATE_VERSION = 1
_BLOCK_START = re.compile(r"^- \d{4}-\d{2}-\d{2} \d{2}:\d{2} #m(\d+)(?: \((edited|deleted)\))?")
_MONTH = re.compile(r"^\d{4}-\d{2}$")
# names that never identify a person
GENERIC_NAMES = frozenset({"deleted account", "удалённый аккаунт", "удаленный аккаунт", "contact", "me"})


# ---- paths and names ------------------------------------------------------------------------------

def import_root(paths: Paths) -> Path:
    return paths.history_dir / IMPORT_DIR


def import_state_path(paths: Paths) -> Path:
    return paths.state_dir / "import.json"


def name_forms(text: str) -> set[str]:
    """Normalized comparison forms of a name: casefolded, whitespace-collapsed, '@' stripped,
    plus the transliterated form. Generic names ('Deleted Account') give no forms."""
    base = " ".join((text or "").strip().lstrip("@").split()).casefold()
    if not base or base in GENERIC_NAMES:
        return set()
    return {base, transliterate(base).casefold()}


# ---- history file blocks --------------------------------------------------------------------------

@dataclass
class Block:
    msg_id: int | None      # None for lines before the first message line
    kind: str               # "new" | "edit" | "delete" | "junk"
    text: str               # the line(s), each ending with '\n'


def split_file(text: str) -> tuple[str, list[Block]]:
    """(frontmatter including both '---' lines, or '', message blocks in file order)."""
    text = text.replace("\r\n", "\n")
    header = ""
    if text.startswith("---\n"):
        end = text.find("\n---\n", 3)
        if end != -1:
            header, text = text[:end + 5], text[end + 5:]
    blocks: list[Block] = []
    for line in text.splitlines(keepends=True):
        if not line.endswith("\n"):
            line += "\n"
        m = _BLOCK_START.match(line)
        if m:
            kind = {"edited": "edit", "deleted": "delete"}.get(m.group(2) or "", "new")
            blocks.append(Block(int(m.group(1)), kind, line))
        elif blocks:
            blocks[-1].text += line
        else:
            blocks.append(Block(None, "junk", line))
    return header, blocks


def month_header(tg_id: int | None, name: str, username: str | None, month: str) -> str:
    """Same frontmatter as HistoryStore.append writes (tg_id is null for a parked chat)."""
    meta = {"tg_id": tg_id, "name": name, "username": username, "month": month}
    return "---\n" + yaml.safe_dump(meta, sort_keys=False, allow_unicode=True, default_flow_style=False) + "---\n"


def merge_blocks(path: Path, new: Iterable[Block], header: str, *, dry_run: bool = False) -> list[Block]:
    """Insert message blocks into a month file, keeping id order: each new block goes before the
    first existing message line with a larger id. Blocks whose id already occurs in the file are
    skipped. Existing frontmatter is kept (`header` is used only for a new file). Atomic write.
    Returns the blocks actually inserted."""
    text = mdfile.read_text(path)
    old_header, blocks = split_file(text) if text is not None else ("", [])
    present = {b.msg_id for b in blocks if b.msg_id is not None}
    added: list[Block] = []
    for b in sorted(new, key=lambda b: b.msg_id or 0):
        if b.msg_id is None or b.msg_id in present:
            continue
        present.add(b.msg_id)
        added.append(b)
    if not added or dry_run:
        return added
    out: list[Block] = []
    queue = list(added)
    for b in blocks:
        while queue and b.msg_id is not None and b.kind == "new" and queue[0].msg_id < b.msg_id:
            out.append(queue.pop(0))
        out.append(b)
    out.extend(queue)
    mdfile.write_atomic(path, (old_header or header) + "".join(b.text for b in out))
    return added


# ---- import.json ------------------------------------------------------------------------------------

class ImportState:
    """state/import.json (BOT-owned, CONTRACT §11)."""

    def __init__(self, paths: Paths, data: dict[str, Any] | None = None):
        self.paths = paths
        self.data: dict[str, Any] = data or {"version": STATE_VERSION, "chats": {}}
        self.data.setdefault("chats", {})

    @classmethod
    def load(cls, paths: Paths) -> "ImportState":
        try:
            data = json.loads(import_state_path(paths).read_text(encoding="utf-8"))
        except FileNotFoundError:
            return cls(paths)
        if not isinstance(data, dict) or data.get("version") != STATE_VERSION:
            raise ValueError(f"{import_state_path(paths)}: unsupported import state")
        return cls(paths, data)

    def save(self) -> None:
        self.data["updated"] = datetime.now().astimezone().isoformat(timespec="seconds")
        mdfile.write_atomic(import_state_path(self.paths),
                            json.dumps(self.data, ensure_ascii=False, indent=1) + "\n")

    @property
    def chats(self) -> dict[str, dict[str, Any]]:
        return self.data["chats"]

    def pending(self) -> dict[str, dict[str, Any]]:
        return {k: c for k, c in self.chats.items() if not c.get("adopted_by")}

    def adopted_by(self, contact_id: int) -> list[str]:
        return [k for k, c in self.chats.items() if str(c.get("adopted_by") or "") == str(contact_id)]

    def recent_from(self) -> date | None:
        as_of, days = self.data.get("as_of"), self.data.get("recent_days")
        if not as_of or days is None:
            return None
        return date.fromisoformat(as_of) - timedelta(days=int(days))

    def is_recent(self, chat: dict[str, Any]) -> bool:
        start = self.recent_from()
        last = chat.get("last_ts")
        return bool(start and last and datetime.fromtimestamp(float(last)).date() >= start)

    def name_matches(self, *names: str) -> list[str]:
        """Pending keys whose chat name or author aliases equal one of `names` (normalized)."""
        want: set[str] = set()
        for n in names:
            want |= name_forms(n)
        if not want:
            return []
        out = []
        for key, c in self.pending().items():
            forms: set[str] = set()
            for n in [c.get("name") or "", *(c.get("aliases") or [])]:
                forms |= name_forms(n)
            if forms & want:
                out.append(key)
        return out


def import_event_fields(state: ImportState, key: str, chat: dict[str, Any], ids: list[int],
                        files: list[str]) -> dict[str, Any]:
    """Extra fields of an `import` journal event (CONTRACT §4/§11). `chat` = the export chat key;
    `pending_seq` = seq of its earlier `import_pending` event (topics may already cite the key)."""
    start = state.recent_from()
    return {"chat": key, "first_msg": min(ids), "messages": len(ids),
            "recent_from": start.isoformat() if start and state.is_recent(chat) else None,
            "files": files, "pending_seq": chat.get("pending_seq"), "source": "telegram-export"}


def pending_event_fields(state: ImportState, paths: Paths, key: str, chat: dict[str, Any],
                         window: list[tuple[int, str]]) -> dict[str, Any] | None:
    """Fields of an `import_pending` event (CONTRACT §11) for a parked chat, or None if it has no
    message in the recent window. window = (msg_id, 'YYYY-MM') of every message of the chat."""
    start = state.recent_from()
    if start is None or not state.is_recent(chat):
        return None
    first_month = start.strftime("%Y-%m")
    months = sorted({mo for _, mo in window if mo >= first_month})
    ids = [m for m, mo in window if mo >= first_month]
    if not ids:
        return None
    files = [paths.rel(import_root(paths) / key / f"{mo}.md") for mo in months]
    return {"chat": key, "name": chat.get("name") or key, "aliases": chat.get("aliases") or [],
            "file": files[-1], "msg": max(ids), "first_msg": min(ids), "recent_from": start.isoformat(),
            "files": files, "source": "telegram-export"}


def announce_pending(journal: Journal, state: ImportState, paths: Paths, key: str,
                     window: list[tuple[int, str]]) -> JournalEvent | None:
    """Journal `import_pending` for a recent parked chat once (again only if newer messages were
    imported since). Records pending_seq / pending_msg in import.json (caller saves)."""
    chat = state.chats[key]
    if chat.get("adopted_by"):
        return None
    fields = pending_event_fields(state, paths, key, chat, window)
    if fields is None or int(chat.get("pending_msg") or 0) >= fields["msg"]:
        return None
    msg = fields.pop("msg")
    file = fields.pop("file")
    ev = journal.append("import_pending", "", file=file, msg=msg, **fields)
    chat.update(pending_seq=ev.seq, pending_msg=msg)
    return ev


def record_import(db: BotDB, contact: Contact, rows: list[tuple[int, float, bool]]) -> None:
    """bot.db side of adopting imported messages: message index rows + last-message fields."""
    if not rows:
        return
    db.conn.execute("BEGIN")
    try:
        for mid, ts, owner in rows:
            db.record_message(contact.tg_id, mid, ts, owner)
        db.conn.execute("COMMIT")
    except Exception:
        db.conn.execute("ROLLBACK")
        raise
    last_ts = max(ts for _, ts, _ in rows)
    incoming = [ts for _, ts, owner in rows if not owner]
    upd: dict[str, Any] = {"last_msg_ts": max(contact.last_msg_ts, last_ts),
                           "last_msg_id": max(contact.last_msg_id, max(m for m, _, _ in rows))}
    if incoming:
        upd["last_incoming_ts"] = max(contact.last_incoming_ts, max(incoming))
    db.update_contact(contact.tg_id, **upd)


# ---- live adoption ----------------------------------------------------------------------------------

class Adopter:
    """Moves parked export chats into contact folders. Used by the Ingestor (automatic matches)
    and the owner commands (/imports, /link, /unlink). All calls run on the bot's event loop."""

    def __init__(self, cfg: Config, db: BotDB, journal: Journal, index: Any | None = None):
        self.cfg = cfg
        self.paths = cfg.paths
        self.db = db
        self.journal = journal
        self.index = index
        self.notify: Callable[[str], None] | None = None     # set by bot_app: DM the owner
        self._lock = threading.Lock()
        self._state: ImportState | None = None
        self._mtime: int | None = None
        self._hinted: set[tuple[int, str]] = set()

    # -- state --
    def state(self) -> ImportState | None:
        """import.json, cached by mtime; None if there was no import (or it is unreadable)."""
        p = import_state_path(self.paths)
        try:
            mtime = p.stat().st_mtime_ns
        except FileNotFoundError:
            self._state, self._mtime = None, None
            return None
        if self._state is None or mtime != self._mtime:
            try:
                self._state = ImportState.load(self.paths)
            except (ValueError, OSError) as e:
                log.warning("cannot read import state: %s", e)
                self._state = None
            self._mtime = mtime
        return self._state

    def has_pending(self) -> bool:
        st = self.state()
        return bool(st and st.pending())

    # -- automatic matching (called from ingest) --
    def on_update(self, contact: Contact, msg_ids: Iterable[int], *, check_name: bool) -> str | None:
        """Adopt the parked chat that owns one of `msg_ids`, else (check_name) a unique name match.
        Returns the adopted key."""
        st = self.state()
        if st is None or not st.pending():
            return None
        ids = [int(m) for m in msg_ids if m]
        key = self.db.import_key_for(ids) if ids else None
        if key is not None and key in st.pending():
            self.adopt(key, contact, "id")
            return key
        if not check_name or st.adopted_by(contact.tg_id):
            return None
        keys = st.name_matches(contact.name, contact.username or "")
        if len(keys) == 1:
            self.adopt(keys[0], contact, "name")
            return keys[0]
        if len(keys) > 1:
            hint = (contact.tg_id, ",".join(sorted(keys)))
            if hint not in self._hinted and self.notify is not None:
                self._hinted.add(hint)
                names = ", ".join(f"{st.chats[k].get('name')} [{k}]" for k in sorted(keys)[:5])
                self.notify(f"📥 {contact.name} ({contact.tg_id}) may be one of these imported chats: {names}.\n"
                            f"Link with /link <key> {contact.name}")
        return None

    # -- adoption --
    def adopt(self, key: str, contact: Contact, match: str) -> JournalEvent | None:
        """Move history/_import/<key>/ into history/<id>/, index the messages in bot.db, mark the
        chat adopted in import.json and journal `import`."""
        with self._lock:
            st = self.state()
            if st is None or key not in st.chats:
                raise KeyError(key)
            chat = st.chats[key]
            if chat.get("adopted_by"):
                raise ValueError(f"{key} is already linked to {chat['adopted_by']}")
            src = import_root(self.paths) / key
            files: list[str] = []
            ids: list[int] = []
            if src.is_dir():
                for f in sorted(p for p in src.glob("*.md") if _MONTH.match(p.stem)):
                    _, blocks = split_file(mdfile.read_text(f) or "")
                    target = self.paths.history_file(contact.tg_id, f.stem)
                    added = merge_blocks(target, [b for b in blocks if b.msg_id is not None],
                                         month_header(contact.tg_id, contact.name, contact.username, f.stem))
                    if added:
                        files.append(self.paths.rel(target))
                        ids += [b.msg_id for b in added if b.kind == "new"]
                shutil.rmtree(src)
            rows = [r for r in self.db.import_msgs(key) if r[0] in set(ids)] if ids else []
            record_import(self.db, contact, rows)
            ev = None
            if ids:
                ev = self.journal.append("import", str(contact.tg_id), file=files[-1], msg=max(ids),
                                         **import_event_fields(st, key, chat, ids, files))
            chat.update(adopted_by=str(contact.tg_id), adopted_at=_now_iso(), match=match,
                        seq=ev.seq if ev else None)
            st.save()
            self._mtime = None
            if self.index is not None:
                self.index.mark_dirty()
            log.info("adopted imported chat %s into %s (%s match, %d messages)", key, contact.tg_id, match, len(ids))
            return ev

    def unlink(self, contact_id: int) -> str:
        """Undo the most recent adoption for a contact, only while the KB agent has not processed
        its `import` event yet. Returns the key moved back."""
        with self._lock:
            st = self.state()
            if st is None:
                raise ValueError("No import has been done.")
            keys = st.adopted_by(contact_id)
            if not keys:
                raise ValueError("This contact has no linked imported chat.")
            key = max(keys, key=lambda k: st.chats[k].get("adopted_at") or "")
            chat = st.chats[key]
            seq = chat.get("seq")
            agent_seq = kb.read_agent_state(self.paths).journal_seq
            if seq is None or agent_seq >= int(seq):
                raise ValueError("The KB agent has already summarized this import; it cannot be undone.")
            ids = {m for m, _, _ in self.db.import_msgs(key)}
            folder = self.paths.history_dir / str(contact_id)
            dest = import_root(self.paths) / key
            for f in sorted(folder.glob("*.md")) if folder.is_dir() else []:
                header, blocks = split_file(mdfile.read_text(f) or "")
                moved = [b for b in blocks if b.msg_id in ids and b.kind == "new"]
                if not moved:
                    continue
                kept = [b for b in blocks if not (b.msg_id in ids and b.kind == "new")]
                merge_blocks(dest / f.name, moved, month_header(None, chat.get("name") or key, None, f.stem))
                if any(b.msg_id is not None for b in kept):
                    mdfile.write_atomic(f, header + "".join(b.text for b in kept))
                else:
                    f.unlink()
            self.db.forget_messages(contact_id, ids)
            chat.update(adopted_by=None, adopted_at=None, match=None, seq=None)
            st.save()
            self._mtime = None
            if self.index is not None:
                self.index.mark_dirty()
            return key


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def epoch(dt: datetime) -> float:
    return dt.timestamp() if dt.tzinfo else time.mktime(dt.timetuple())
