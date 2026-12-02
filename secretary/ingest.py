"""Business updates and group messages -> history + journal + bot.db + INDEX.md.

Private chats arrive through the Business connection; groups (CONTRACT §12) arrive as ordinary
`message` updates because the bot is a member. A group is a contact whose key is the negative chat id.

Pure ingestion; no LLM, no replies. Drafting is triggered by the caller (bot_app) using the
returned IngestResult.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timezone

from aiogram.types import BusinessConnection, BusinessMessagesDeleted, Chat, Message

from .common.config import Config
from .common.journal import Journal
from .history import OWNER_AUTHOR, HistoryLine, HistoryStore, contact_author
from .index_md import IndexWriter
from .store import BotDB, Contact

log = logging.getLogger(__name__)


@dataclass
class IngestResult:
    contact: Contact
    msg_id: int
    from_owner: bool
    is_new_contact: bool
    text: str              # the rendered history text of the message (for drafting)
    mentions_owner: bool = False    # group only: the message replies to / mentions the owner
    sender: str = ""                # group only: the sender's author label
    reply_to: int | None = None     # id of the message this one replies to (Telegram reply), if any

    @property
    def is_group(self) -> bool:
        return self.contact.is_group

    @property
    def contact_id(self) -> int:
        """The contact key (Telegram user id) = contact.tg_id."""
        return self.contact.tg_id


def _with_caption(tag: str, msg: Message) -> str:
    cap = (msg.caption or "").strip()
    return f"{tag} {cap}" if cap else tag


def _duration(seconds: int | None) -> str:
    s = int(seconds or 0)
    return f"{s // 60}:{s % 60:02d}"


def message_text(msg: Message) -> str:
    """Text or tagged caption per CONTRACT §3 ('[photo] caption', '[voice 0:12]', '[sticker 😀]',
    '[document name.pdf]', '[video]', '[video note]', '[audio title]', '[location]', '[contact Name]',
    '[poll question]', fallback '[message]')."""
    if msg.text is not None:
        return msg.text
    if msg.photo:
        return _with_caption("[photo]", msg)
    if msg.voice:
        return _with_caption(f"[voice {_duration(msg.voice.duration)}]", msg)
    if msg.sticker:
        return f"[sticker {msg.sticker.emoji}]" if msg.sticker.emoji else "[sticker]"
    if msg.video_note:
        return "[video note]"
    if msg.animation:                       # animations also carry `document`; check first
        return _with_caption("[animation]", msg)
    if msg.video:
        return _with_caption("[video]", msg)
    if msg.audio:
        title = msg.audio.title or msg.audio.file_name or ""
        return _with_caption(f"[audio {title}]" if title else "[audio]", msg)
    if msg.document:
        name = msg.document.file_name or ""
        return _with_caption(f"[document {name}]" if name else "[document]", msg)
    if msg.location or msg.venue:
        return "[location]"
    if msg.contact:
        name = " ".join(x for x in (msg.contact.first_name, msg.contact.last_name) if x)
        return f"[contact {name}]" if name else "[contact]"
    if msg.poll:
        return f"[poll {msg.poll.question}]"
    if msg.caption:
        return _with_caption("[message]", msg)
    return "[message]"


def can_reply(conn: BusinessConnection) -> bool:
    """True if the connection allows replying. Handles both `conn.rights.can_reply` (Bot API 9+)
    and the deprecated `conn.can_reply`; missing -> False."""
    rights = getattr(conn, "rights", None)
    if rights is not None and getattr(rights, "can_reply", None) is not None:
        return bool(rights.can_reply)
    return bool(getattr(conn, "can_reply", False))


GROUP_TYPES = ("group", "supergroup")


def _chat_name(chat: Chat) -> str:
    if chat.type in GROUP_TYPES:
        name = chat.title or ""
    else:
        name = " ".join(x for x in (chat.first_name, chat.last_name) if x)
    return " ".join(name.split()) or (chat.username or "") or str(chat.id)


def user_name(user) -> str:
    """Display name of a Telegram user (first + last, else @username, else id)."""
    if user is None:
        return ""
    name = " ".join(x for x in (user.first_name, user.last_name) if x)
    return " ".join(name.split()) or (f"@{user.username}" if user.username else str(user.id))


def _local_minute(dt: datetime | int | None) -> datetime:
    """aiogram datetime (tz-aware UTC) or unix int -> naive local time, minute precision."""
    if dt is None:
        dt = datetime.now(timezone.utc)
    elif isinstance(dt, (int, float)):
        dt = datetime.fromtimestamp(dt, timezone.utc)
    elif dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone().replace(tzinfo=None, second=0, microsecond=0)


def _epoch(dt: datetime | int | None) -> float:
    if dt is None:
        return datetime.now(timezone.utc).timestamp()
    if isinstance(dt, (int, float)):
        return float(dt)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


class Ingestor:
    def __init__(self, cfg: Config, db: BotDB, journal: Journal, history: HistoryStore, index: IndexWriter):
        self.cfg = cfg
        self.db = db
        self.journal = journal
        self.history = history
        self.index = index
        self.paths = cfg.paths
        self.adopter = None         # adoption.Adopter (imported export chats), set by bot_app
        self.owner_usernames: set[str] = set()   # casefolded, no '@'; from startup getChat and group messages

    # ---- helpers ------------------------------------------------------------
    def _from_owner(self, msg: Message) -> bool:
        u = msg.from_user
        if u is None:
            return False
        owner = self.cfg.telegram.owner_id
        if msg.chat.type in GROUP_TYPES:
            return bool(owner) and u.id == owner
        # in a private business chat anyone but the contact is the owner (or the bot on their behalf)
        return (bool(owner) and u.id == owner) or u.id != msg.chat.id

    def _ensure_contact(self, chat: Chat, connection_id: str | None) -> tuple[Contact, bool]:
        name = _chat_name(chat)
        username = chat.username
        contact_id = int(chat.id)
        c = self.db.get_contact(contact_id)
        if c is None:
            if chat.type in GROUP_TYPES:
                mode = "ignore" if self.cfg.bot.default_mode == "ignore" else "draft"   # groups never auto-send
                c = self.db.insert_contact(contact_id, name, username, mode, None, chat_type=chat.type)
                self.journal.append("contact_new", str(contact_id), name=name, tg_id=contact_id,
                                    chat_type=chat.type)
            else:
                c = self.db.insert_contact(contact_id, name, username, self.cfg.bot.default_mode, connection_id)
                self.journal.append("contact_new", str(contact_id), name=name, tg_id=contact_id)
            log.info("new contact %s (%s)", contact_id, name)
            return c, True
        changes: dict = {}
        if name != c.name:
            changes["name"] = name
        if username != c.username:
            changes["username"] = username
        if connection_id and connection_id != c.connection_id:
            changes["connection_id"] = connection_id
        if chat.type in GROUP_TYPES and chat.type != c.chat_type:
            changes["chat_type"] = chat.type
        if changes:
            self.db.update_contact(c.tg_id, **changes)
            if "name" in changes:
                self.journal.append("rename", str(c.tg_id), name=name)
            c = self.db.get_contact(c.tg_id)
        return c, False

    def _adopt(self, c: Contact, msg_ids: list[int | None], check_name: bool) -> Contact:
        """Adopt a parked imported chat that this update proves to be this contact's (CONTRACT §11).
        Never for groups: their message ids are per chat and would match unrelated imported chats."""
        if self.adopter is None or c.is_group:
            return c
        try:
            if self.adopter.on_update(c, [m for m in msg_ids if m], check_name=check_name):
                return self.db.get_contact(c.tg_id) or c
        except Exception:  # noqa: BLE001 - adoption must never break recording
            log.exception("adoption check failed for %s", c.tg_id)
        return c

    def _append(self, c: Contact, line: HistoryLine) -> str:
        path = self.history.append(c.tg_id, line, tg_id=c.tg_id, name=c.name, username=c.username)
        return self.paths.rel(path)

    def _author(self, c: Contact, from_owner: bool, msg: Message | None = None) -> str:
        if from_owner:
            return OWNER_AUTHOR
        if c.is_group and msg is not None:
            return contact_author(self._sender_name(msg))
        return contact_author(c.name)

    @staticmethod
    def _sender_name(msg: Message) -> str:
        sc = msg.sender_chat
        if sc is not None:
            if sc.id == msg.chat.id:                    # anonymous group admin
                return msg.author_signature or "Admin"
            return sc.title or str(sc.id)               # a channel posting into the group
        return user_name(msg.from_user)

    def _mentions_owner(self, msg: Message) -> bool:
        """Group message that replies to the owner, or mentions them by text mention / @username."""
        owner = self.cfg.telegram.owner_id
        r = msg.reply_to_message
        if r is not None and r.from_user is not None and owner and r.from_user.id == owner:
            return True
        text = msg.text if msg.text is not None else (msg.caption or "")
        for e in (msg.entities or msg.caption_entities or []):
            if e.type == "text_mention" and e.user is not None and e.user.id == owner:
                return True
            if e.type == "mention":
                if e.extract_from(text).lstrip("@").casefold() in self.owner_usernames:
                    return True
        return False

    def _learn_owner(self, msg: Message) -> None:
        u = msg.from_user
        if u is not None and u.username and u.id == self.cfg.telegram.owner_id:
            self.owner_usernames.add(u.username.casefold())

    def _ingest_new(self, c: Contact, is_new: bool, msg: Message, when) -> IngestResult:
        """Write `msg` as a normal ('new') history line at time `when`, index it, journal `new`."""
        from_owner = self._from_owner(msg)
        text = message_text(msg)
        author = self._author(c, from_owner, msg)
        line = HistoryLine(_local_minute(when), msg.message_id, "new", author, text, from_owner)
        rel = self._append(c, line)
        ts = _epoch(msg.date)
        self.db.record_message(c.tg_id, msg.message_id, ts, from_owner)
        upd: dict = {"last_msg_ts": max(ts, c.last_msg_ts), "last_msg_id": max(msg.message_id, c.last_msg_id)}
        if not from_owner:
            upd["last_incoming_ts"] = max(ts, c.last_incoming_ts)
        if msg.business_connection_id:
            upd["connection_id"] = msg.business_connection_id
        self.db.update_contact(c.tg_id, **upd)
        self.journal.append("new", str(c.tg_id), file=rel, msg=msg.message_id, from_owner=from_owner)
        self.index.mark_dirty()
        mentions = c.is_group and not from_owner and self._mentions_owner(msg)
        reply_to = msg.reply_to_message.message_id if msg.reply_to_message else None
        return IngestResult(self.db.get_contact(c.tg_id), msg.message_id, from_owner, is_new, text,
                            mentions, author, reply_to)

    # ---- handlers -------------------------------------------------------------
    def on_connection(self, conn: BusinessConnection) -> None:
        """Upsert connection row (is_enabled, can_reply) ; mark index dirty."""
        self.db.upsert_connection(conn.id, conn.user.id, bool(conn.is_enabled), can_reply(conn))
        self.index.mark_dirty()

    def on_message(self, msg: Message) -> IngestResult | None:
        """business_message. Contact = msg.chat (private chat). from_owner = msg.from_user.id == cfg.telegram.owner_id.
        New contact (key = chat.id, the Telegram user id): mode = cfg.bot.default_mode, journal `contact_new` (name, tg_id). Name change -> update db + journal `rename`.
        Append history line (author 'Me' or history.contact_author(display name)), db.record_message, update contact
        last_msg_id/last_msg_ts (+ last_incoming_ts if not from_owner, + connection_id), journal `new`
        (from_owner), index.mark_dirty(). Returns None for non-private chats and for a message id
        that was already ingested (redelivered update)."""
        if msg.chat.type not in ("private", *GROUP_TYPES):
            return None
        if msg.chat.type in GROUP_TYPES:
            self._learn_owner(msg)
        c, is_new = self._ensure_contact(msg.chat, msg.business_connection_id)
        reply = msg.reply_to_message.message_id if msg.reply_to_message else None
        c = self._adopt(c, [msg.message_id, reply], is_new)
        if self.db.find_message_contact(msg.message_id, [c.tg_id]) is not None:
            log.debug("duplicate message %s for %s ignored", msg.message_id, c.tg_id)
            return None
        return self._ingest_new(c, is_new, msg, msg.date)

    def on_edited(self, msg: Message) -> IngestResult | None:
        """edited_business_message -> '(edited)' history line + journal `edit`.
        Unknown contact, or an edit of a message id never ingested before -> written like a new
        message (plain line, journal `new`, after `contact_new` for a new contact), placed at the
        edit time (CONTRACT §3/§4)."""
        if msg.chat.type not in ("private", *GROUP_TYPES):
            return None
        c, is_new = self._ensure_contact(msg.chat, msg.business_connection_id)
        c = self._adopt(c, [msg.message_id], is_new)
        when = msg.edit_date if msg.edit_date else msg.date
        if self.db.find_message_contact(msg.message_id, [c.tg_id]) is None:
            return self._ingest_new(c, is_new, msg, when)
        from_owner = self._from_owner(msg)
        text = message_text(msg)
        author = self._author(c, from_owner, msg)
        line = HistoryLine(_local_minute(when), msg.message_id, "edit", author, text, from_owner)
        rel = self._append(c, line)
        self.journal.append("edit", str(c.tg_id), file=rel, msg=msg.message_id)
        self.index.mark_dirty()
        return IngestResult(c, msg.message_id, from_owner, is_new, text, False, author)

    def ensure_group(self, chat: Chat) -> tuple[Contact, bool]:
        """The bot joined a group (my_chat_member): create or refresh its contact row."""
        return self._ensure_contact(chat, None)

    def on_deleted(self, ev: BusinessMessagesDeleted) -> None:
        """deleted_business_messages -> '(deleted)' line per id + db.mark_deleted + journal `delete` per id.
        Unknown chat -> ignore."""
        c = self.db.get_contact(int(ev.chat.id))
        if c is None or not ev.message_ids:
            return
        c = self._adopt(c, list(ev.message_ids), False)
        now = _local_minute(None)
        for mid in ev.message_ids:
            rel = self._append(c, HistoryLine(now, mid, "delete", "", "", False))
            self.journal.append("delete", str(c.tg_id), file=rel, msg=mid)
        self.db.mark_deleted(c.tg_id, ev.message_ids)
        self.index.mark_dirty()
