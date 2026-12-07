"""The bot's private chat with the owner: topics, self-deleting messages and the pinned summary.

Every message the bot sends to the owner goes through OwnerChat.send().

Topics (Telegram "forum topic mode" in private chats, switched on for the bot in @BotFather):
  📥 Inbox   — draft cards that wait for the owner, notices, the pinned summary
  (no topic) — one silent line per handled draft, seen in the chat's "All" view
The Inbox topic id lives in kv topic:inbox and is recreated when the owner deletes the topic. A
🗂 History topic left by older versions (kv topic:history) is deleted at startup.
Without topic mode (or bot.dm_topics = false) everything goes to the one chat and no handled-draft
lines are posted ("flat mode"); cards are still deleted once handled.

Deleting: expire(msg_id, seconds) stores the message in dm_cleanup; tick() (every 2 s) deletes due
ones. Telegram lets a bot delete messages in a private chat (its own and the owner's) only within
48 h; a failed delete is dropped silently (the message stays). Pending cards are re-posted before
that limit by DraftManager.refresh_cards().

Pinned summary: one message in Inbox ("📥 2 waiting · Anna, Bob (oldest 3 h)"), pinned once, edited
by tick() whenever its text changes; kv summary:msg holds its id.
"""
from __future__ import annotations

import contextlib
import logging
import time
from typing import Any, Iterable

from aiogram import Bot

from .common.config import Config
from .drafts import TG_MAX, _cut, age_text
from .store import BotDB

log = logging.getLogger(__name__)

TOPIC_NAMES = {"inbox": "📥 Inbox"}
_TOPIC_KEY = "topic:{}"
_OLD_TOPICS = ("history",)      # topics of older versions, deleted at startup
_SUMMARY_KEY = "summary:msg"
SUMMARY_NAMES = 8
SUMMARY_RETRY = 300             # seconds to wait after the summary could not be posted
NO_TOPICS_HINT = ("Tip: turn on topics for this bot in @BotFather (Bot Settings → Topics) and restart me "
                  "to get a separate 📥 Inbox topic.")


def _thread_gone(err: Exception) -> bool:
    s = str(err).lower()
    return ("thread" in s and "not found" in s) or "topic_deleted" in s or "topic_id_invalid" in s \
        or "topic_closed" in s


class OwnerChat:
    def __init__(self, cfg: Config, db: BotDB, bot: Bot):
        self.cfg = cfg
        self.db = db
        self.bot = bot
        self.topics: dict[str, int] = {}
        self.topic_mode = False
        self.topics_available = False       # the bot has topic mode on (even if dm_topics is off)
        self._ready = False                 # ensure_topics() ran: the summary may be posted
        self._summary_text: str | None = None
        self._summary_retry_at = 0.0

    @property
    def owner_id(self) -> int:
        return self.cfg.telegram.owner_id

    # ---- topics ---------------------------------------------------------------
    async def _drop_old_topics(self) -> None:
        """Delete topics older versions created (🗂 History); forget them whatever happens."""
        for place in _OLD_TOPICS:
            key = _TOPIC_KEY.format(place)
            v = self.db.kv_get(key)
            if not v:
                continue
            self.db.conn.execute("DELETE FROM kv WHERE key=?", (key,))
            if not v.lstrip("-").isdigit():
                continue
            try:
                await self.bot.delete_forum_topic(chat_id=self.owner_id, message_thread_id=int(v))
                log.info("deleted the old %s topic (%s)", place, v)
            except Exception as e:  # noqa: BLE001 - already gone, topics off…
                log.info("cannot delete the old %s topic (%s): %s", place, v, e)

    async def ensure_topics(self) -> bool:
        """Find or create the Inbox topic. Returns True in topic mode."""
        self._ready = True
        self.topic_mode = False
        try:
            me = await self.bot.me()
            self.topics_available = bool(getattr(me, "has_topics_enabled", False))
        except Exception as e:  # noqa: BLE001
            log.warning("cannot read bot settings: %s", e)
            self.topics_available = False
        await self._drop_old_topics()
        if not self.topics_available or not self.cfg.bot.dm_topics:
            log.info("bot chat without topics (topic mode %s, dm_topics %s)",
                     self.topics_available, self.cfg.bot.dm_topics)
            return False
        for place in TOPIC_NAMES:
            v = self.db.kv_get(_TOPIC_KEY.format(place))
            if v and v.lstrip("-").isdigit():
                self.topics[place] = int(v)
            elif await self._create(place) is None:
                self.topics.clear()
                return False
        self.topic_mode = True
        log.info("bot chat topics: %s", self.topics)
        return True

    async def _create(self, place: str) -> int | None:
        try:
            t = await self.bot.create_forum_topic(chat_id=self.owner_id, name=TOPIC_NAMES[place])
        except Exception as e:  # noqa: BLE001
            log.warning("cannot create topic %s: %s", place, e)
            return None
        self.topics[place] = int(t.message_thread_id)
        self.db.kv_set(_TOPIC_KEY.format(place), str(t.message_thread_id))
        if place == "inbox":
            self._forget_summary()          # the pinned summary was in the old Inbox
        return self.topics[place]

    def thread(self, place: str) -> int | None:
        return self.topics.get(place) if self.topic_mode else None

    # ---- sending ----------------------------------------------------------------
    async def send(self, text: str, markup: Any = None, *, place: str = "inbox", ttl: float | None = None,
                   silent: bool = False, reply_to: int | None = None) -> int | None:
        """Send to the owner in `place` (inbox | general = no topic); delete it after `ttl` seconds when given.
        Returns the message id, None on failure (logged, never raised)."""
        kw: dict[str, Any] = {"chat_id": self.owner_id, "text": _cut(text, TG_MAX), "reply_markup": markup}
        if silent:
            kw["disable_notification"] = True
        if reply_to:
            kw["reply_to_message_id"] = reply_to
        thread = self.thread(place)
        if thread:
            kw["message_thread_id"] = thread
        try:
            m = await self.bot.send_message(**kw)
        except Exception as e:  # noqa: BLE001 - owner may not have /start-ed the bot yet
            if not (thread and _thread_gone(e)):
                log.warning("cannot DM owner: %s", e)
                return None
            log.info("topic %s (%s) is gone; recreating it", place, thread)
            self.db.conn.execute("DELETE FROM kv WHERE key=?", (_TOPIC_KEY.format(place),))
            self.topics.pop(place, None)
            new = await self._create(place)
            kw.pop("message_thread_id", None)
            kw.pop("reply_to_message_id", None)     # the replied-to message was in the old topic
            if new:
                kw["message_thread_id"] = new
            try:
                m = await self.bot.send_message(**kw)
            except Exception as e2:  # noqa: BLE001
                log.warning("cannot DM owner: %s", e2)
                return None
        mid = getattr(m, "message_id", None)
        if isinstance(mid, int) and ttl:
            self.expire(mid, ttl)
        return mid if isinstance(mid, int) else None

    async def history(self, text: str) -> None:
        """One silent line outside the topics, seen in "All" (nothing in flat mode)."""
        if self.topic_mode:
            await self.send(text, place="general", silent=True)

    async def edit(self, msg_id: int | None, text: str, markup: Any = None) -> bool:
        if not msg_id:
            return False
        try:
            await self.bot.edit_message_text(chat_id=self.owner_id, message_id=msg_id,
                                             text=_cut(text, TG_MAX), reply_markup=markup)
            return True
        except Exception as e:  # noqa: BLE001 - e.g. "message is not modified" / deleted
            log.debug("cannot edit owner DM %s: %s", msg_id, e)
            return False

    # ---- deleting -----------------------------------------------------------------
    def expire(self, msg_id: int | None, seconds: float | None) -> None:
        """Delete message msg_id of the bot chat after `seconds` (None / 0 = keep it)."""
        if not msg_id or not seconds or seconds <= 0:
            return
        try:
            self.db.schedule_cleanup(msg_id, time.time() + float(seconds))
        except Exception:  # noqa: BLE001
            log.warning("cannot schedule deletion of %s", msg_id, exc_info=True)

    async def delete_now(self, ids: Iterable[int]) -> bool:
        """Delete bot chat messages now. False if nothing could be deleted (too old, gone)."""
        ids = [int(i) for i in ids if i]
        if not ids:
            return False
        try:
            if await self.bot.delete_messages(chat_id=self.owner_id, message_ids=ids):
                return True
        except Exception as e:  # noqa: BLE001
            log.debug("delete_messages %s failed: %s", ids, e)
        ok = False
        for i in ids:
            try:
                ok = bool(await self.bot.delete_message(chat_id=self.owner_id, message_id=i)) or ok
            except Exception as e:  # noqa: BLE001 - older than 48 h, already deleted…
                log.debug("cannot delete owner DM %s: %s", i, e)
        return ok

    async def tick(self) -> None:
        """Delete due messages, then refresh the pinned summary."""
        due = self.db.due_cleanups(time.time())
        if due:
            self.db.drop_cleanups(due)
            await self.delete_now(due)
        await self.refresh_summary()

    # ---- pinned summary -------------------------------------------------------------
    def summary_text(self, now: float | None = None) -> str:
        now = time.time() if now is None else now
        drafts = self.db.waiting_drafts()
        if not drafts:
            return "📭 Nothing waiting"
        names: list[str] = []
        for d in drafts:
            c = self.db.get_contact(d.contact_id)
            name = c.name if c is not None else str(d.contact_id)
            if name not in names:
                names.append(name)
        shown = ", ".join(names[:SUMMARY_NAMES]) + (f" +{len(names) - SUMMARY_NAMES}" if len(names) > SUMMARY_NAMES else "")
        oldest = min(d.created for d in drafts)
        return f"📥 {len(drafts)} waiting · {shown} (oldest {age_text(now - oldest)})"

    def _forget_summary(self) -> None:
        self.db.conn.execute("DELETE FROM kv WHERE key=?", (_SUMMARY_KEY,))
        self._summary_text = None

    async def refresh_summary(self) -> None:
        if not self._ready or time.time() < self._summary_retry_at:
            return
        text = self.summary_text()
        if text == self._summary_text:
            return
        v = self.db.kv_get(_SUMMARY_KEY)
        mid = int(v) if v and v.isdigit() else None
        if mid:
            try:
                await self.bot.edit_message_text(chat_id=self.owner_id, message_id=mid, text=text)
                self._summary_text = text
                return
            except Exception as e:  # noqa: BLE001
                if "not modified" in str(e).lower():
                    self._summary_text = text
                    return
                log.info("summary message %s is gone (%s); posting a new one", mid, e)
        new = await self.send(text, place="inbox", silent=True)
        if new is None:
            self._summary_retry_at = time.time() + SUMMARY_RETRY
            return
        self.db.kv_set(_SUMMARY_KEY, str(new))
        self._summary_text = text
        try:
            await self.bot.pin_chat_message(chat_id=self.owner_id, message_id=new, disable_notification=True)
        except Exception as e:  # noqa: BLE001
            log.info("cannot pin the summary: %s", e)
        if mid:
            with contextlib.suppress(Exception):
                await self.delete_now([mid])
