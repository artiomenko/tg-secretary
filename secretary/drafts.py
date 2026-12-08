"""Draft lifecycle and approval UI.

Flow per contact (mode from db):
  incoming contact message -> on_incoming(): if paused or mode=ignore -> nothing.
  Debounce `debounce_seconds` per contact (one asyncio task per contact id, kept in `_tasks` until drafting
  finishes; a new incoming message cancels it — also an in-flight LLM call — and restarts the debounce).
  Then: cancel older open drafts of the contact (status cancelled, edit their owner DM message to
  "superseded"), create draft (generating), packer.build_reply -> llm.chat -> text.
    mode=auto  -> re-check that nothing newer arrived meanwhile (contact.last_msg_id), then send to the
                  contact via bot.send_message(chat_id, text, business_connection_id=...) (split into
                  several messages above 4096 UTF-16 units), status sent, notify owner briefly.
    mode=draft -> send owner DM: header "✉️ <name>: <last incoming, ≤300 chars>" + "\n\n" + draft text,
                  inline keyboard [Send | Edit][Regen | Skip] with callback data "d:<action>:<id>",
                  status pending, store owner_msg_id.
  LLM failure -> status failed, owner DM with error + [Regen] button.
  owner wrote in the chat himself (from_owner business message) -> on_owner_message(): cancel the contact's
  task (debounce or in-flight generation) and open drafts (edit their DM to "✋ answered manually").
Style learning: a pending draft answered manually, or sent after Edit, is logged as a correction
(suggested vs. actual) to state/feedback.jsonl; unedited bot sends are flagged messages.by_bot.
Callbacks (owner only):
  send  -> if older than draft_expiry_hours since contact.last_incoming_ts -> status expired, tell owner.
           else send with business_connection_id, status sent, edit DM to "✅ sent" + text.
  edit  -> ForceReply prompt (kv editprompt:<prompt msg id> = draft id; kv editwait = draft id + time);
           the owner's reply to that prompt, or his next plain message within EDIT_WAIT (topic chats
           don't keep the reply) -> on_owner_edit(): send that text as-is (same expiry rule), status sent.
  regen -> regenerate (status generating -> pending), edit the same DM.
  skip  -> status skipped, edit DM to "⏭ skipped".
Owner replying (quoting) the draft DM itself -> regeneration with the reply as instruction (edits the
same DM); nothing is sent to the contact. Commands ("/...") are never treated as edits/instructions.
Every message sent to a contact is ingested into history right away (the later echo is deduped).
Restart: recover() fails drafts stuck in `generating` and re-queues contacts left unanswered.
Nudges: nudge_unanswered() (every bot.nudge_interval_minutes) finds chats whose newest message is the
contact's and has waited >= nudge_after_hours (within nudge_lookback_days), once per such message:
  open pending draft -> a reminder DM replying to that draft's DM;
  else a fresh suggestion: a normal draft DM inside the reply window, otherwise a copy-only draft
  (copy_only=1, keyboard [Regen | Done], never sent by the bot, never expired).
Telegram send errors -> status failed with error shown to owner; never raise out of handlers.

Messages to the owner are plain text (no parse_mode) and go through app.owner_chat (secretary/owner_chat.py):
cards live in the 📥 Inbox topic. A handled card (sent / skipped / expired / superseded / answered
manually) is edited to its final marker, deleted bot.dm_card_linger_seconds later together with the
messages tied to it (edit prompt, nudge reminders; kv cardmsgs:<draft id>), and logged as one silent line
outside the topics. Short notes are deleted after bot.dm_note_ttl_seconds. refresh_cards() re-posts
waiting cards before Telegram's 48 h delete limit (drafts.owner_msg_ts).

Groups (CONTRACT §12): the bot is a member and never posts. Each incoming group message is recorded;
after the debounce the batch's targets are found: messages that mention / reply to the owner, plus the
ids one classifier call returns as addressed to the owner (cfg.bot.group_classify). There is one draft
per target, i.e. per person (their latest addressed message; at most GROUP_MAX_TARGETS per batch): a
newer target from the same person supersedes that person's draft only. The draft's source_msg_id is
the target message: its header, prompt and ↗ Open link all point at it.
Group drafts are always copy-only: the DM carries 📋 Copy (≤256 chars) and ↗ Open (the group with the
text prefilled for public groups, the target message for private supergroups), plus Regen / Done. The
owner's own message in the group closes the drafts it answers: a Telegram reply to that person's
message, or text close to a draft's text (pasted). Other drafts stay open.
"""
from __future__ import annotations

import asyncio
import contextlib
import difflib
import logging
import time
from datetime import datetime
from urllib.parse import quote

from aiogram import Bot, F, Router
from aiogram.types import (CallbackQuery, Chat, CopyTextButton, ForceReply, InlineKeyboardButton, InlineKeyboardMarkup,
                           Message, User)

from .app_context import AppContext
from .context import strip_stamps
from .ingest import IngestResult
from .store import Contact, Draft
from .style import strip_media

log = logging.getLogger(__name__)

HEADER_MAX = 300
NOTIFY_MAX = 300
TG_MAX = 4096                   # Telegram limit, in UTF-16 code units
REPLY_MAX_TOKENS = 800
EDIT_PROMPT = ("✏️ Send the new text for {name}: your next message here goes to them as is "
               f"(within {{minutes}} min; a /command cancels).")
_EDIT_KEY = "editprompt:{}"
_EDIT_WAIT_KEY = "editwait"    # "<draft id>:<ts>": the owner's next plain message is that draft's new text
EDIT_WAIT = 600                # seconds the bot waits for the edited text
_TIED_KEY = "cardmsgs:{}"      # messages that belong to a card (edit prompt, nudge reminders): deleted with it
HISTORY_TEXT_MAX = 80
_NO_READ_KEY = "noreadrights"  # set once the owner was told the bot lacks the "Read messages" right
NO_READ_RIGHTS = ("⚠️ Cannot mark chats as read — enable 'Read messages' for the bot in "
                  "Telegram Business → Chatbots.")
_RIGHTS_ERRORS = ("right", "not enough", "bot_access_forbidden", "forbidden")
_MOVED_KEY = "cards:topic"     # Inbox topic id the waiting cards were last moved into
DELETE_LIMIT = 48 * 3600 - 300  # Telegram: a bot deletes messages in a private chat only within 48 h
COPY_NOTE = "📋 Reply window closed — copy this into Telegram yourself:"
GROUP_NOTE = "👥 Copy this and send it in the group yourself:"
COPY_TEXT_MAX = 256             # Bot API limit of a copy_text button
LINK_MAX = 2000                 # keep prefilled t.me links well inside URL limits
CLASSIFY_MAX_TOKENS = 200
GROUP_MAX_TARGETS = 3           # drafts per group batch (people addressing the owner at once)
GROUP_LOOKUP = 200              # group messages searched for a draft's target
PASTED_SIMILARITY = 0.8         # owner's group message this close to a draft's text = that draft was sent
_SPLIT_SEPS = ("\n\n", "\n", ". ", "! ", "? ", "… ", "; ", ", ", " ")


# ---- text helpers -------------------------------------------------------------------
def tg_len(text: str) -> int:
    """Length as Telegram counts it (UTF-16 code units)."""
    return len(text.encode("utf-16-le")) // 2


def _prefix_units(text: str, n: int) -> str:
    """Longest prefix of `text` that is at most n UTF-16 units (never splits a surrogate pair)."""
    units = 0
    for i, ch in enumerate(text):
        units += 2 if ord(ch) > 0xFFFF else 1
        if units > n:
            return text[:i]
    return text


def _cut(text: str, n: int) -> str:
    text = (text or "").strip()
    if tg_len(text) <= n:
        return text
    return _prefix_units(text, n - 1).rstrip() + "…"


def split_message(text: str, limit: int = TG_MAX) -> list[str]:
    """Split text into parts of ≤ limit UTF-16 units, preferring paragraph, line, sentence and word
    boundaries."""
    text = (text or "").strip()
    parts: list[str] = []
    while tg_len(text) > limit:
        head = _prefix_units(text, limit)
        chunk = rest = ""
        for sep in _SPLIT_SEPS:
            i = head.rfind(sep)
            if i > len(head) // 3:
                end = i + len(sep)
                chunk, rest = text[:end].rstrip(), text[end:].lstrip()
                break
        if not chunk:
            chunk, rest = head, text[len(head):].lstrip()
        parts.append(chunk)
        text = rest
    if text:
        parts.append(text)
    return parts


def draft_keyboard(draft_id: int) -> InlineKeyboardMarkup:
    b = InlineKeyboardButton
    return InlineKeyboardMarkup(inline_keyboard=[
        [b(text="✅ Send", callback_data=f"d:send:{draft_id}"), b(text="✏️ Edit", callback_data=f"d:edit:{draft_id}")],
        [b(text="🔄 Regen", callback_data=f"d:regen:{draft_id}"), b(text="⏭ Skip", callback_data=f"d:skip:{draft_id}")],
    ])


def copy_keyboard(draft_id: int) -> InlineKeyboardMarkup:
    """Keyboard of a copy-only suggestion (outside the reply window): nothing can be sent."""
    b = InlineKeyboardButton
    return InlineKeyboardMarkup(inline_keyboard=[
        [b(text="🔄 Regen", callback_data=f"d:regen:{draft_id}"), b(text="✔ Done", callback_data=f"d:skip:{draft_id}")],
    ])


def group_link(contact: Contact, source_msg_id: int, text: str = "") -> str | None:
    """Link that opens the group: public group -> t.me/<username>?text=<draft> (prefilled; plain message
    link if too long); private supergroup (-100…) -> t.me/c/<id>/<msg>; basic group -> None."""
    if contact.username:
        if text:
            url = f"https://t.me/{contact.username}?text={quote(text, safe='')}"
            if len(url) <= LINK_MAX:
                return url
        return f"https://t.me/{contact.username}/{source_msg_id}" if source_msg_id else \
            f"https://t.me/{contact.username}"
    sid = str(contact.tg_id)
    if sid.startswith("-100") and len(sid) > 4:
        return f"https://t.me/c/{sid[4:]}/{source_msg_id or 1}"
    return None


def group_keyboard(draft: Draft, contact: Contact, text: str) -> InlineKeyboardMarkup:
    """Copy-only keyboard of a group draft: 📋 Copy / ↗ Open, then Regen / Done."""
    b = InlineKeyboardButton
    top = []
    if text and len(text) <= COPY_TEXT_MAX:
        top.append(b(text="📋 Copy", copy_text=CopyTextButton(text=text)))
    url = group_link(contact, draft.source_msg_id, text)
    if url:
        top.append(b(text="↗ Open", url=url))
    rows = [top] if top else []
    rows.append([b(text="🔄 Regen", callback_data=f"d:regen:{draft.id}"),
                 b(text="✔ Done", callback_data=f"d:skip:{draft.id}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def age_text(seconds: float) -> str:
    """Coarse human age: '25 min', '5 h', '3 d'."""
    s = max(0.0, seconds)
    if s < 3600:
        return f"{int(s // 60)} min"
    if s < 2 * 86400:
        return f"{int(s // 3600)} h"
    return f"{int(s // 86400)} d"


def nudge_instruction(age: str) -> str:
    return (f"Their message has been waiting for an answer for {age}. Reply to it now; if that is more "
            "than about a day, briefly acknowledge the delay.")


def regen_keyboard(draft_id: int, copy_only: bool = False) -> InlineKeyboardMarkup:
    """Keyboard of a failed draft: write the reply yourself (not for copy-only drafts), regenerate,
    or skip it."""
    b = InlineKeyboardButton
    rows = [[b(text="🔄 Regen", callback_data=f"d:regen:{draft_id}"),
             b(text="✔ Done" if copy_only else "⏭ Skip", callback_data=f"d:skip:{draft_id}")]]
    if not copy_only:
        rows.insert(0, [b(text="✏️ Write reply", callback_data=f"d:edit:{draft_id}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


class DraftManager:
    def __init__(self, app: AppContext, bot: Bot):
        self.app = app
        self.bot = bot
        self.db = app.db
        self._tasks: dict[int, asyncio.Task] = {}
        self._last_text: dict[int, str] = {}
        self._busy: set[int] = set()        # draft ids with an action in flight (double taps)
        # groups: messages not yet decided on (id of the last decided message) and pending mentions
        self._group_after: dict[int, int] = {}
        self._group_mention: dict[int, set[int]] = {}       # group -> ids of messages mentioning the owner
        if getattr(app, "owner_chat", None) is None:
            from .owner_chat import OwnerChat
            app.owner_chat = OwnerChat(app.cfg, app.db, bot)
        self.chat = app.owner_chat

    # ---- helpers ------------------------------------------------------------
    @property
    def owner_id(self) -> int:
        return self.app.cfg.telegram.owner_id

    def _expired(self, draft: Draft, contact: Contact | None) -> bool:
        if contact is not None and contact.is_group:
            return False                # no Business reply window; the owner sends it themself
        base = (contact.last_incoming_ts if contact and contact.last_incoming_ts else 0) or draft.created
        return time.time() > base + float(self.app.cfg.bot.draft_expiry_hours) * 3600

    def _name(self, contact_id: int) -> str:
        c = self.db.get_contact(contact_id)
        return c.name if c else str(contact_id)

    def _last_incoming(self, contact_id: int) -> str:
        try:
            for m in reversed(self.app.history.last(contact_id, 20)):
                if not m.from_owner:
                    return m.text
        except Exception:  # noqa: BLE001 - header is cosmetic
            log.debug("cannot read history tail for %s", contact_id, exc_info=True)
        return self._last_text.get(contact_id, "")

    def _group_msgs(self, contact_id: int):
        try:
            return self.app.history.last(contact_id, GROUP_LOOKUP)
        except Exception:  # noqa: BLE001
            log.debug("cannot read history of %s", contact_id, exc_info=True)
            return []

    def _group_msg(self, contact_id: int, msg_id: int):
        for m in reversed(self._group_msgs(contact_id)):
            if m.msg_id == msg_id:
                return m
        return None

    def _author_of(self, contact_id: int, msg_id: int) -> str | None:
        m = self._group_msg(contact_id, msg_id)
        return m.author if m is not None else None

    def _header(self, contact_id: int, draft: Draft | None = None) -> str:
        c = self.db.get_contact(contact_id)
        if c is not None and c.is_group:
            m = self._group_msg(contact_id, draft.source_msg_id) if draft is not None else None
            if m is None:
                return f"👥 {c.name}"
            return f"👥 {c.name} — {m.author}: {_cut(m.text, HEADER_MAX)}"
        return f"✉️ {self._name(contact_id)}: {_cut(self._last_incoming(contact_id), HEADER_MAX)}"

    def _dm_text(self, contact_id: int, body: str, draft: Draft | None = None) -> str:
        head = self._header(contact_id, draft)
        return _cut(f"{head}\n\n{body}", TG_MAX)

    @property
    def _note_ttl(self) -> float:
        return float(self.app.cfg.bot.dm_note_ttl_seconds)

    @property
    def _linger(self) -> float:
        return max(float(self.app.cfg.bot.dm_card_linger_seconds), 0.5)

    async def _dm(self, text: str, markup: InlineKeyboardMarkup | ForceReply | None = None, *,
                  ttl: float | None = None, reply_to: int | None = None, silent: bool = False) -> int | None:
        """A message in the owner's Inbox (deleted after `ttl` seconds when given)."""
        return await self.chat.send(text, markup, ttl=ttl, reply_to=reply_to, silent=silent)

    async def _edit_dm(self, msg_id: int | None, text: str, markup: InlineKeyboardMarkup | None = None) -> bool:
        return await self.chat.edit(msg_id, text, markup)

    def _tie(self, draft_id: int, msg_id: int | None) -> None:
        """msg_id belongs to the draft's card: delete it together with the card."""
        if not msg_id:
            return
        key = _TIED_KEY.format(draft_id)
        v = self.db.kv_get(key)
        self.db.kv_set(key, f"{v},{msg_id}" if v else str(msg_id))

    def _expire_tied(self, draft_id: int, seconds: float) -> None:
        key = _TIED_KEY.format(draft_id)
        v = self.db.kv_get(key)
        if not v:
            return
        self.db.conn.execute("DELETE FROM kv WHERE key=?", (key,))
        for x in v.split(","):
            if x.isdigit():
                self.chat.expire(int(x), seconds)

    def _history_line(self, contact_id: int, marker: str, text: str = "") -> str:
        line = f"{datetime.now():%H:%M} {self._name(contact_id)} · {marker}"
        return f"{line} · «{_cut(text, HISTORY_TEXT_MAX)}»" if text else line

    async def _close_dm(self, draft: Draft, marker: str, said: str | None = None) -> None:
        """The draft was handled: show how it ended on its card (no buttons), delete the card a few
        seconds later and log one line outside the topics. `said` is what the owner actually wrote
        when he answered himself: that line quotes that, not the unsent suggestion."""
        self._edit_wait_clear(draft.id)
        if not draft.owner_msg_id:
            return
        body = f"{marker}\n\n{draft.text}" if draft.text else marker
        await self._edit_dm(draft.owner_msg_id, self._dm_text(draft.contact_id, body, draft))
        self.chat.expire(draft.owner_msg_id, self._linger)
        self._expire_tied(draft.id, self._linger)
        await self.chat.history(self._history_line(
            draft.contact_id, marker, draft.text if said is None else said))

    def _record_sent(self, sent: object, draft: Draft, contact: Contact | None) -> None:
        """Put a message we sent to the contact into history now (Telegram's echo is deduped later)."""
        try:
            if not isinstance(sent, Message):
                log.debug("send_message returned %r; not recorded", type(sent).__name__)
                return
            upd: dict = {}
            if contact is not None:     # stored identity: a bare returned chat must not rename the contact
                upd["chat"] = Chat(id=draft.chat_id, type="private", first_name=contact.name,
                                   username=contact.username)
            if sent.from_user is None:
                upd["from_user"] = User(id=self.owner_id, is_bot=False, first_name="Me")
            if not sent.business_connection_id:
                upd["business_connection_id"] = draft.connection_id
            self.app.ingestor.on_message(sent.model_copy(update=upd) if upd else sent)
        except Exception:  # noqa: BLE001
            log.warning("cannot record sent message for %s", draft.contact_id, exc_info=True)

    async def _send_to_contact(self, draft: Draft, text: str, *, owner_words: bool = False) -> str | None:
        """Send text to the contact (split above 4096 UTF-16 units). Returns None on success, else
        the error text. Unless `owner_words` (the owner's edited text), the sent messages are flagged
        by_bot so they never serve as examples of the owner's style."""
        contact = self.db.get_contact(draft.contact_id)
        if contact is not None and contact.is_group:
            return "group drafts are copy-only"     # the bot never posts in groups
        for part in split_message(text, TG_MAX):
            try:
                m = await self.bot.send_message(chat_id=draft.chat_id, text=part,
                                                business_connection_id=draft.connection_id)
            except Exception as e:  # noqa: BLE001 - TelegramAPIError and network errors
                log.warning("send to %s failed: %s", draft.contact_id, e)
                return f"{type(e).__name__}: {e}"
            self._record_sent(m, draft, contact)
            mid = getattr(m, "message_id", None)
            if not owner_words and isinstance(mid, int):
                try:
                    self.db.mark_by_bot(draft.contact_id, mid)
                except Exception:  # noqa: BLE001
                    log.warning("cannot flag bot message %s", mid, exc_info=True)
        return None

    async def _mark_read(self, draft: Draft) -> None:
        """Mark the contact's chat as read up to their newest message (after Send / Skip). Best effort:
        needs the 'Read messages' Business right and a chat active in the last 24 h; never raises."""
        try:
            if draft.copy_only:
                return              # outside the reply window or a group: Telegram would refuse
            c = self.db.get_contact(draft.contact_id)
            if c is not None and c.is_group:
                return
            mid = self.db.last_incoming_msg_id(draft.contact_id) or draft.source_msg_id
            try:
                await self.bot.read_business_message(business_connection_id=draft.connection_id,
                                                     chat_id=draft.chat_id, message_id=mid)
            except Exception as e:  # noqa: BLE001 - TelegramAPIError and network errors
                log.info("mark read for %s failed: %s", draft.contact_id, e)
                if any(s in str(e).lower() for s in _RIGHTS_ERRORS) and not self.db.kv_get(_NO_READ_KEY):
                    self.db.kv_set(_NO_READ_KEY, "1")
                    await self._dm(NO_READ_RIGHTS, ttl=self._note_ttl)
                return
            if self.db.kv_get(_NO_READ_KEY):
                self.db.conn.execute("DELETE FROM kv WHERE key=?", (_NO_READ_KEY,))
        except Exception:  # noqa: BLE001
            log.warning("mark read for draft %s failed", draft.id, exc_info=True)

    def _correction(self, draft: Draft, kind: str, actual: str) -> None:
        """Remember 'suggested vs. actually sent' for style learning (state/feedback.jsonl)."""
        fb = getattr(self.app, "feedback", None)
        actual = strip_media(actual)
        if fb is None or not draft.text or not actual:
            return
        try:
            if fb.add(draft.contact_id, draft.id, kind, draft.text, actual):
                log.info("style correction (%s) recorded for %s", kind, draft.contact_id)
        except Exception:  # noqa: BLE001
            log.warning("cannot record correction for draft %s", draft.id, exc_info=True)

    async def _llm_text(self, contact: Contact, instruction: str | None = None, draft: Draft | None = None) -> str:
        extra: dict = {}
        if contact.is_group:
            extra["group"] = True
            m = self._group_msg(contact.tg_id, draft.source_msg_id) if draft is not None else None
            if m is not None:
                extra["target"] = f"{m.author}: {m.text}"
        packed = self.app.packer.build_reply(contact.tg_id, contact.name, instruction=instruction, **extra)
        text = strip_stamps(await self.app.llm.chat(packed.messages, max_tokens=REPLY_MAX_TOKENS)).strip()
        if not text:
            raise RuntimeError("LLM returned an empty reply")
        return text

    def _keyboard(self, draft: Draft, text: str | None = None) -> InlineKeyboardMarkup:
        if draft.copy_only:
            c = self.db.get_contact(draft.contact_id)
            if c is not None and c.is_group:
                return group_keyboard(draft, c, draft.text if text is None else text)
            return copy_keyboard(draft.id)
        return draft_keyboard(draft.id)

    def _copy_body(self, draft: Draft, text: str) -> str:
        """DM body of a copy-only suggestion."""
        c = self.db.get_contact(draft.contact_id)
        return f"{GROUP_NOTE if c is not None and c.is_group else COPY_NOTE}\n\n{text}"

    def _still(self, draft_id: int, status: str) -> bool:
        d = self.db.get_draft(draft_id)
        return d is not None and d.status == status

    # ---- incoming ------------------------------------------------------------
    def _schedule(self, contact_id: int, source_msg_id: int) -> None:
        old = self._tasks.pop(contact_id, None)
        if old is not None and not old.done():
            old.cancel()            # debounce or in-flight generation: restart with the newest message
        self._tasks[contact_id] = asyncio.create_task(self._debounced(contact_id, source_msg_id), name=f"draft:{contact_id}")

    def on_incoming(self, res: IngestResult) -> None:
        """Schedule (debounced) drafting for res.contact. Non-blocking."""
        if res.from_owner:
            return
        c = res.contact
        if self.db.paused or c.mode == "ignore":
            return
        if not c.connection_id:
            log.info("no business connection for %s; not drafting", c.tg_id)
            return
        self._last_text[c.tg_id] = res.text
        self._schedule(c.tg_id, res.msg_id)

    def on_group_incoming(self, res: IngestResult) -> None:
        """A participant wrote in a group: remember it for the debounced 'addressed to the owner?'
        decision. Non-blocking."""
        if res.from_owner:
            return
        c = res.contact
        if self.db.paused or c.mode == "ignore":
            return
        self._last_text[c.tg_id] = res.text
        self._group_after.setdefault(c.tg_id, res.msg_id - 1)
        if res.mentions_owner:
            self._group_mention.setdefault(c.tg_id, set()).add(res.msg_id)
        self._schedule(c.tg_id, res.msg_id)

    def _group_forget(self, contact_id: int) -> None:
        self._group_after.pop(contact_id, None)
        self._group_mention.pop(contact_id, None)

    async def _classify(self, c: Contact, after: int, new_ids: set[int]) -> set[int]:
        """Ids among new_ids that the LLM finds addressed to the owner (empty on error)."""
        packed = self.app.packer.build_group_classify(
            c.tg_id, c.name, after, sorted(getattr(self.app.ingestor, "owner_usernames", ()) or ()))
        try:
            obj = await self.app.llm.chat_json(packed.messages, max_tokens=CLASSIFY_MAX_TOKENS)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            log.warning("group classifier for %s failed: %s", c.tg_id, e)
            return set()
        raw = obj.get("addressed_ids")
        ids: set[int] = set()
        if isinstance(raw, list):
            for x in raw:
                with contextlib.suppress(TypeError, ValueError):
                    ids.add(int(str(x).lstrip("#m")))
        elif obj.get("addressed_to_owner") is True and new_ids:      # older answer shape
            ids.add(max(new_ids))
        ids &= new_ids
        log.info("group %s messages after %s addressed to owner: %s (%s)", c.tg_id, after, sorted(ids),
                 _cut(str(obj.get("reason") or ""), 200))
        return ids

    def _group_targets(self, contact_id: int, ids: set[int]) -> list[int]:
        """One target per person: their latest addressed message, oldest person first, at most
        GROUP_MAX_TARGETS (the most recent ones)."""
        by_author: dict[str, int] = {}
        for m in self._group_msgs(contact_id):
            if m.msg_id in ids and not m.from_owner:
                by_author[m.author] = max(m.msg_id, by_author.get(m.author, 0))
        targets = sorted(by_author.values())
        if len(targets) > GROUP_MAX_TARGETS:
            log.info("group %s: %d people addressed the owner; drafting for the last %d",
                     contact_id, len(targets), GROUP_MAX_TARGETS)
        return targets[-GROUP_MAX_TARGETS:]

    async def _group_decide(self, contact_id: int, source_msg_id: int) -> None:
        """Draft once per person who addressed the owner in this batch (mentions / replies to the owner,
        plus what the classifier finds). State is kept on cancel, so a restarted debounce sees the
        whole batch."""
        c = self.db.get_contact(contact_id)
        if c is None or self.db.paused or c.mode == "ignore":
            self._group_forget(contact_id)
            return
        after = self._group_after.get(contact_id, source_msg_id - 1)
        ids = set(self._group_mention.get(contact_id, ()))
        if self.app.cfg.bot.group_classify:
            new_ids = {m.msg_id for m in self._group_msgs(contact_id) if m.msg_id > after and not m.from_owner}
            if new_ids - ids:                   # something the mentions don't already cover
                ids |= await self._classify(c, after, new_ids)
        targets = self._group_targets(contact_id, ids) if ids else []
        for target in targets:
            await self._generate(contact_id, target)
        self._group_forget(contact_id)

    async def _debounced(self, contact_id: int, source_msg_id: int) -> None:
        me = asyncio.current_task()
        try:
            await asyncio.sleep(max(float(self.app.cfg.bot.debounce_seconds), 0))
            c = self.db.get_contact(contact_id)
            if c is not None and c.is_group:
                await self._group_decide(contact_id, source_msg_id)
            else:
                await self._generate(contact_id, source_msg_id)
        except asyncio.CancelledError:
            pass
        except Exception:  # noqa: BLE001
            log.exception("drafting for %s failed", contact_id)
        finally:
            if self._tasks.get(contact_id) is me:
                del self._tasks[contact_id]

    async def _generate(self, contact_id: int, source_msg_id: int) -> None:
        c = self.db.get_contact(contact_id)
        if c is None or self.db.paused or c.mode == "ignore" or not (c.connection_id or c.is_group):
            return
        olds = self.db.closable_drafts(contact_id)
        if c.is_group:                          # one draft per person: replace only theirs
            who = self._author_of(contact_id, source_msg_id)
            olds = [d for d in olds if d.source_msg_id == source_msg_id
                    or (who is not None and self._author_of(contact_id, d.source_msg_id) == who)]
        for old in olds:
            self.db.update_draft(old.id, status="cancelled")
            await self._close_dm(old, "↪️ superseded by a newer draft")
        start_last_id = c.last_msg_id
        draft = self.db.create_draft(contact_id, c.tg_id, c.connection_id or "", source_msg_id,
                                     copy_only=c.is_group)
        try:
            text = await self._llm_text(c, draft=draft)
        except asyncio.CancelledError:
            if self._still(draft.id, "generating"):
                self.db.update_draft(draft.id, status="cancelled")
            raise
        except Exception as e:  # noqa: BLE001
            await self._fail_llm(draft, e)
            return
        if not self._still(draft.id, "generating"):        # owner answered meanwhile
            return
        c = self.db.get_contact(contact_id) or c
        if c.mode == "ignore" or self.db.paused:
            self.db.update_draft(draft.id, text=text, status="cancelled")
            return
        if c.mode == "auto" and not c.is_group and c.last_msg_id != start_last_id:
            log.info("chat with %s moved on while drafting (%s -> %s); auto reply dropped",
                     contact_id, start_last_id, c.last_msg_id)
            self.db.update_draft(draft.id, text=text, status="cancelled")
            return
        # past this point a cancel must not interrupt a half-done send/DM
        await asyncio.shield(self._finish(draft, c, text))

    async def _finish(self, draft: Draft, c: Contact, text: str) -> None:
        if c.mode == "auto" and not draft.copy_only:
            self.db.update_draft(draft.id, text=text)
            err = await self._send_to_contact(draft, text)
            if err is None:
                self.db.update_draft(draft.id, status="sent")
                await self._dm(f"🤖 auto-replied to {c.name}: {_cut(text, NOTIFY_MAX)}", ttl=self._note_ttl)
                await self.chat.history(self._history_line(c.tg_id, "🤖 auto-replied", text))
            else:
                self.db.update_draft(draft.id, status="failed")
                msg_id = await self._dm(f"⚠️ auto-reply to {c.name} failed: {err}\n\n{text}", regen_keyboard(draft.id, draft.copy_only))
                if msg_id is not None:
                    self.db.update_draft(draft.id, owner_msg_id=msg_id)
            return
        body = self._copy_body(draft, text) if draft.copy_only else text
        msg_id = await self._dm(self._dm_text(c.tg_id, body, draft), self._keyboard(draft, text))
        if msg_id is None:
            self.db.update_draft(draft.id, text=text, status="failed")
            return
        if not self._still(draft.id, "generating"):        # cancelled while the DM was in flight
            self.db.update_draft(draft.id, text=text, owner_msg_id=msg_id)
            await self._close_dm(self.db.get_draft(draft.id), "↪️ no longer needed")
            return
        self.db.update_draft(draft.id, text=text, status="pending", owner_msg_id=msg_id)

    async def _fail_llm(self, draft: Draft, err: Exception, *, edit: bool = False) -> None:
        log.warning("LLM draft for %s failed: %s", draft.contact_id, err)
        if not self._still(draft.id, "generating"):
            return
        self.db.update_draft(draft.id, status="failed")
        text = self._dm_text(draft.contact_id, f"⚠️ Could not draft a reply: {_cut(str(err), 500)}", draft)
        if edit and draft.owner_msg_id and await self._edit_dm(draft.owner_msg_id, text, regen_keyboard(draft.id, draft.copy_only)):
            return
        msg_id = await self._dm(text, regen_keyboard(draft.id, draft.copy_only))
        if msg_id is not None:
            self.db.update_draft(draft.id, owner_msg_id=msg_id)

    async def _owner_in_group(self, res: IngestResult) -> None:
        """The owner wrote in a group: close the drafts this message answers — a reply to that person's
        message, or the draft's text pasted (nearly) as is. Other people's drafts stay open."""
        contact_id = res.contact_id
        replied = self._author_of(contact_id, res.reply_to) if res.reply_to else None
        said = strip_media(res.text or "").strip().casefold()
        for d in self.db.closable_drafts(contact_id):
            if res.reply_to is not None and (d.source_msg_id == res.reply_to or (
                    replied is not None and self._author_of(contact_id, d.source_msg_id) == replied)):
                pass
            elif said and d.text and difflib.SequenceMatcher(
                    None, said, d.text.strip().casefold()).ratio() >= PASTED_SIMILARITY:
                pass
            else:
                continue
            if d.status == "pending" and res.text:
                self._correction(d, "manual", res.text)
            self.db.update_draft(d.id, status="cancelled")
            await self._close_dm(d, "✋ answered in the group", res.text or "")

    async def on_owner_message(self, res: IngestResult) -> None:
        """The owner answered in the chat himself: cancel the debounce / generation and open drafts."""
        contact_id = res.contact_id
        if res.contact.is_group:
            await self._owner_in_group(res)
            return
        self._group_forget(contact_id)
        task = self._tasks.pop(contact_id, None)
        if task is not None and not task.done():
            task.cancel()
        for d in self.db.closable_drafts(contact_id):
            if d.status == "pending" and res.text:
                self._correction(d, "manual", res.text)
            self.db.update_draft(d.id, status="cancelled")
            await self._close_dm(d, "✋ answered manually", res.text or "")

    # ---- restart recovery ------------------------------------------------------
    async def recover(self) -> int:
        """At startup: drafts stuck in `generating` -> failed (owner DM with Regen); re-queue drafting
        for contacts whose newest message is incoming and still unanswered. Returns re-queued count."""
        for d in self.db.open_drafts():
            if d.status != "generating":
                continue
            self.db.update_draft(d.id, status="failed")
            text = self._dm_text(d.contact_id, "⚠️ Drafting was interrupted by a restart.", d)
            if d.owner_msg_id and await self._edit_dm(d.owner_msg_id, text, regen_keyboard(d.id, d.copy_only)):
                continue
            msg_id = await self._dm(text, regen_keyboard(d.id, d.copy_only))
            if msg_id is not None:
                self.db.update_draft(d.id, owner_msg_id=msg_id)
        if self.db.paused:
            return 0
        expiry = float(self.app.cfg.bot.draft_expiry_hours) * 3600
        n = 0
        for c in self.db.list_contacts():
            if c.mode == "ignore" or not (c.connection_id or c.is_group) or c.tg_id in self._tasks:
                continue
            row = self.db.conn.execute(
                "SELECT msg_id, from_owner FROM messages WHERE contact_id=? AND deleted=0 "
                "ORDER BY msg_id DESC LIMIT 1", (c.tg_id,)).fetchone()
            if row is None or row["from_owner"]:
                continue
            if not c.last_incoming_ts or time.time() > c.last_incoming_ts + expiry:
                continue
            if self.db.conn.execute("SELECT 1 FROM drafts WHERE contact_id=? AND source_msg_id>=? LIMIT 1",
                                    (c.tg_id, row["msg_id"])).fetchone():
                continue
            log.info("re-queueing drafting for %s (message %s) after restart", c.tg_id, row["msg_id"])
            self._schedule(c.tg_id, int(row["msg_id"]))
            n += 1
        return n

    # ---- callbacks -------------------------------------------------------------
    async def on_callback(self, cq: CallbackQuery) -> None:
        answered = False
        note = ""
        try:
            if cq.from_user is None or cq.from_user.id != self.owner_id:
                note = "Not allowed"
                return
            parts = (cq.data or "").split(":")
            handler = None
            if len(parts) == 3 and parts[0] == "d" and parts[2].isdigit():
                handler = {"send": self._cb_send, "edit": self._cb_edit,
                           "regen": self._cb_regen, "skip": self._cb_skip}.get(parts[1])
            if handler is None:
                note = "Unknown action"
                return
            draft_id = int(parts[2])
            draft = self.db.get_draft(draft_id)
            if draft is None:
                note = "Draft not found"
                return
            if draft_id in self._busy:
                note = "Working…"
                return
            if parts[1] == "regen":     # slow: answer first so the button stops spinning
                await self._answer(cq, "Regenerating…")
                answered = True
            self._busy.add(draft_id)
            try:
                note = await handler(draft)
            finally:
                self._busy.discard(draft_id)
        except Exception:  # noqa: BLE001
            log.exception("callback %r failed", cq.data)
            note = "Error"
        finally:
            if not answered:
                await self._answer(cq, note)

    @staticmethod
    async def _answer(cq: CallbackQuery, text: str) -> None:
        try:
            await cq.answer(text or None)
        except Exception as e:  # noqa: BLE001
            log.debug("cq.answer failed: %s", e)

    async def _deliver(self, draft: Draft, text: str, *, edited: bool = False) -> str:
        """Expiry check + send to contact + status/DM update. Returns a short note for the owner."""
        if draft.copy_only:
            return "Copy the text instead"
        c = self.db.get_contact(draft.contact_id)
        if self._expired(draft, c):
            self.db.update_draft(draft.id, status="expired")
            await self._close_dm(draft, f"⌛ expired (older than {self.app.cfg.bot.draft_expiry_hours:g} h), not sent")
            return "Expired — not sent"
        err = await self._send_to_contact(draft, text, owner_words=edited)
        if err is not None:
            self.db.update_draft(draft.id, status="failed", text=text)
            draft = self.db.get_draft(draft.id)
            await self._edit_dm(draft.owner_msg_id,
                                self._dm_text(draft.contact_id, f"⚠️ sending failed: {err}\n\n{draft.text}", draft),
                                regen_keyboard(draft.id, draft.copy_only))
            await self._dm(f"⚠️ Could not send to {self._name(draft.contact_id)}: {err}", ttl=self._note_ttl)
            return "Sending failed"
        if edited:
            self._correction(draft, "edited", text)      # draft.text is still the original suggestion
        self.db.update_draft(draft.id, status="sent", text=text)
        draft = self.db.get_draft(draft.id)
        await self._close_dm(draft, "✅ sent (edited)" if edited else "✅ sent")
        await self._mark_read(draft)
        return "Sent"

    async def _cb_send(self, draft: Draft) -> str:
        if draft.copy_only:
            return "Copy the text instead"
        if draft.status != "pending":
            return f"Already {draft.status}"
        return await self._deliver(draft, draft.text)

    async def _cb_edit(self, draft: Draft) -> str:
        if draft.copy_only:
            return "Copy the text instead"
        if draft.status not in ("pending", "failed"):
            return f"Already {draft.status}"
        mid = await self._dm(EDIT_PROMPT.format(name=self._name(draft.contact_id), minutes=EDIT_WAIT // 60),
                             ForceReply(input_field_placeholder="New reply text"))
        if mid is None:
            return "Error"
        self.db.kv_set(_EDIT_KEY.format(mid), str(draft.id))
        self.db.kv_set(_EDIT_WAIT_KEY, f"{draft.id}:{time.time():.0f}")
        self._tie(draft.id, mid)
        return "Send the new text"

    def _edit_waiting(self) -> int | None:
        """Draft whose edited text the owner's next plain message is (Edit tapped < EDIT_WAIT ago)."""
        v = self.db.kv_get(_EDIT_WAIT_KEY) or ""
        did, _, ts = v.partition(":")
        if not did.isdigit() or not ts.isdigit() or time.time() - int(ts) > EDIT_WAIT:
            return None
        d = self.db.get_draft(int(did))
        return d.id if d is not None and d.status in ("pending", "failed") else None

    def _edit_wait_clear(self, draft_id: int | None = None) -> None:
        v = self.db.kv_get(_EDIT_WAIT_KEY) or ""
        if v and (draft_id is None or v.partition(":")[0] == str(draft_id)):
            self.db.conn.execute("DELETE FROM kv WHERE key=?", (_EDIT_WAIT_KEY,))

    async def _cb_skip(self, draft: Draft) -> str:
        if draft.status not in ("pending", "failed", "generating"):
            return f"Already {draft.status}"
        self.db.update_draft(draft.id, status="skipped")
        await self._close_dm(self.db.get_draft(draft.id), "✔ done" if draft.copy_only else "⏭ skipped")
        await self._mark_read(draft)
        return "Done" if draft.copy_only else "Skipped"

    async def _cb_regen(self, draft: Draft, instruction: str | None = None) -> str:
        if draft.status not in ("pending", "failed"):
            return f"Already {draft.status}"
        c = self.db.get_contact(draft.contact_id)
        if c is None:
            return "Contact not found"
        self.db.update_draft(draft.id, status="generating")
        await self._edit_dm(draft.owner_msg_id, self._dm_text(draft.contact_id, "🔄 regenerating…", draft))
        try:
            text = await self._llm_text(c, instruction, draft=draft)
        except Exception as e:  # noqa: BLE001
            await self._fail_llm(self.db.get_draft(draft.id), e, edit=True)
            return "Failed"
        if not self._still(draft.id, "generating"):
            return ""
        body = self._dm_text(draft.contact_id, self._copy_body(draft, text) if draft.copy_only else text, draft)
        kb = self._keyboard(draft, text)
        if not await self._edit_dm(draft.owner_msg_id, body, kb):
            msg_id = await self._dm(body, kb)
            if msg_id is None:
                self.db.update_draft(draft.id, text=text, status="failed")
                return "Failed"
            self.db.update_draft(draft.id, owner_msg_id=msg_id)
        self.db.update_draft(draft.id, text=text, status="pending")
        return "Done"

    # ---- owner replies to draft DMs / edit prompts ------------------------------------
    def classify_reply(self, msg: Message) -> tuple[str, int] | None:
        """("edit", draft id) for a reply to an edit prompt, or any plain message within EDIT_WAIT
        after tapping Edit (replacement text); ("regen", draft id) for a reply quoting an open draft
        DM (regeneration instruction); else None. Commands are never classified (they go to the
        owner router) and cancel a waiting edit."""
        if msg.chat.type != "private" or msg.from_user is None or msg.from_user.id != self.owner_id:
            return None
        text = (msg.text or msg.caption or "").lstrip()
        if text.startswith("/"):
            self._edit_wait_clear()
            return None
        r = msg.reply_to_message
        if r is not None and (getattr(r, "forum_topic_created", None) is not None
                              or (msg.message_thread_id and r.message_id == msg.message_thread_id)):
            r = None                    # in a topic, a plain message "replies" to the topic itself
        if r is None:
            waiting = self._edit_waiting()
            return ("edit", waiting) if waiting is not None else None
        v = self.db.kv_get(_EDIT_KEY.format(r.message_id))
        if v and v.isdigit():
            return "edit", int(v)
        d = self.db.get_draft_by_owner_msg(r.message_id)
        if d is not None and d.status in ("pending", "failed"):
            return "regen", d.id
        return None

    def draft_for_reply(self, msg: Message) -> int | None:
        """Draft id targeted by an owner DM that replies to an edit prompt or an open draft DM."""
        kind = self.classify_reply(msg)
        return kind[1] if kind else None

    async def on_owner_edit(self, msg: Message) -> bool:
        """Handle an owner DM replying to an edit prompt (send as-is) or to a draft DM (regenerate
        with the text as instruction). Returns True if handled."""
        kind = self.classify_reply(msg)
        if kind is None:
            return False
        action, draft_id = kind
        draft = self.db.get_draft(draft_id)
        if draft is None:
            return False
        ttl = self._note_ttl
        self.chat.expire(msg.message_id, self._linger)      # the owner's message is done with once handled
        try:
            text = (msg.text or msg.caption or "").strip()
            if action == "regen":
                if not text:
                    await self._dm("Reply to the draft with an instruction for regenerating it.", ttl=ttl)
                    return True
                if draft_id in self._busy:
                    await self._dm("That draft is busy; try again in a moment.", ttl=ttl)
                    return True
                self._busy.add(draft_id)
                try:
                    note = await self._cb_regen(draft, instruction=text)
                finally:
                    self._busy.discard(draft_id)
                if note.startswith("Already"):
                    await self._dm(f"That draft is {note.lower()}; not regenerated.", ttl=ttl)
                return True
            if not text:
                await self._dm("Send the new reply as text.", ttl=ttl)
                return True
            if draft.status not in ("pending", "failed") or draft_id in self._busy:
                await self._dm(f"That draft is already {draft.status}; nothing sent.", ttl=ttl)
                return True
            self._edit_wait_clear(draft_id)
            self._busy.add(draft_id)
            try:
                note = await self._deliver(draft, text, edited=True)
            finally:
                self._busy.discard(draft_id)
            if msg.reply_to_message is not None:
                self.chat.expire(msg.reply_to_message.message_id, self._linger)     # the edit prompt
                with contextlib.suppress(Exception):
                    self.db.conn.execute("DELETE FROM kv WHERE key=?",
                                         (_EDIT_KEY.format(msg.reply_to_message.message_id),))
            if note == "Sent":
                await self._dm(f"✅ Sent to {self._name(draft.contact_id)}: {_cut(text, NOTIFY_MAX)}", ttl=ttl)
            elif note.startswith("Expired"):
                await self._dm("⌛ The draft expired; nothing sent.", ttl=ttl)
        except Exception:  # noqa: BLE001
            log.exception("owner reply for draft %s failed", draft_id)
        return True

    # ---- maintenance ---------------------------------------------------------------
    async def expire_old(self, now: float | None = None) -> int:
        """Close drafts nobody will act on any more (cards deleted). Returns count:
          pending sendable draft past the reply window -> expired;
          failed draft older than the reply window (Regen could not send it anyway) -> expired;
          copy-only suggestion older than bot.nudge_lookback_days -> expired;
          an older waiting card of a private chat that has a newer one -> cancelled (superseded)."""
        now = time.time() if now is None else now
        b = self.app.cfg.bot
        stale = now - max(float(b.nudge_lookback_days), 1) * 86400
        n = 0
        newest: dict[int, int] = {}
        for d in self.db.waiting_drafts():
            newest[d.contact_id] = max(d.id, newest.get(d.contact_id, 0))
        for d in self.db.waiting_drafts() + [d for d in self.db.open_drafts() if d.owner_msg_id is None]:
            if d.id in self._busy or d.status == "generating":
                continue
            c = self.db.get_contact(d.contact_id)
            if c is not None and not c.is_group and d.owner_msg_id and d.id < newest.get(d.contact_id, 0):
                self.db.update_draft(d.id, status="cancelled")      # a newer card of this chat waits
                await self._close_dm(d, "↪️ superseded by a newer draft")
                n += 1
                continue
            if d.status == "failed":
                done = (c is None or not c.is_group) and d.created < now - float(b.draft_expiry_hours) * 3600
                marker = "⌛ expired"
            elif d.copy_only:
                done = d.created < stale
                marker = "⌛ expired"
            else:
                done = self._expired(d, c)
                marker = "⌛ expired, not sent"
            if done:
                self.db.update_draft(d.id, status="expired")
                await self._close_dm(d, marker)
                n += 1
        return n

    async def refresh_cards(self, now: float | None = None) -> int:
        """Re-post waiting cards (pending / failed) older than bot.dm_card_refresh_hours and delete the
        old ones: Telegram lets a bot delete its messages only within 48 h, and a card must still go
        away once it is handled. Returns the number of cards re-posted."""
        hours = min(float(self.app.cfg.bot.dm_card_refresh_hours), 47.0)
        if hours <= 0:
            return 0
        now = time.time() if now is None else now
        n = 0
        for d in self.db.waiting_drafts():
            age = now - (d.owner_msg_ts or d.updated)
            # past 48 h the old card can't be deleted any more: a re-post would only duplicate it
            if d.id in self._busy or age < hours * 3600 or age >= DELETE_LIMIT:
                continue
            self._busy.add(d.id)
            try:
                if await self._repost(d, now):
                    n += 1
            except Exception:  # noqa: BLE001 - one card must not stop the rest
                log.exception("re-posting the card of draft %s failed", d.id)
            finally:
                self._busy.discard(d.id)
        return n

    async def refresh_keyboards(self) -> int:
        """At startup: put the current buttons on every waiting card (older versions of the bot
        posted fewer). Returns the number of cards changed."""
        n = 0
        for d in self.db.waiting_drafts():
            kb = self._keyboard(d) if d.status == "pending" else regen_keyboard(d.id, d.copy_only)
            try:
                await self.bot.edit_message_reply_markup(chat_id=self.owner_id, message_id=d.owner_msg_id,
                                                         reply_markup=kb)
                n += 1
            except Exception as e:  # noqa: BLE001 - "not modified", deleted card…
                log.debug("cannot refresh buttons of card %s: %s", d.owner_msg_id, e)
        return n

    async def move_cards_to_inbox(self) -> int:
        """Once per Inbox topic (kv cards:topic): re-post every waiting card into it. Cards posted
        before topics were on (or into a deleted Inbox) are elsewhere; old copies are deleted where
        Telegram still allows it (< 48 h). Returns the number of cards moved."""
        inbox = self.chat.thread("inbox")
        if not inbox or self.db.kv_get(_MOVED_KEY) == str(inbox):
            return 0
        now = time.time()
        n = 0
        for d in self.db.waiting_drafts():
            if d.id in self._busy:
                continue
            self._busy.add(d.id)
            try:
                if await self._repost(d, now):
                    n += 1
            except Exception:  # noqa: BLE001 - one card must not stop the rest
                log.exception("moving the card of draft %s failed", d.id)
            finally:
                self._busy.discard(d.id)
        self.db.kv_set(_MOVED_KEY, str(inbox))
        log.info("moved %d waiting card(s) into the Inbox topic", n)
        return n

    async def _repost(self, d: Draft, now: float) -> bool:
        head = f"⏳ waiting {age_text(now - d.created)}"
        if d.status == "pending":
            body = self._copy_body(d, d.text) if d.copy_only else d.text
            kb = self._keyboard(d)
        else:
            body = "⚠️ Drafting or sending failed." + (f"\n\n{d.text}" if d.text else "")
            kb = regen_keyboard(d.id, d.copy_only)
        new = await self._dm(self._dm_text(d.contact_id, f"{head}\n\n{body}", d), kb, silent=True)
        if new is None:
            return False
        old = d.owner_msg_id
        self.db.update_draft(d.id, owner_msg_id=new)
        if not await self.chat.delete_now([old]):
            log.warning("could not delete the old card %s of draft %s", old, d.id)
        self._expire_tied(d.id, self._linger)       # reminders that replied to the old card
        log.info("re-posted the card of draft %s (%s -> %s)", d.id, old, new)
        return True

    async def nudge_unanswered(self) -> int:
        """Nudge the owner about chats waiting on them (see module doc). Returns nudges sent."""
        b = self.app.cfg.bot
        if self.db.paused or b.nudge_after_hours <= 0:
            return 0
        now = time.time()
        rows = self.db.unanswered(now, float(b.nudge_after_hours) * 3600, float(b.nudge_lookback_days) * 86400)
        todo = [(c, mid, ts) for c, mid, ts in rows
                if self.db.nudged(c.tg_id) != mid and c.tg_id not in self._tasks]
        cap = max(1, int(b.nudge_max_per_run))
        batch = todo[:cap]
        more = len(todo) - len(batch)
        sent = 0
        for i, (c, msg_id, ts) in enumerate(batch):
            tail = f"\n\n+{more} more chats waiting" if more > 0 and i == len(batch) - 1 else ""
            try:
                if await self._nudge_one(c, msg_id, age_text(now - ts), tail):
                    sent += 1
            except Exception:  # noqa: BLE001 - one bad chat must not stop the rest
                log.exception("nudge for %s failed", c.tg_id)
        return sent

    async def _nudge_one(self, c: Contact, msg_id: int, age: str, tail: str) -> bool:
        """One nudge: a reminder for an open draft DM, else a fresh (maybe copy-only) suggestion.
        Returns True if the chat now counts as nudged."""
        open_ = self.db.open_drafts(c.tg_id)
        if any(d.status == "generating" or d.id in self._busy for d in open_):
            return False                            # being drafted right now: try next scan
        pending = [d for d in open_ if d.status == "pending" and d.owner_msg_id]
        if pending:
            mid = await self._dm(f"⏰ {c.name} is still waiting for your answer ({age}).{tail}",
                                 reply_to=pending[-1].owner_msg_id)
            if mid is None:
                return False
            self._tie(pending[-1].id, mid)          # deleted together with the card
            self.db.mark_nudged(c.tg_id, msg_id)
            return True
        for old in self.db.closable_drafts(c.tg_id):
            self.db.update_draft(old.id, status="cancelled")
            await self._close_dm(old, "↪️ superseded by a newer draft")
        in_window = bool(c.connection_id) and c.last_incoming_ts and \
            time.time() <= c.last_incoming_ts + float(self.app.cfg.bot.draft_expiry_hours) * 3600
        copy_only = not in_window
        draft = self.db.create_draft(c.tg_id, c.tg_id, c.connection_id or "", msg_id, copy_only=copy_only)
        self.db.mark_nudged(c.tg_id, msg_id)      # once per message, even if drafting fails below
        try:
            text = await self._llm_text(c, nudge_instruction(age))
        except Exception as e:  # noqa: BLE001
            await self._fail_llm(draft, e)
            return True
        if not self._still(draft.id, "generating"):  # owner answered meanwhile
            return True
        body = f"⏰ Waiting {age}\n\n" + (f"{COPY_NOTE}\n\n{text}" if copy_only else text) + tail
        msg = await self._dm(self._dm_text(c.tg_id, body), self._keyboard(draft))
        if msg is None:
            self.db.update_draft(draft.id, text=text, status="failed")
            return True
        if not self._still(draft.id, "generating"):  # cancelled while the DM was in flight
            self.db.update_draft(draft.id, text=text, owner_msg_id=msg)
            await self._close_dm(self.db.get_draft(draft.id), "↪️ no longer needed")
            return True
        self.db.update_draft(draft.id, text=text, status="pending", owner_msg_id=msg)
        return True

    async def shutdown(self) -> None:
        """Cancel debounce / drafting tasks."""
        tasks = [t for t in self._tasks.values() if not t.done()]
        self._tasks.clear()
        for t in tasks:
            t.cancel()
        for t in tasks:
            with contextlib.suppress(BaseException):
                await t


def build_drafts_router(app: AppContext) -> Router:
    """Router with the callback_query handler for data starting with 'd:' (owner only) and the
    owner-DM handler for replies to an edit prompt / open draft DM (include before the owner router)."""
    router = Router(name="drafts")

    @router.callback_query(F.data.startswith("d:"))
    async def _on_cb(cq: CallbackQuery) -> None:
        if app.drafts is None:
            with contextlib.suppress(Exception):
                await cq.answer()
            return
        await app.drafts.on_callback(cq)

    def _is_draft_reply(msg: Message) -> bool:
        return app.drafts is not None and app.drafts.classify_reply(msg) is not None

    @router.message(_is_draft_reply)
    async def _on_reply(msg: Message) -> None:
        await app.drafts.on_owner_edit(msg)

    return router
