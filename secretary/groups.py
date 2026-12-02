"""Group chats (CONTRACT §12): the bot is a member of the owner's groups, records every message and
suggests replies the owner sends themself. The bot never posts in a group.

Router (include before the drafts and owner routers):
  message / edited_message in group|supergroup -> ingestor.on_message / on_edited ->
      drafts.on_group_incoming (participant) or drafts.on_owner_message (the owner wrote: closes drafts)
  my_chat_member: the bot was added by the owner -> contact row + DM (warns when privacy mode hides
      messages); added by anyone else -> leave the group + DM; removed -> mode ignore + DM
  owner DM with chat_shared (the "➕ Add to group" picker): confirm, or send a startgroup link when the
      bot is not in the chosen group yet
  /groups (owner DM): list groups with their modes + the picker keyboard

Telegram setup: @BotFather -> /setprivacy -> Disable, otherwise a member bot only sees commands,
mentions and replies to itself (an admin bot sees everything either way).
"""
from __future__ import annotations

import contextlib
import logging

from aiogram import Bot, F, Router
from aiogram.filters import Command
from aiogram.types import (ChatMemberUpdated, KeyboardButton, KeyboardButtonRequestChat, Message,
                           ReplyKeyboardMarkup)

from .app_context import AppContext
from .drafts import TG_MAX, _cut
from .ingest import GROUP_TYPES

log = logging.getLogger(__name__)

REQUEST_ID = 1201                    # request_id of the "Add to group" picker button
ADD_BUTTON = "➕ Add to group"
IN_GROUP = ("member", "administrator", "creator", "restricted")
# message kinds that are content (everything else is a service message: joins, title changes, pins…)
CONTENT_TYPES = {"text", "photo", "voice", "sticker", "video_note", "animation", "video", "audio", "document",
                 "location", "venue", "contact", "poll", "dice", "story"}
PRIVACY_WARNING = ("⚠️ I can only see mentions and replies in this group: privacy mode is on. In @BotFather run "
                   "/setprivacy → Disable for this bot, then remove and re-add it to the group "
                   "(or make it an admin).")


def add_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text=ADD_BUTTON, request_chat=KeyboardButtonRequestChat(
            request_id=REQUEST_ID, chat_is_channel=False, request_title=True, request_username=True))]],
        resize_keyboard=True, one_time_keyboard=True)


async def notify(app: AppContext, bot: Bot, text: str, markup=None, *, ttl: float | None = None) -> None:
    """DM the owner (Inbox topic); deleted after `ttl` seconds when given."""
    if app.owner_chat is not None:
        await app.owner_chat.send(text, markup, ttl=ttl)
        return
    try:
        await bot.send_message(chat_id=app.cfg.telegram.owner_id, text=_cut(text, TG_MAX), reply_markup=markup)
    except Exception as e:  # noqa: BLE001
        log.warning("cannot DM owner: %s", e)


def _note_ttl(app: AppContext) -> float:
    return float(app.cfg.bot.dm_note_ttl_seconds)


def _expire(app: AppContext, msg_id: int, ttl: float) -> None:
    if app.owner_chat is not None:
        app.owner_chat.expire(msg_id, ttl)


async def learn_owner_username(app: AppContext, bot: Bot) -> None:
    """Owner's @username, so '@owner' mentions in groups are recognised (best effort, at startup)."""
    with contextlib.suppress(Exception):
        chat = await bot.get_chat(app.cfg.telegram.owner_id)
        if chat.username:
            app.ingestor.owner_usernames.add(chat.username.casefold())


def format_groups(app: AppContext) -> str:
    groups = [c for c in app.db.list_contacts() if c.is_group]
    if not groups:
        return ("No groups yet. Tap “➕ Add to group” below and pick a group: I will record it and suggest "
                "replies when someone addresses you. I never write in groups myself.")
    lines = ["Groups (I record them and suggest replies you send yourself):"]
    for c in groups:
        handle = f" @{c.username}" if c.username else ""
        lines.append(f"• {c.name}{handle} — {c.mode}")
    lines.append("Change with /mode <group> draft|ignore. Add another with the button below.")
    return "\n".join(lines)


def _set_mode(app: AppContext, contact_id: int, mode: str) -> bool:
    c = app.db.get_contact(contact_id)
    if c is None or c.mode == mode:
        return False
    app.db.update_contact(contact_id, mode=mode)
    app.journal.append("mode_change", str(contact_id), mode=mode)
    app.index.mark_dirty()
    return True


async def on_my_chat_member(app: AppContext, bot: Bot, ev: ChatMemberUpdated) -> None:
    if ev.chat.type not in GROUP_TYPES:
        return
    owner = app.cfg.telegram.owner_id
    old, new = ev.old_chat_member.status, ev.new_chat_member.status
    title = ev.chat.title or str(ev.chat.id)
    if new in IN_GROUP and old not in IN_GROUP:
        if ev.from_user is None or ev.from_user.id != owner:
            who = ev.from_user.full_name if ev.from_user else "someone"
            log.warning("added to group %s by %s; leaving", ev.chat.id, who)
            with contextlib.suppress(Exception):
                await bot.leave_chat(ev.chat.id)
            await notify(app, bot, f"⚠️ {who} added me to the group “{title}”. Only you can add me to groups, "
                                   "so I left it.")
            return
        c, _ = app.ingestor.ensure_group(ev.chat)
        if c.mode == "ignore":
            _set_mode(app, c.tg_id, "draft")
        app.index.mark_dirty()
        text = f"✅ Watching the group “{title}”: I record it and suggest replies when someone addresses you."
        ttl: float | None = _note_ttl(app)
        me = await bot.me()
        if not me.can_read_all_group_messages and new != "administrator":
            text += "\n\n" + PRIVACY_WARNING
            ttl = None                          # needs action: stays
        await notify(app, bot, text, ttl=ttl)
    elif new not in IN_GROUP and old in IN_GROUP:
        c = app.db.get_contact(ev.chat.id)
        if c is not None:
            _set_mode(app, c.tg_id, "ignore")
        await notify(app, bot, f"👋 I am no longer in the group “{title}”; its history is kept.", ttl=_note_ttl(app))


async def on_chat_shared(app: AppContext, bot: Bot, msg: Message) -> None:
    shared = msg.chat_shared
    if shared is None or shared.request_id != REQUEST_ID:
        return
    member = None
    with contextlib.suppress(Exception):
        member = await bot.get_chat_member(shared.chat_id, (await bot.me()).id)
    title = shared.title or str(shared.chat_id)
    _expire(app, msg.message_id, _note_ttl(app))       # the picker's "chat shared" message
    if member is not None and member.status in IN_GROUP:
        await notify(app, bot, f"✅ I am in “{title}”.", ttl=_note_ttl(app))
        return
    me = await bot.me()
    await notify(app, bot, f"I am not in “{title}” yet. Open this link and pick the group to add me:\n"
                           f"https://t.me/{me.username}?startgroup=add")


async def handle_group_message(app: AppContext, msg: Message, *, edited: bool = False) -> None:
    if msg.content_type not in CONTENT_TYPES:
        return                                  # service message (joins, pins, title changes…)
    res = app.ingestor.on_edited(msg) if edited else app.ingestor.on_message(msg)
    if res is None or app.drafts is None or edited:
        return
    if res.from_owner:
        await app.drafts.on_owner_message(res)
    else:
        app.drafts.on_group_incoming(res)


def build_groups_router(app: AppContext) -> Router:
    router = Router(name="groups")
    owner = app.cfg.telegram.owner_id
    in_group = F.chat.type.in_(set(GROUP_TYPES))
    owner_dm = (F.chat.type == "private") & (F.from_user.id == owner)

    @router.message(in_group)
    async def _on_message(msg: Message) -> None:
        try:
            await handle_group_message(app, msg)
        except Exception:  # noqa: BLE001
            log.exception("group message handling failed")

    @router.edited_message(in_group)
    async def _on_edited(msg: Message) -> None:
        try:
            await handle_group_message(app, msg, edited=True)
        except Exception:  # noqa: BLE001
            log.exception("group edit handling failed")

    @router.my_chat_member()
    async def _on_member(ev: ChatMemberUpdated, bot: Bot) -> None:
        try:
            await on_my_chat_member(app, bot, ev)
        except Exception:  # noqa: BLE001
            log.exception("my_chat_member handling failed")

    @router.message(owner_dm, F.chat_shared)
    async def _on_shared(msg: Message, bot: Bot) -> None:
        try:
            await on_chat_shared(app, bot, msg)
        except Exception:  # noqa: BLE001
            log.exception("chat_shared handling failed")

    @router.message(owner_dm, Command("groups"))
    async def _cmd_groups(msg: Message, bot: Bot) -> None:
        ttl = float(app.cfg.bot.dm_command_ttl_seconds)
        _expire(app, msg.message_id, ttl)
        await notify(app, bot, format_groups(app), add_keyboard(), ttl=ttl)

    return router
