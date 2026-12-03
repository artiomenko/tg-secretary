"""Application wiring and run loop.

main(config_path):
  load_config, validate_for_run (exit 2 with messages), paths.ensure(), single-instance lock
  (state/bot.lock via msvcrt.locking on Windows / fcntl elsewhere; exit 3 if held),
  logging (SafeRotatingFileHandler logs/secretary.log 1MB x3 + stderr), FTS5 probe (exit 4),
  kb.ensure_owner_file(paths, app_dir/'agent/templates/owner.md'),
  build AppContext, Bot(token), Dispatcher with routers:
    groups router (secretary/groups.py, first): group messages/edits, my_chat_member, the add-to-group
      picker result and /groups
    business router: business_connection -> ingestor.on_connection (+ DM owner on enable/disable, warn if
      no reply rights); business_message -> ingestor.on_message -> drafts.on_incoming / on_owner_message;
      edited_business_message -> on_edited; deleted_business_messages -> on_deleted
    drafts router (callbacks), owner router (must come after drafts so draft-edit replies win:
      owner text replying to a draft -> drafts.on_owner_edit first)
  drafts.recover() (restart recovery),
  OwnerChat (secretary/owner_chat.py): ensure_topics() at startup (📥 Inbox / 🗂 History), tick() every 2 s
  (deletes due messages, refreshes the pinned summary),
  background tasks: index.run, periodic fts.refresh in a worker thread (fts_rescan_seconds), drafts.expire_old
  + drafts.refresh_cards (re-post waiting cards before the 48 h delete limit) every 10 min,
  daily digest at bot.digest_time (local) via owner.build_digest.
  unanswered-chat nudges every bot.nudge_interval_minutes via DraftManager.nudge_unanswered.
  dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types()); graceful shutdown flushes index.

Exit codes: 0 ok, 2 invalid config, 3 another instance holds the lock, 4 SQLite without FTS5,
1 unexpected crash.
"""
from __future__ import annotations

import asyncio
import contextlib
import inspect
import logging
import os
import sqlite3
import sys
from datetime import datetime, timedelta
from pathlib import Path
from typing import IO, Any, Callable

from aiogram import Bot, Dispatcher, Router
from aiogram.types import BotCommand, BotCommandScopeChat, BusinessConnection, BusinessMessagesDeleted, Message

from . import kb, updates
from .adoption import Adopter
from .app_context import AppContext
from .common.config import Config, load_config, validate_for_run
from .common.journal import Journal
from .common.llm import LLM
from .common.logs import SafeRotatingFileHandler, setup_file_logging  # noqa: F401 (re-export)
from .context import ContextPacker
from .feedback import FeedbackLog
from .drafts import TG_MAX, DraftManager, _cut, build_drafts_router, split_message
from .style import StyleExamples
from .fts import FtsIndex
from .groups import build_groups_router, learn_owner_username
from .history import HistoryStore
from .index_md import IndexWriter
from .ingest import Ingestor, can_reply
from .owner import build_digest, build_owner_router, digest_keyboard, forget_digest, remember_digest
from .owner_chat import NO_TOPICS_HINT, OwnerChat
from .store import BotDB

log = logging.getLogger("secretary")

EXIT_OK, EXIT_CRASH, EXIT_CONFIG, EXIT_LOCKED, EXIT_NO_FTS = 0, 1, 2, 3, 4
EXPIRE_EVERY = 600
CHAT_TICK = 2                   # seconds between bot chat cleanups / summary refreshes
NUDGE_FIRST_DELAY = 120
NO_REPLY_RIGHTS = ("⚠️ Business connection has no reply rights — enable 'Reply to messages' in "
                   "Telegram Business → Chatbots, otherwise drafts cannot be sent.")


# ---- process helpers ---------------------------------------------------------------
def _err(text: str) -> None:
    if sys.stderr is not None:          # pythonw has no stderr
        with contextlib.suppress(Exception):
            print(text, file=sys.stderr)


def _log_file_line(cfg: Config, text: str) -> None:
    """Best-effort line in the log file before logging is configured (pythonw has no console)."""
    with contextlib.suppress(Exception):
        cfg.paths.logs_dir.mkdir(parents=True, exist_ok=True)
        with open(cfg.paths.logs_dir / "secretary.log", "a", encoding="utf-8") as f:
            f.write(f"{datetime.now():%Y-%m-%d %H:%M:%S} ERROR secretary: {text}\n")


def acquire_lock(path: Path) -> IO[bytes] | None:
    """Exclusive non-blocking lock on `path`. Returns the open handle (keep it for the process
    lifetime) or None if another process/handle holds it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    f = open(path, "a+b")
    try:
        if os.name == "nt":
            import msvcrt
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        f.close()
        return None
    return f


def release_lock(f: IO[bytes] | None) -> None:
    if f is None:
        return
    with contextlib.suppress(Exception):
        if os.name == "nt":
            import msvcrt
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
    with contextlib.suppress(Exception):
        f.close()


def has_fts5() -> bool:
    try:
        con = sqlite3.connect(":memory:")
        try:
            con.execute("CREATE VIRTUAL TABLE t USING fts5(x)")
        finally:
            con.close()
        return True
    except sqlite3.Error:
        return False


def setup_logging(cfg: Config) -> None:
    setup_file_logging(cfg.paths.logs_dir / "secretary.log")
    logging.getLogger("aiogram.event").setLevel(logging.WARNING)
    logging.getLogger("httpx").setLevel(logging.WARNING)


def next_digest_at(now: datetime, digest_time: str) -> datetime | None:
    """Next local datetime for 'HH:MM' strictly after `now`; None if empty/invalid."""
    digest_time = (digest_time or "").strip()
    if not digest_time:
        return None
    try:
        hh, mm = (int(x) for x in digest_time.split(":", 1))
        at = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
    except ValueError:
        return None
    if at <= now:
        at += timedelta(days=1)
    return at


# ---- wiring ---------------------------------------------------------------------------
async def _notify_owner(app: AppContext, bot: Bot, text: str, *, ttl: float | None = None) -> None:
    """DM the owner (Inbox topic); deleted after `ttl` seconds when given."""
    if app.owner_chat is not None:
        await app.owner_chat.send(text, ttl=ttl)
        return
    try:
        await bot.send_message(chat_id=app.cfg.telegram.owner_id, text=_cut(text, TG_MAX))
    except Exception as e:  # noqa: BLE001 - owner may not have /start-ed the bot yet
        log.warning("cannot DM owner: %s", e)


_FOREIGN_KEY = "foreignconn:{}"


async def _notify_foreign(app: AppContext, bot: Bot, conn_id: str, user_id: int) -> None:
    """Tell the owner about a foreign business connection — once per connection id."""
    key = _FOREIGN_KEY.format(conn_id)
    if app.db.kv_get(key):
        return
    app.db.kv_set(key, str(user_id))
    await _notify_owner(app, bot, f"⚠️ Ignored a business connection from another account (user id {user_id}).")


async def _connection_ok(app: AppContext, bot: Bot, conn_id: str | None) -> bool:
    """Only business connections of the owner's account are processed. Foreign connections are
    cached in the connections table (user_id != owner) so Telegram is asked only once."""
    if not conn_id:
        return False
    owner = app.cfg.telegram.owner_id
    c = app.db.get_connection(conn_id)
    if c is not None:
        return c.user_id == owner
    try:
        conn = await bot.get_business_connection(business_connection_id=conn_id)
    except Exception as e:  # noqa: BLE001
        log.warning("cannot verify business connection %s: %s", conn_id, e)
        return False
    app.ingestor.on_connection(conn)
    if conn.user.id != owner:
        log.warning("ignoring business connection %s of foreign user %s", conn_id, conn.user.id)
        await _notify_foreign(app, bot, conn_id, conn.user.id)
        return False
    return True


async def handle_business_message(app: AppContext, msg: Message) -> None:
    res = app.ingestor.on_message(msg)
    if res is None or app.drafts is None:
        return
    if not res.from_owner:
        app.drafts.on_incoming(res)
    elif msg.sender_business_bot is None:
        # typed by the owner himself (not our own reply echoing back)
        await app.drafts.on_owner_message(res)


def build_business_router(app: AppContext) -> Router:
    router = Router(name="business")
    owner = app.cfg.telegram.owner_id

    @router.business_connection()
    async def _on_connection(conn: BusinessConnection, bot: Bot) -> None:
        try:
            if conn.user.id != owner:
                log.warning("business connection %s from foreign user %s ignored", conn.id, conn.user.id)
                app.ingestor.on_connection(conn)        # cached as foreign: no API lookups per message
                await _notify_foreign(app, bot, conn.id, conn.user.id)
                return
            app.ingestor.on_connection(conn)
            log.info("business connection %s enabled=%s can_reply=%s", conn.id, conn.is_enabled, can_reply(conn))
            ttl = None
            if not conn.is_enabled:
                text = "⛔ Business connection disabled — the secretary no longer sees your chats."
            elif not can_reply(conn):
                text = "🔗 Business connection active.\n" + NO_REPLY_RIGHTS
            else:
                text = "✅ Business connection active — the secretary is recording and drafting."
                ttl = float(app.cfg.bot.dm_note_ttl_seconds)
            await _notify_owner(app, bot, text, ttl=ttl)
        except Exception:  # noqa: BLE001
            log.exception("business_connection handling failed")

    @router.business_message()
    async def _on_message(msg: Message, bot: Bot) -> None:
        try:
            if await _connection_ok(app, bot, msg.business_connection_id):
                await handle_business_message(app, msg)
        except Exception:  # noqa: BLE001
            log.exception("business_message handling failed")

    @router.edited_business_message()
    async def _on_edited(msg: Message, bot: Bot) -> None:
        try:
            if await _connection_ok(app, bot, msg.business_connection_id):
                app.ingestor.on_edited(msg)
        except Exception:  # noqa: BLE001
            log.exception("edited_business_message handling failed")

    @router.deleted_business_messages()
    async def _on_deleted(ev: BusinessMessagesDeleted, bot: Bot) -> None:
        try:
            if await _connection_ok(app, bot, ev.business_connection_id):
                app.ingestor.on_deleted(ev)
        except Exception:  # noqa: BLE001
            log.exception("deleted_business_messages handling failed")

    return router


def build_dispatcher(app: AppContext) -> Dispatcher:
    dp = Dispatcher()
    # order matters: drafts (replies to draft DMs) before the owner router's free-text Q&A
    dp.include_routers(build_groups_router(app), build_business_router(app), build_drafts_router(app),
                       build_owner_router(app))
    return dp


def build_app(cfg: Config) -> AppContext:
    paths = cfg.paths
    db = BotDB(paths.bot_db)
    journal = Journal(paths.journal)
    history = HistoryStore(paths)
    index = IndexWriter(db, paths, history, lambda: journal.last_seq, cfg.bot.index_interval_seconds)
    ingestor = Ingestor(cfg, db, journal, history, index)
    adopter = Adopter(cfg, db, journal, index)
    ingestor.adopter = adopter
    fts = FtsIndex.open(paths.bot_db, paths)
    feedback = FeedbackLog(paths.feedback)
    style = StyleExamples(cfg.bot, history, db, feedback)
    packer = ContextPacker(cfg.bot, paths, history, fts, style)
    llm = LLM(cfg.llm)
    return AppContext(cfg=cfg, db=db, journal=journal, history=history, index=index, ingestor=ingestor,
                      fts=fts, packer=packer, llm=llm, adopter=adopter, feedback=feedback)


# ---- background loops ---------------------------------------------------------------------
async def _wait(stop: asyncio.Event, seconds: float) -> bool:
    """Sleep up to `seconds`; True if stop was set."""
    with contextlib.suppress(asyncio.TimeoutError):
        await asyncio.wait_for(stop.wait(), timeout=max(seconds, 0.01))
    return stop.is_set()


async def _every(stop: asyncio.Event, seconds: float, fn: Callable[[], Any], name: str,
                 *, first_delay: float | None = None) -> None:
    delay = seconds if first_delay is None else first_delay
    while not await _wait(stop, delay):
        delay = seconds
        try:
            r = fn()
            if inspect.isawaitable(r):
                await r
        except Exception:  # noqa: BLE001
            log.exception("%s failed", name)


_DIGEST_KEY = "digest:msgs"
MENU = [BotCommand(command="digest", description="Last 24 h activity, open drafts and items")]


async def set_menu(bot: Bot, owner_id: int) -> None:
    """Command menu in the owner's chat only (contacts and groups see none)."""
    try:
        await bot.set_my_commands(MENU, scope=BotCommandScopeChat(chat_id=owner_id))
    except Exception as e:  # noqa: BLE001 - the menu is a nicety; never block startup
        log.warning("cannot set the bot menu: %s", e)


async def send_digest(app: AppContext, bot: Bot, text: str) -> None:
    """Send the daily digest with a ✅ Read button on its last part; the previous one is deleted
    (one digest in the chat at a time)."""
    chat = app.owner_chat
    parts = split_message(text, TG_MAX)
    if chat is None:
        for i, part in enumerate(parts):
            await bot.send_message(chat_id=app.cfg.telegram.owner_id, text=part,
                                   reply_markup=digest_keyboard() if i == len(parts) - 1 else None)
        return
    ids = []
    for i, part in enumerate(parts):
        mid = await chat.send(part, digest_keyboard() if i == len(parts) - 1 else None)
        if mid is not None:
            ids.append(mid)
    old = [int(x) for x in (app.db.kv_get(_DIGEST_KEY) or "").split(",") if x.isdigit()]
    for x in old:
        chat.expire(x, 1)
    if old:
        forget_digest(app, old[-1])
    remember_digest(app, ids)
    app.db.kv_set(_DIGEST_KEY, ",".join(map(str, ids)))


async def _digest_loop(app: AppContext, bot: Bot, stop: asyncio.Event) -> None:
    while not stop.is_set():
        at = next_digest_at(datetime.now(), app.cfg.bot.digest_time)
        if at is None:
            if app.cfg.bot.digest_time.strip():
                log.warning("invalid bot.digest_time %r; daily digest disabled", app.cfg.bot.digest_time)
            return
        # sleep in chunks so clock changes / sleep-resume are picked up
        while not stop.is_set() and datetime.now() < at:
            if await _wait(stop, min((at - datetime.now()).total_seconds(), 600)):
                return
        try:
            text = await build_digest(app)
            await send_digest(app, bot, text)
        except Exception:  # noqa: BLE001
            log.exception("daily digest failed")
        await _wait(stop, 61)       # never fire twice in the same minute


async def _maintain(app: AppContext) -> None:
    """Every EXPIRE_EVERY: expire old drafts, then re-post cards close to Telegram's 48 h limit."""
    await app.drafts.expire_old()
    await app.drafts.refresh_cards()


async def _run(cfg: Config) -> int:
    app = build_app(cfg)
    bot = Bot(cfg.telegram.token)
    app.owner_chat = OwnerChat(cfg, app.db, bot)
    app.drafts = DraftManager(app, bot)
    if app.adopter is not None:
        app.adopter.notify = lambda text: asyncio.get_running_loop().create_task(_notify_owner(app, bot, text))
    dp = build_dispatcher(app)
    stop = asyncio.Event()
    tasks = [
        asyncio.create_task(app.index.run(stop), name="index"),
        asyncio.create_task(_every(stop, cfg.bot.fts_rescan_seconds, lambda: asyncio.to_thread(app.fts.refresh),
                                   "fts.refresh",
                                   first_delay=1), name="fts"),
        asyncio.create_task(_every(stop, EXPIRE_EVERY, lambda: _maintain(app), "drafts.maintenance",
                                   first_delay=30), name="expire"),
        asyncio.create_task(_every(stop, CHAT_TICK, app.owner_chat.tick, "owner_chat.tick",
                                   first_delay=CHAT_TICK), name="owner_chat"),
        asyncio.create_task(_digest_loop(app, bot, stop), name="digest"),
    ]
    if cfg.bot.update_check:
        tasks.append(asyncio.create_task(
            _every(stop, updates.CHECK_EVERY, lambda: updates.check(app, lambda t: _notify_owner(app, bot, t)),
                   "updates.check", first_delay=120), name="updates"))
    if cfg.bot.nudge_after_hours > 0:
        # first scan after recover()'s re-queued drafts have had time to land as pending DMs
        tasks.append(asyncio.create_task(
            _every(stop, max(float(cfg.bot.nudge_interval_minutes), 1) * 60, app.drafts.nudge_unanswered,
                   "drafts.nudge", first_delay=max(float(cfg.bot.debounce_seconds), 0) + NUDGE_FIRST_DELAY),
            name="nudge"))
    try:
        await learn_owner_username(app, bot)
        topics = await app.owner_chat.ensure_topics()
        await set_menu(bot, int(cfg.telegram.owner_id))
        try:
            requeued = await app.drafts.recover()
            if requeued:
                log.info("re-queued drafting for %d contact(s)", requeued)
        except Exception:  # noqa: BLE001
            log.exception("draft recovery failed")
        try:
            await app.drafts.refresh_keyboards()            # current buttons on cards posted by older versions
            if topics:
                await app.drafts.move_cards_to_inbox()      # once: cards posted before topics were on
        except Exception:  # noqa: BLE001
            log.exception("updating waiting cards failed")
        n = len(app.db.list_contacts())
        paused = " · PAUSED" if app.db.paused else ""
        hint = "" if topics or not cfg.bot.dm_topics else "\n\n" + NO_TOPICS_HINT
        await _notify_owner(app, bot, f"Secretary online · {n} contacts · default mode {cfg.bot.default_mode}"
                                      f"{paused}. /help for commands.{hint}",
                            ttl=None if hint else float(cfg.bot.dm_note_ttl_seconds))
        log.info("polling started")
        await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
    finally:
        log.info("shutting down")
        stop.set()
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        with contextlib.suppress(Exception):
            await app.drafts.shutdown()
        app.index.flush()
        with contextlib.suppress(Exception):
            await bot.session.close()
        with contextlib.suppress(Exception):
            app.fts.close()
        app.db.close()
    return EXIT_OK


def main(config_path: str | Path = "config.toml") -> int:
    try:
        cfg = load_config(config_path)
    except Exception as e:  # noqa: BLE001 - TOML syntax, unknown keys, bad values
        _err(f"Invalid config {config_path}: {e}")
        return EXIT_CONFIG
    problems = validate_for_run(cfg)
    if problems:
        text = f"Invalid config {config_path}:\n  - " + "\n  - ".join(problems)
        _err(text)
        _log_file_line(cfg, text.replace("\n", " "))
        return EXIT_CONFIG
    paths = cfg.paths
    try:
        paths.ensure()
    except OSError as e:
        _err(f"Cannot create data folder {paths.data_dir}: {e}")
        return EXIT_CONFIG
    lock = acquire_lock(paths.state_dir / "bot.lock")
    if lock is None:
        msg = f"Another secretary instance holds {paths.state_dir / 'bot.lock'}; exiting."
        _err(msg)
        _log_file_line(cfg, msg)
        return EXIT_LOCKED
    try:
        setup_logging(cfg)
        log.info("starting secretary (data %s, pid %s)", paths.data_dir, os.getpid())
        if not has_fts5():
            msg = ("This Python's SQLite has no FTS5 support. Use the python.org build of "
                   "Python 3.11+ (it includes FTS5).")
            log.error(msg)
            _err(msg)
            return EXIT_NO_FTS
        kb.ensure_owner_file(paths, cfg.app_dir / "agent" / "templates" / "owner.md")
        try:
            return asyncio.run(_run(cfg))
        except KeyboardInterrupt:
            return EXIT_OK
        except Exception:  # noqa: BLE001
            log.exception("secretary crashed")
            return EXIT_CRASH
    finally:
        release_lock(lock)
