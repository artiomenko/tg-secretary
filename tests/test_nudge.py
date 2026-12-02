"""Unanswered-chat nudges (DraftManager.nudge_unanswered) and copy-only suggestions."""
import sqlite3
import time
from datetime import datetime, timedelta, timezone

from test_drafts import CID, OWNER, FakeCQ, bmsg, env, incoming, make_pending, settle  # noqa: F401

from secretary.drafts import COPY_NOTE, age_text
from secretary.store import BotDB


def ingest(e, text="hi", *, hours_ago=0.0, owner=False):
    """Record a message without triggering live drafting."""
    date = datetime.now(timezone.utc) - timedelta(hours=hours_ago)
    return e.app.ingestor.on_message(bmsg(text, owner=owner, date=date))


def buttons(sent):
    kb = sent.get("reply_markup")
    return [b.callback_data.split(":")[1] for row in kb.inline_keyboard for b in row] if kb else []


def nudge_cfg(e, after=1.0):
    e.app.cfg.bot.nudge_after_hours = after
    e.app.cfg.bot.nudge_lookback_days = 14
    e.app.cfg.bot.nudge_max_per_run = 3


async def test_waiting_chat_gets_one_sendable_suggestion(env):
    e = env
    nudge_cfg(e)
    ingest(e, "Are you coming tonight?", hours_ago=3)
    assert await e.dm.nudge_unanswered() == 1
    [dm] = e.bot.to_owner()
    assert "⏰ Waiting 3 h" in dm["text"] and COPY_NOTE not in dm["text"]
    assert buttons(dm) == ["send", "edit", "regen", "skip"]
    [d] = e.db.open_drafts(CID)
    assert d.status == "pending" and not d.copy_only
    assert "waiting for an answer for 3 h" in e.app.packer.calls[-1][2]
    # second scan: already nudged for this message
    assert await e.dm.nudge_unanswered() == 0
    assert len(e.bot.to_owner()) == 1


async def test_old_chat_gets_copy_only_suggestion(env):
    e = env
    nudge_cfg(e)
    ingest(e, "Did you get the documents?", hours_ago=72)
    assert await e.dm.nudge_unanswered() == 1
    [dm] = e.bot.to_owner()
    assert COPY_NOTE in dm["text"] and "Waiting 3 d" in dm["text"]
    assert buttons(dm) == ["regen", "skip"]
    [d] = e.db.open_drafts(CID)
    assert d.copy_only and d.status == "pending"
    # never expired, never sent
    assert await e.dm.expire_old() == 0
    cq = FakeCQ(f"d:send:{d.id}")
    await e.dm.on_callback(cq)
    assert cq.answers == ["Copy the text instead"] and not e.bot.to_contact()
    # regen keeps the copy-only keyboard and note
    await e.dm.on_callback(FakeCQ(f"d:regen:{d.id}"))
    last = e.bot.edits[-1]
    assert COPY_NOTE in last["text"] and buttons(last) == ["regen", "skip"]
    # Done closes it
    cq = FakeCQ(f"d:skip:{d.id}")
    await e.dm.on_callback(cq)
    assert cq.answers == ["Done"] and e.db.get_draft(d.id).status == "skipped"


async def test_no_nudge_when_answered_ignored_paused_or_out_of_range(env):
    e = env
    nudge_cfg(e)
    ingest(e, "question", hours_ago=5)
    ingest(e, "answer", hours_ago=4, owner=True)
    assert await e.dm.nudge_unanswered() == 0
    ingest(e, "too fresh", hours_ago=0.1)
    assert await e.dm.nudge_unanswered() == 0
    e.db.conn.execute("UPDATE messages SET ts = ts - 30*86400")      # beyond lookback
    assert await e.dm.nudge_unanswered() == 0
    e.db.conn.execute("UPDATE messages SET ts = ts + 30*86400")
    ingest(e, "later", hours_ago=2)
    e.db.paused = True
    assert await e.dm.nudge_unanswered() == 0
    e.db.paused = False
    e.db.update_contact(CID, mode="ignore")
    assert await e.dm.nudge_unanswered() == 0
    e.app.cfg.bot.nudge_after_hours = 0
    e.db.update_contact(CID, mode="draft")
    assert await e.dm.nudge_unanswered() == 0
    assert not e.bot.to_owner()


async def test_pending_draft_gets_reminder_reply(env):
    e = env
    nudge_cfg(e, after=0)
    d = await make_pending(e)
    e.app.cfg.bot.nudge_after_hours = 0.0001
    e.db.conn.execute("UPDATE messages SET ts = ts - 7200")
    before = len(e.bot.to_owner())
    assert await e.dm.nudge_unanswered() == 1
    rem = e.bot.to_owner()[before]
    assert "still waiting" in rem["text"] and rem["reply_to_message_id"] == d.owner_msg_id
    assert e.dm.app.llm.calls == 1                    # no new LLM call
    assert [x.id for x in e.db.open_drafts(CID)] == [d.id]


async def test_cap_and_more_note(env):
    e = env
    nudge_cfg(e)
    e.app.cfg.bot.nudge_max_per_run = 2
    for i, cid in enumerate((CID, 43, 44)):
        e.db.insert_contact(cid, f"C{cid}", None, "draft", "c1")
        e.db.record_message(cid, 100 + i, time.time() - 3 * 3600 - i, False)
    assert await e.dm.nudge_unanswered() == 2
    dms = e.bot.to_owner()
    assert "+1 more chats waiting" in dms[-1]["text"] and "more chats" not in dms[0]["text"]
    assert await e.dm.nudge_unanswered() == 1


async def test_new_message_rearms_and_manual_answer_closes(env):
    e = env
    nudge_cfg(e)
    ingest(e, "first", hours_ago=50)
    assert await e.dm.nudge_unanswered() == 1
    ingest(e, "hello??", hours_ago=2)
    assert await e.dm.nudge_unanswered() == 1        # re-armed by the newer message
    open_ = e.db.open_drafts(CID)
    assert len(open_) == 1
    res = ingest(e, "sorry, here", owner=True)
    await e.dm.on_owner_message(res)
    assert not e.db.open_drafts(CID)
    assert "answered manually" in e.bot.edits[-1]["text"]


def test_old_db_gets_copy_only_column(tmp_path):
    p = tmp_path / "bot.db"
    c = sqlite3.connect(p)
    c.execute("""CREATE TABLE drafts (id INTEGER PRIMARY KEY AUTOINCREMENT, contact_id INTEGER NOT NULL,
                 chat_id INTEGER NOT NULL, connection_id TEXT NOT NULL, source_msg_id INTEGER NOT NULL,
                 text TEXT NOT NULL DEFAULT '', status TEXT NOT NULL, owner_msg_id INTEGER,
                 created REAL NOT NULL, updated REAL NOT NULL)""")
    c.execute("INSERT INTO drafts(contact_id, chat_id, connection_id, source_msg_id, status, created, updated) "
              "VALUES(1,1,'c',5,'pending',0,0)")
    c.commit()
    c.close()
    db = BotDB(p)
    assert db.get_draft(1).copy_only is False
    assert db.create_draft(1, 1, "", 6, copy_only=True).copy_only is True
    db.close()


def test_age_text():
    assert age_text(25 * 60) == "25 min"
    assert age_text(5 * 3600) == "5 h"
    assert age_text(3 * 86400) == "3 d"
