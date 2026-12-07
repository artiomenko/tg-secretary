"""Bot chat tidiness: topics, self-deleting messages, pinned summary, 48 h card refresh."""
import sqlite3
import time
from types import SimpleNamespace

import pytest

from secretary.app_context import AppContext
from secretary.common.config import Config, Paths
from secretary.drafts import DraftManager
from secretary.bot_app import send_digest
from secretary.owner import DIGEST_CB, _safe, on_digest_read
from secretary.owner_chat import OwnerChat
from secretary.store import BotDB

OWNER = 1000
CID = 42


class TopicBot:
    """Fake Bot API with forum topics in the private chat."""

    def __init__(self, topics=True):
        self.topics = topics
        self.created: list[str] = []
        self.sent: list[dict] = []
        self.edits: list[dict] = []
        self.deleted: list[int] = []
        self.pinned: list[int] = []
        self.gone_threads: set[int] = set()
        self.deleted_topics: list[int] = []
        self.topic_delete_fails = False
        self.undeletable: set[int] = set()
        self._mid = 100
        self._tid = 10

    async def me(self):
        return SimpleNamespace(id=777, has_topics_enabled=self.topics)

    async def create_forum_topic(self, chat_id, name, **kw):
        self._tid += 1
        self.created.append(name)
        return SimpleNamespace(message_thread_id=self._tid, name=name)

    async def delete_forum_topic(self, chat_id, message_thread_id, **kw):
        if self.topic_delete_fails:
            raise RuntimeError("Bad Request: TOPIC_ID_INVALID")
        self.deleted_topics.append(message_thread_id)
        return True

    async def send_message(self, chat_id, text, **kw):
        if kw.get("message_thread_id") in self.gone_threads:
            raise RuntimeError("Telegram server says - Bad Request: message thread not found")
        self._mid += 1
        self.sent.append({"chat_id": chat_id, "text": text, "message_id": self._mid, **kw})
        return SimpleNamespace(message_id=self._mid)

    async def edit_message_text(self, chat_id, message_id, text, **kw):
        if message_id in self.deleted:
            raise RuntimeError("Bad Request: message to edit not found")
        self.edits.append({"message_id": message_id, "text": text, **kw})
        return True

    async def delete_messages(self, chat_id, message_ids):
        if set(message_ids) & self.undeletable:
            raise RuntimeError("Bad Request: message can't be deleted")
        self.deleted.extend(message_ids)
        return True

    async def delete_message(self, chat_id, message_id):
        if message_id in self.undeletable:
            raise RuntimeError("Bad Request: message can't be deleted")
        self.deleted.append(message_id)
        return True

    async def pin_chat_message(self, chat_id, message_id, **kw):
        self.pinned.append(message_id)
        return True


@pytest.fixture
def env(tmp_path):
    paths = Paths(tmp_path / "data")
    paths.ensure()
    cfg = Config(paths=paths)
    cfg.telegram.owner_id = OWNER
    db = BotDB(paths.bot_db)
    db.insert_contact(CID, "Anna", "anna_p", "draft", "c1")
    bot = TopicBot()
    app = AppContext(cfg=cfg, db=db, journal=None, history=None, index=None, ingestor=None, fts=None,
                     packer=None, llm=None)
    app.owner_chat = OwnerChat(cfg, db, bot)
    app.drafts = DraftManager(app, bot)
    yield SimpleNamespace(app=app, cfg=cfg, db=db, bot=bot, chat=app.owner_chat, dm=app.drafts)
    db.close()


def pending(e, text="See you Friday", card=None, ts=None):
    d = e.db.create_draft(CID, CID, "c1", 7)
    e.db.update_draft(d.id, text=text, status="pending", owner_msg_id=card or 900 + d.id)
    if ts is not None:
        e.db.update_draft(d.id, owner_msg_ts=ts)
    return e.db.get_draft(d.id)


def cleanup_rows(e):
    return {r["msg_id"]: r["delete_at"] for r in e.db.conn.execute("SELECT * FROM dm_cleanup")}


# ---- topics -----------------------------------------------------------------------------
async def test_topics_created_once_and_reused(env):
    assert await env.chat.ensure_topics() is True
    assert env.bot.created == ["📥 Inbox"]
    inbox = env.chat.topics["inbox"]
    again = OwnerChat(env.cfg, env.db, env.bot)
    assert await again.ensure_topics() is True
    assert env.bot.created == ["📥 Inbox"]                         # id came from kv
    assert again.topics == {"inbox": inbox}
    await again.send("hi")
    await again.history("line")                     # outside the topics: seen in "All"
    assert [s.get("message_thread_id") for s in env.bot.sent] == [inbox, None]
    assert env.bot.sent[1]["disable_notification"] is True


async def test_old_history_topic_is_deleted_at_startup(env):
    env.db.kv_set("topic:history", "42")
    assert await env.chat.ensure_topics() is True
    assert env.bot.deleted_topics == [42] and env.db.kv_get("topic:history") is None
    assert "history" not in env.chat.topics
    env.db.kv_set("topic:history", "43")
    env.bot.topic_delete_fails = True               # already gone: startup goes on, key forgotten
    assert await OwnerChat(env.cfg, env.db, env.bot).ensure_topics() is True
    assert env.db.kv_get("topic:history") is None


async def test_flat_mode_without_topics(env):
    env.bot.topics = False
    assert await env.chat.ensure_topics() is False
    await env.chat.send("hi")
    await env.chat.history("line")                  # flat mode: no handled-draft line
    assert len(env.bot.sent) == 1 and "message_thread_id" not in env.bot.sent[0]
    assert env.bot.created == []


async def test_dm_topics_off_in_config(env):
    env.cfg.bot.dm_topics = False
    assert await env.chat.ensure_topics() is False
    assert env.chat.topics_available is True and env.bot.created == []


async def test_deleted_topic_is_recreated(env):
    await env.chat.ensure_topics()
    old = env.chat.topics["inbox"]
    env.bot.gone_threads.add(old)
    mid = await env.chat.send("hello", reply_to=5)
    assert mid is not None
    new = env.chat.topics["inbox"]
    assert new != old and env.db.kv_get("topic:inbox") == str(new)
    assert env.bot.sent[-1]["message_thread_id"] == new
    assert "reply_to_message_id" not in env.bot.sent[-1]


# ---- deleting ---------------------------------------------------------------------------
async def test_tick_deletes_only_due_messages(env):
    await env.chat.ensure_topics()
    env.chat.expire(1, 0.01)
    env.chat.expire(2, 3600)
    env.chat.expire(3, 0)                           # 0 = keep
    time.sleep(0.02)
    await env.chat.tick()
    assert 1 in env.bot.deleted and 2 not in env.bot.deleted and 3 not in env.bot.deleted
    assert set(cleanup_rows(env)) == {2}


async def test_failed_delete_is_dropped_silently(env):
    await env.chat.ensure_topics()
    env.bot.undeletable.add(1)
    env.chat.expire(1, 0.01)
    time.sleep(0.02)
    await env.chat.tick()
    assert 1 not in env.bot.deleted and cleanup_rows(env) == {}


# ---- pinned summary ---------------------------------------------------------------------------
async def test_summary_posted_pinned_and_edited_on_change(env):
    await env.chat.ensure_topics()
    await env.chat.tick()
    [s] = env.bot.sent
    assert s["text"] == "📭 Nothing waiting" and s["message_thread_id"] == env.chat.topics["inbox"]
    assert env.bot.pinned == [s["message_id"]]
    await env.chat.tick()
    assert env.bot.edits == [] and len(env.bot.sent) == 1          # unchanged: no edit
    pending(env)
    await env.chat.tick()
    assert len(env.bot.edits) == 1 and env.bot.edits[0]["message_id"] == s["message_id"]
    assert env.bot.edits[0]["text"].startswith("📥 1 waiting · Anna")


async def test_summary_recreated_when_deleted(env):
    await env.chat.ensure_topics()
    await env.chat.tick()
    first = env.bot.sent[0]["message_id"]
    env.bot.deleted.append(first)                   # the owner deleted it
    pending(env)
    await env.chat.tick()
    assert env.bot.pinned == [first, env.bot.sent[-1]["message_id"]]
    assert env.db.kv_get("summary:msg") == str(env.bot.sent[-1]["message_id"])


# ---- draft cards ------------------------------------------------------------------------------
async def test_handled_card_is_deleted_and_logged_in_history(env):
    await env.chat.ensure_topics()
    d = pending(env)
    env.dm._tie(d.id, 555)                          # e.g. a nudge reminder
    assert await env.dm._cb_skip(d) == "Skipped"
    assert "⏭ skipped" in env.bot.edits[-1]["text"]
    rows = cleanup_rows(env)
    assert set(rows) == {d.owner_msg_id, 555} and rows[d.owner_msg_id] <= time.time() + 5
    [line] = [s for s in env.bot.sent if "message_thread_id" not in s]
    assert "Anna · ⏭ skipped · «See you Friday»" in line["text"] and line["disable_notification"]


async def test_handled_card_in_flat_mode_has_no_history_line(env):
    env.bot.topics = False
    await env.chat.ensure_topics()
    d = pending(env)
    await env.dm._cb_skip(d)
    assert d.owner_msg_id in cleanup_rows(env) and env.bot.sent == []


async def test_card_refreshed_before_48h(env):
    await env.chat.ensure_topics()
    old = pending(env, ts=time.time() - 45 * 3600)
    fresh = pending(env, text="fresh one")
    assert await env.dm.refresh_cards() == 1
    new = env.db.get_draft(old.id)
    [s] = env.bot.sent
    assert new.owner_msg_id == s["message_id"] != old.owner_msg_id
    assert s["text"].count("⏳ waiting") == 1 and "See you Friday" in s["text"]
    assert s["disable_notification"] and s["message_thread_id"] == env.chat.topics["inbox"]
    assert s["reply_markup"] is not None
    assert env.bot.deleted == [old.owner_msg_id]
    assert env.db.get_draft(fresh.id).owner_msg_id == fresh.owner_msg_id
    assert await env.dm.refresh_cards() == 0         # the new card is fresh
    # the new card's buttons still work
    assert await env.dm._cb_skip(new) == "Skipped"
    assert new.owner_msg_id in cleanup_rows(env)


async def test_refresh_keeps_failed_cards_with_regen(env):
    await env.chat.ensure_topics()
    d = pending(env, ts=time.time() - 45 * 3600)
    env.db.update_draft(d.id, status="failed")
    assert await env.dm.refresh_cards() == 1
    s = env.bot.sent[-1]
    assert "failed" in s["text"]
    assert s["reply_markup"].inline_keyboard[1][0].callback_data == f"d:regen:{d.id}"


def test_new_card_sets_owner_msg_ts(env):
    d = env.db.create_draft(CID, CID, "c1", 7)
    assert d.owner_msg_ts is None
    env.db.update_draft(d.id, owner_msg_id=5)
    assert abs(env.db.get_draft(d.id).owner_msg_ts - time.time()) < 5


def test_old_db_gets_owner_msg_ts_and_cleanup_table(tmp_path):
    p = tmp_path / "bot.db"
    c = sqlite3.connect(p)
    c.execute("""CREATE TABLE drafts (id INTEGER PRIMARY KEY AUTOINCREMENT, contact_id INTEGER NOT NULL,
                 chat_id INTEGER NOT NULL, connection_id TEXT NOT NULL, source_msg_id INTEGER NOT NULL,
                 text TEXT NOT NULL DEFAULT '', status TEXT NOT NULL, owner_msg_id INTEGER,
                 created REAL NOT NULL, updated REAL NOT NULL)""")
    c.execute("INSERT INTO drafts(contact_id, chat_id, connection_id, source_msg_id, status, owner_msg_id, "
              "created, updated) VALUES(1,1,'c',5,'pending',9,0,0)")
    c.commit()
    c.close()
    db = BotDB(p)
    assert db.get_draft(1).owner_msg_ts is None
    assert [d.id for d in db.waiting_drafts()] == [1]
    db.schedule_cleanup(9, 1.0)
    assert db.due_cleanups(2.0) == [9]
    db.close()


# ---- commands -----------------------------------------------------------------------------------
async def test_command_and_answer_expire(env):
    answers = []

    class Msg:
        message_id = 70
        text = "/status"

        async def answer(self, text, **kw):
            answers.append(text)
            return SimpleNamespace(message_id=71)

    async def handler(message):
        return "all good"

    await _safe(handler, env.app)(Msg())
    rows = cleanup_rows(env)
    assert answers == ["all good"] and set(rows) == {70, 71}
    assert rows[70] > time.time() + env.cfg.bot.dm_command_ttl_seconds - 5


# ---- edit in a topic chat -------------------------------------------------------------------
def owner_msg(text, *, reply_to=None, thread=None):
    from datetime import datetime, timezone

    from aiogram.types import Chat, ForumTopicCreated, Message, User
    kw = {}
    if reply_to == "topic":
        kw["reply_to_message"] = Message(message_id=thread, date=datetime.now(timezone.utc),
                                         chat=Chat(id=OWNER, type="private"),
                                         forum_topic_created=ForumTopicCreated(name="Inbox", icon_color=0))
    elif reply_to is not None:
        kw["reply_to_message"] = Message(message_id=reply_to, date=datetime.now(timezone.utc),
                                         chat=Chat(id=OWNER, type="private"), text="x")
    if thread:
        kw["message_thread_id"] = thread
        kw["is_topic_message"] = True
    return Message(message_id=880, date=datetime.now(timezone.utc), chat=Chat(id=OWNER, type="private"),
                   from_user=User(id=OWNER, is_bot=False, first_name="Me"), text=text, **kw)


@pytest.mark.parametrize("reply_to", [None, "topic"])
async def test_edit_text_without_reply_is_sent(env, reply_to):
    await env.chat.ensure_topics()
    env.db.update_contact(CID, last_incoming_ts=time.time())
    d = pending(env)
    assert await env.dm._cb_edit(d) == "Send the new text"
    msg = owner_msg("Привет! Как сам?", reply_to=reply_to, thread=env.chat.topics["inbox"])
    assert env.dm.classify_reply(msg) == ("edit", d.id)
    assert await env.dm.on_owner_edit(msg) is True
    assert env.db.get_draft(d.id).status == "sent"
    assert any(s.get("business_connection_id") == "c1" and s["text"] == "Привет! Как сам?" for s in env.bot.sent)
    assert env.dm.classify_reply(owner_msg("and now a question")) is None      # waiting is over


async def test_plain_message_without_edit_is_a_question(env):
    pending(env)
    assert env.dm.classify_reply(owner_msg("what did Anna say?")) is None


async def test_command_cancels_waiting_edit(env):
    d = pending(env)
    await env.dm._cb_edit(d)
    assert env.dm.classify_reply(owner_msg("/status")) is None
    assert env.dm.classify_reply(owner_msg("hello")) is None


async def test_waiting_edit_cleared_when_draft_closes(env):
    d = pending(env)
    await env.dm._cb_edit(d)
    await env.dm._cb_skip(env.db.get_draft(d.id))
    assert env.dm.classify_reply(owner_msg("hello")) is None


# ---- stale drafts ----------------------------------------------------------------------------
async def test_failed_draft_closed_when_owner_answers(env):
    d = pending(env)
    env.db.update_draft(d.id, status="failed")
    res = SimpleNamespace(contact_id=CID, contact=env.db.get_contact(CID), text="answered", reply_to=None)
    await env.dm.on_owner_message(res)
    assert env.db.get_draft(d.id).status == "cancelled" and d.owner_msg_id in cleanup_rows(env)


async def test_expire_old_closes_stale_failed_and_copy_drafts(env):
    now = time.time()
    failed = pending(env)
    env.db.update_draft(failed.id, status="failed")
    fresh_failed = pending(env)
    env.db.update_draft(fresh_failed.id, status="failed")
    env.db.insert_contact(43, "Bob", None, "draft", "c1")
    copy = env.db.create_draft(43, 43, "c1", 8, copy_only=True)
    env.db.update_draft(copy.id, text="copy me", status="pending", owner_msg_id=990)
    env.db.conn.execute("UPDATE drafts SET created=? WHERE id IN (?,?)", (now - 20 * 86400, failed.id, copy.id))
    env.db.conn.execute("UPDATE drafts SET created=? WHERE id=?", (now - 3600, fresh_failed.id))
    assert await env.dm.expire_old(now) == 2
    assert env.db.get_draft(failed.id).status in ("expired", "cancelled")
    assert env.db.get_draft(copy.id).status == "expired"
    assert env.db.get_draft(fresh_failed.id).status == "failed"


async def test_cards_past_48h_are_not_reposted(env):
    await env.chat.ensure_topics()
    pending(env, ts=time.time() - 50 * 3600)
    assert await env.dm.refresh_cards() == 0 and env.bot.sent == []


async def test_waiting_cards_moved_into_inbox_once(env):
    await env.chat.ensure_topics()
    a, b = pending(env), pending(env, text="second")
    env.bot.undeletable.add(b.owner_msg_id)         # older than 48 h: the old copy stays
    assert await env.dm.move_cards_to_inbox() == 2
    inbox = env.chat.topics["inbox"]
    assert [s["message_thread_id"] for s in env.bot.sent] == [inbox, inbox]
    assert {env.db.get_draft(a.id).owner_msg_id, env.db.get_draft(b.id).owner_msg_id} == \
        {s["message_id"] for s in env.bot.sent}
    assert a.owner_msg_id in env.bot.deleted and b.owner_msg_id not in env.bot.deleted
    assert await env.dm.move_cards_to_inbox() == 0                # once per Inbox topic


async def test_no_move_without_topics(env):
    env.bot.topics = False
    await env.chat.ensure_topics()
    pending(env)
    assert await env.dm.move_cards_to_inbox() == 0 and env.bot.sent == []


# ---- failed cards --------------------------------------------------------------------------------
def test_failed_keyboard_has_write_and_skip():
    from secretary.drafts import regen_keyboard
    kb = [[b.callback_data for b in row] for row in regen_keyboard(5).inline_keyboard]
    assert kb == [["d:edit:5"], ["d:regen:5", "d:skip:5"]]
    kb = [[b.callback_data for b in row] for row in regen_keyboard(5, copy_only=True).inline_keyboard]
    assert kb == [["d:regen:5", "d:skip:5"]]


async def test_write_reply_for_failed_draft(env):
    env.db.update_contact(CID, last_incoming_ts=time.time())
    d = pending(env, text="")
    env.db.update_draft(d.id, status="failed")
    assert await env.dm._cb_edit(env.db.get_draft(d.id)) == "Send the new text"
    msg = owner_msg("I'll write it myself")
    assert await env.dm.on_owner_edit(msg) is True
    assert env.db.get_draft(d.id).status == "sent"
    assert any(s.get("business_connection_id") == "c1" and s["text"] == "I'll write it myself" for s in env.bot.sent)


async def test_older_duplicate_waiting_card_closed(env):
    old, new = pending(env), pending(env)
    env.db.update_draft(old.id, status="failed")
    env.db.update_draft(new.id, status="failed")
    assert await env.dm.expire_old() == 1
    assert env.db.get_draft(old.id).status == "cancelled" and env.db.get_draft(new.id).status == "failed"


async def test_refresh_keyboards_updates_waiting_cards(env):
    calls = []

    async def edit_markup(chat_id, message_id, reply_markup, **kw):
        calls.append((message_id, [[b.callback_data for b in r] for r in reply_markup.inline_keyboard]))
        return True
    env.bot.edit_message_reply_markup = edit_markup
    d = pending(env)
    env.db.update_draft(d.id, status="failed")
    assert await env.dm.refresh_keyboards() == 1
    assert calls == [(d.owner_msg_id, [[f"d:edit:{d.id}"], [f"d:regen:{d.id}", f"d:skip:{d.id}"]])]


async def test_sent_note_shows_the_text(env):
    env.db.update_contact(CID, last_incoming_ts=time.time())
    d = pending(env)
    await env.dm._cb_edit(d)
    await env.dm.on_owner_edit(owner_msg("Привет! Как сам?"))
    assert env.bot.sent[-1]["text"] == "✅ Sent to Anna: Привет! Как сам?"


# ---- digest ✅ Read ---------------------------------------------------------------------------
def _read_cq(e, msg_id, user=OWNER):
    calls = SimpleNamespace(answers=[], unmarked=[])

    async def answer(text=None, **kw):
        calls.answers.append(text)

    async def edit_reply_markup(reply_markup=None):
        calls.unmarked.append(msg_id)

    msg = SimpleNamespace(message_id=msg_id, edit_reply_markup=edit_reply_markup)
    cq = SimpleNamespace(from_user=SimpleNamespace(id=user), message=msg, bot=None, data=DIGEST_CB, answer=answer)
    return cq, calls


def _has_read_button(sent):
    m = sent.get("reply_markup")
    return m is not None and m.inline_keyboard[0][0].callback_data == DIGEST_CB


async def test_daily_digest_read_button_deletes_all_parts(env):
    await send_digest(env.app, env.bot, "📋 Digest\n" + "x" * 3000 + "\n\n" + "y" * 3000)
    parts = env.bot.sent[-2:]
    assert not _has_read_button(parts[0]) and _has_read_button(parts[1])
    ids = [p["message_id"] for p in parts]
    cq, calls = _read_cq(env, ids[-1])
    await on_digest_read(env.app, cq)
    assert env.bot.deleted == ids and calls.answers == [""]
    assert env.db.kv_get(f"digest:read:{ids[-1]}") is None


async def test_next_daily_digest_forgets_previous(env):
    await send_digest(env.app, env.bot, "📋 Digest one")
    first = env.bot.sent[-1]["message_id"]
    await send_digest(env.app, env.bot, "📋 Digest two")
    second = env.bot.sent[-1]["message_id"]
    assert env.db.kv_get(f"digest:read:{first}") is None
    assert env.db.kv_get(f"digest:read:{second}") == str(second)
    assert first in cleanup_rows(env)                       # the old one is still deleted on the next tick


async def test_digest_read_refuses_stranger_and_keeps_too_old(env):
    await send_digest(env.app, env.bot, "📋 Digest")
    mid = env.bot.sent[-1]["message_id"]
    cq, calls = _read_cq(env, mid, user=2000)
    await on_digest_read(env.app, cq)
    assert env.bot.deleted == [] and calls.answers == ["Not allowed"]
    env.bot.undeletable.add(mid)                            # older than 48 h
    cq, calls = _read_cq(env, mid)
    await on_digest_read(env.app, cq)
    assert env.bot.deleted == [] and calls.unmarked == [mid] and calls.answers == ["Too old to delete"]
