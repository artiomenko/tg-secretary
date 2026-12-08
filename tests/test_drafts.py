import asyncio
import time
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from aiogram.exceptions import TelegramForbiddenError
from aiogram.methods import SendMessage
from aiogram.types import Chat, Message, User

from secretary.app_context import AppContext
from secretary.bot_app import handle_business_message
from secretary.common.config import Config, Paths
from secretary.common.journal import Journal
from secretary.drafts import DraftManager, build_drafts_router
from secretary.history import HistoryStore
from secretary.index_md import IndexWriter
from secretary.ingest import Ingestor
from secretary.store import BotDB

OWNER = 1000
CID = 42


# ---- fakes ----------------------------------------------------------------------------
class FakeBot:
    def __init__(self):
        self.sent: list[dict] = []
        self.edits: list[dict] = []
        self.fail_business = None          # exception raised for business sends
        self.reads: list[dict] = []
        self.fail_read = None              # exception raised by read_business_message
        self._mid = 500

    async def read_business_message(self, **kw):
        if self.fail_read:
            raise self.fail_read
        self.reads.append(kw)
        return True

    async def send_message(self, chat_id, text, **kw):
        if kw.get("business_connection_id") and self.fail_business:
            raise self.fail_business
        self._mid += 1
        self.sent.append({"chat_id": chat_id, "text": text, "message_id": self._mid, **kw})
        if kw.get("business_connection_id"):
            # like Telegram: a business message in the contact's chat, from the business account
            return Message(message_id=self._mid, date=datetime.now(timezone.utc),
                           chat=Chat(id=chat_id, type="private"),
                           from_user=User(id=OWNER, is_bot=False, first_name="Me"),
                           sender_business_bot=User(id=777, is_bot=True, first_name="secbot"),
                           business_connection_id=kw["business_connection_id"], text=text)
        return SimpleNamespace(message_id=self._mid, chat=SimpleNamespace(id=chat_id))

    async def edit_message_text(self, chat_id, message_id, text, **kw):
        self.edits.append({"chat_id": chat_id, "message_id": message_id, "text": text, **kw})
        return True

    async def edit_message_reply_markup(self, chat_id, message_id, **kw):
        self.edits.append({"chat_id": chat_id, "message_id": message_id, "markup_only": True, **kw})
        return True

    def to_owner(self):
        return [s for s in self.sent if s["chat_id"] == OWNER]

    def to_contact(self):
        return [s for s in self.sent if s.get("business_connection_id")]


class FakeLLM:
    def __init__(self, replies=None):
        self.replies = list(replies or ["Sure, Friday works."])
        self.calls = 0
        self.error: Exception | None = None
        self.kw = []
        self.delay = 0.0

    async def chat(self, messages, **kw):
        self.calls += 1
        self.kw.append(kw)
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.error:
            raise self.error
        return self.replies[min(self.calls, len(self.replies)) - 1]


class FakePacker:
    def __init__(self):
        self.calls = []

    def build_reply(self, contact_id, contact_name, *, instruction=None):
        self.calls.append((contact_id, contact_name, instruction))
        return SimpleNamespace(messages=[{"role": "user", "content": "hi"}], tokens=1, debug={})


class FakeCQ:
    def __init__(self, data, uid=OWNER):
        self.data = data
        self.from_user = SimpleNamespace(id=uid)
        self.answers = []

    async def answer(self, text=None, **kw):
        self.answers.append(text)


@pytest.fixture
def env(tmp_path):
    paths = Paths(tmp_path / "data")
    paths.ensure()
    cfg = Config(paths=paths)
    cfg.telegram.owner_id = OWNER
    cfg.bot.default_mode = "draft"
    cfg.bot.debounce_seconds = 0.01
    db = BotDB(paths.bot_db)
    journal = Journal(paths.journal)
    history = HistoryStore(paths)
    index = IndexWriter(db, paths, history, lambda: journal.last_seq, interval=30)
    ing = Ingestor(cfg, db, journal, history, index)
    app = AppContext(cfg=cfg, db=db, journal=journal, history=history, index=index, ingestor=ing,
                     fts=None, packer=FakePacker(), llm=FakeLLM())
    bot = FakeBot()
    app.drafts = DraftManager(app, bot)
    yield SimpleNamespace(app=app, bot=bot, dm=app.drafts, db=db)
    db.close()


_mid = [0]


def bmsg(text="hi", *, owner=False, echo=False, date=None):
    _mid[0] += 1
    chat = Chat(id=CID, type="private", first_name="Anna", last_name="Petrova", username="anna_p")
    uid = OWNER if owner else CID
    kw = {}
    if echo:
        kw["sender_business_bot"] = User(id=777, is_bot=True, first_name="secbot")
    return Message(message_id=_mid[0], date=date or datetime.now(timezone.utc), chat=chat,
                   from_user=User(id=uid, is_bot=False, first_name="x"), business_connection_id="c1",
                   text=text, **kw)


async def incoming(e, text="hi", **kw):
    await handle_business_message(e.app, bmsg(text, **kw))


async def until(cond, timeout=2.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("condition not reached")


async def settle(e):
    await until(lambda: not e.dm._tasks and all(d.status != "generating" for d in e.db.open_drafts()))


def owner_reply(reply_to_id, text):
    chat = Chat(id=OWNER, type="private", first_name="Me")
    me = User(id=OWNER, is_bot=False, first_name="Me")
    prev = Message(message_id=reply_to_id, date=datetime.now(timezone.utc), chat=chat,
                   from_user=User(id=777, is_bot=True, first_name="bot"), text="prompt")
    return Message(message_id=9000 + reply_to_id, date=datetime.now(timezone.utc), chat=chat, from_user=me,
                   text=text, reply_to_message=prev)


async def make_pending(e, text="Can we move the call to Friday?"):
    await incoming(e, text)
    await settle(e)
    [d] = e.db.open_drafts(CID)
    assert d.status == "pending"
    return d


# ---- tests ------------------------------------------------------------------------------
async def test_debounce_merges_burst_into_one_draft(env):
    e = env
    e.app.cfg.bot.debounce_seconds = 0.05
    for t in ("one", "two", "three"):
        await incoming(e, t)
    await settle(e)
    assert e.app.llm.calls == 1
    rows = e.db.conn.execute("SELECT * FROM drafts").fetchall()
    assert len(rows) == 1 and rows[0]["status"] == "pending"
    assert e.app.packer.calls == [(CID, "Anna Petrova", None)]


async def test_draft_mode_posts_owner_dm_with_buttons(env):
    e = env
    d = await make_pending(e, "Can we move the call to Friday?")
    [dm] = e.bot.to_owner()
    assert dm["text"] == "✉️ Anna Petrova: Can we move the call to Friday?\n\nSure, Friday works."
    kb = dm["reply_markup"].inline_keyboard
    assert [[b.callback_data for b in row] for row in kb] == [
        [f"d:send:{d.id}", f"d:edit:{d.id}"], [f"d:regen:{d.id}", f"d:skip:{d.id}"]]
    assert "parse_mode" not in dm
    assert d.owner_msg_id == dm["message_id"] and d.text == "Sure, Friday works."
    assert e.bot.to_contact() == []


async def test_header_truncated(env):
    e = env
    await make_pending(e, "x" * 1000)
    head = e.bot.to_owner()[0]["text"].split("\n\n")[0]
    assert len(head) <= len("✉️ Anna Petrova: ") + 300


async def test_auto_mode_sends_to_contact(env):
    e = env
    await incoming(e, "hello")
    e.dm._tasks[CID].cancel()
    e.db.update_contact(CID, mode="auto")
    await incoming(e, "are you there?")
    await settle(e)
    [sent] = e.bot.to_contact()
    assert sent["chat_id"] == CID and sent["business_connection_id"] == "c1"
    assert sent["text"] == "Sure, Friday works."
    rows = e.db.conn.execute("SELECT status FROM drafts").fetchall()
    assert [r["status"] for r in rows] == ["sent"]
    [note] = e.bot.to_owner()
    assert note["text"].startswith("🤖 auto-replied to Anna Petrova:")


@pytest.mark.parametrize("how", ["ignore", "paused"])
async def test_ignore_and_paused_do_nothing(env, how):
    e = env
    await incoming(e, "first")
    e.dm._tasks[CID].cancel()
    e.dm._tasks.clear()
    if how == "ignore":
        e.db.update_contact(CID, mode="ignore")
    else:
        e.db.paused = True
    await incoming(e, "second")
    await asyncio.sleep(0.05)
    assert e.dm._tasks == {}
    assert e.app.llm.calls == 0 and e.bot.sent == []
    assert e.db.conn.execute("SELECT COUNT(*) n FROM drafts").fetchone()["n"] == 0


async def test_send_callback(env):
    e = env
    d = await make_pending(e)
    cq = FakeCQ(f"d:send:{d.id}")
    await e.dm.on_callback(cq)
    assert cq.answers == ["Sent"]
    [sent] = e.bot.to_contact()
    assert sent["business_connection_id"] == "c1" and sent["chat_id"] == CID and sent["text"] == d.text
    assert e.db.get_draft(d.id).status == "sent"
    assert e.bot.edits[-1]["message_id"] == d.owner_msg_id and "✅ sent" in e.bot.edits[-1]["text"]
    assert e.bot.edits[-1]["reply_markup"] is None
    # second tap does nothing
    cq2 = FakeCQ(f"d:send:{d.id}")
    await e.dm.on_callback(cq2)
    assert len(e.bot.to_contact()) == 1 and cq2.answers == ["Already sent"]


async def test_skip_callback(env):
    e = env
    d = await make_pending(e)
    cq = FakeCQ(f"d:skip:{d.id}")
    await e.dm.on_callback(cq)
    assert cq.answers == ["Skipped"]
    assert e.db.get_draft(d.id).status == "skipped"
    assert "⏭ skipped" in e.bot.edits[-1]["text"]
    assert e.bot.to_contact() == []


async def test_send_marks_chat_read(env):
    e = env
    d = await make_pending(e)
    await e.dm.on_callback(FakeCQ(f"d:send:{d.id}"))
    assert e.bot.reads == [{"business_connection_id": "c1", "chat_id": CID, "message_id": d.source_msg_id}]


async def test_skip_marks_read_up_to_newest_incoming(env):
    e = env
    e.app.cfg.bot.debounce_seconds = 0.05
    await incoming(e, "one")
    await incoming(e, "two")
    newest = _mid[0]
    await settle(e)
    [d] = e.db.open_drafts(CID)
    await e.dm.on_callback(FakeCQ(f"d:skip:{d.id}"))
    assert [r["message_id"] for r in e.bot.reads] == [newest]


async def test_copy_only_done_and_auto_send_do_not_mark_read(env):
    e = env
    d = await make_pending(e)
    e.db.conn.execute("UPDATE drafts SET copy_only=1 WHERE id=?", (d.id,))
    await e.dm.on_callback(FakeCQ(f"d:skip:{d.id}"))
    assert e.db.get_draft(d.id).status == "skipped"
    e.db.update_contact(CID, mode="auto")
    await incoming(e, "are you there?")
    await settle(e)
    assert len(e.bot.to_contact()) == 1
    assert e.bot.reads == []


async def test_mark_read_failure_never_blocks_and_warns_once(env):
    e = env
    e.bot.fail_read = RuntimeError("Bad Request: BOT_ACCESS_FORBIDDEN, not enough rights")
    for _ in range(2):
        d = await make_pending(e)
        cq = FakeCQ(f"d:send:{d.id}")
        await e.dm.on_callback(cq)
        assert cq.answers == ["Sent"] and e.db.get_draft(d.id).status == "sent"
    warns = [s for s in e.bot.to_owner() if "Read messages" in s["text"]]
    assert len(warns) == 1
    e.bot.fail_read = None
    d = await make_pending(e)
    await e.dm.on_callback(FakeCQ(f"d:skip:{d.id}"))
    assert e.db.kv_get("noreadrights") is None


async def test_regen_callback_edits_same_dm(env):
    e = env
    e.app.llm.replies = ["first draft", "second draft"]
    d = await make_pending(e)
    cq = FakeCQ(f"d:regen:{d.id}")
    await e.dm.on_callback(cq)
    assert cq.answers == ["Regenerating…"]
    d2 = e.db.get_draft(d.id)
    assert d2.status == "pending" and d2.text == "second draft" and d2.owner_msg_id == d.owner_msg_id
    last = e.bot.edits[-1]
    assert last["message_id"] == d.owner_msg_id and last["text"].endswith("\n\nsecond draft")
    assert last["reply_markup"].inline_keyboard[0][0].callback_data == f"d:send:{d.id}"
    assert len(e.bot.to_owner()) == 1


async def test_non_owner_callback_rejected(env):
    e = env
    d = await make_pending(e)
    cq = FakeCQ(f"d:send:{d.id}", uid=12345)
    await e.dm.on_callback(cq)
    assert cq.answers == ["Not allowed"]
    assert e.bot.to_contact() == [] and e.db.get_draft(d.id).status == "pending"


async def test_bad_callback_data_answered(env):
    cq = FakeCQ("d:nope:x")
    await env.dm.on_callback(cq)
    assert cq.answers == ["Unknown action"]


async def test_edit_via_prompt_reply(env):
    e = env
    d = await make_pending(e)
    cq = FakeCQ(f"d:edit:{d.id}")
    await e.dm.on_callback(cq)
    prompt = e.bot.to_owner()[-1]
    assert prompt["reply_markup"].force_reply is True
    assert e.db.kv_get(f"editprompt:{prompt['message_id']}") == str(d.id)
    reply = owner_reply(prompt["message_id"], "Friday 11:30 is fine!")
    assert e.dm.draft_for_reply(reply) == d.id
    assert await e.dm.on_owner_edit(reply) is True
    [sent] = e.bot.to_contact()
    assert sent["text"] == "Friday 11:30 is fine!" and sent["business_connection_id"] == "c1"
    d2 = e.db.get_draft(d.id)
    assert d2.status == "sent" and d2.text == "Friday 11:30 is fine!"
    assert e.db.kv_get(f"editprompt:{prompt['message_id']}") is None


async def test_style_learning_edit_send_and_manual(env, tmp_path):
    from secretary.feedback import FeedbackLog
    e = env
    e.app.feedback = fb = FeedbackLog(tmp_path / "feedback.jsonl")
    # plain Send: bot wording -> flagged by_bot, no correction
    d = await make_pending(e)
    await e.dm.on_callback(FakeCQ(f"d:send:{d.id}"))
    assert e.db.bot_msg_ids(CID) == {e.bot.to_contact()[-1]["message_id"]} and fb.all() == []
    # Edit: the owner's own words -> not by_bot, correction keeps the original suggestion
    e.app.llm.replies = ["Sure, Friday works great for me!"]
    e.app.llm.calls = 0
    d = await make_pending(e, "and Monday?")
    pid = await edit_prompt(e, d)
    assert await e.dm.on_owner_edit(owner_reply(pid, "пн норм")) is True
    assert len(e.db.bot_msg_ids(CID)) == 1
    [c] = fb.all()
    assert (c.kind, c.suggested, c.actual, c.draft_id) == ("edited", "Sure, Friday works great for me!", "пн норм", d.id)
    # answered manually while a draft was pending
    d = await make_pending(e, "and Tuesday?")
    await incoming(e, "вт тоже ок", owner=True)
    assert e.db.get_draft(d.id).status == "cancelled"
    assert [(x.kind, x.actual) for x in fb.recent(CID)][0] == ("manual", "вт тоже ок")
    # a manual answer that matches the draft is not a correction
    d = await make_pending(e, "and Wed?")
    await incoming(e, d.text, owner=True)
    assert len(fb.all()) == 2


async def edit_prompt(e, d):
    await e.dm.on_callback(FakeCQ(f"d:edit:{d.id}"))
    return e.bot.to_owner()[-1]["message_id"]


async def test_quote_reply_to_draft_dm_regenerates_with_instruction(env):
    e = env
    e.app.llm.replies = ["first draft", "shorter draft"]
    d = await make_pending(e)
    assert await e.dm.on_owner_edit(owner_reply(d.owner_msg_id, "shorter, propose Friday")) is True
    assert e.bot.to_contact() == []
    assert e.app.packer.calls[-1] == (CID, "Anna Petrova", "shorter, propose Friday")
    d2 = e.db.get_draft(d.id)
    assert d2.status == "pending" and d2.text == "shorter draft" and d2.owner_msg_id == d.owner_msg_id
    assert e.bot.edits[-1]["message_id"] == d.owner_msg_id and e.bot.edits[-1]["text"].endswith("shorter draft")


async def test_commands_never_treated_as_edit_or_instruction(env):
    e = env
    d = await make_pending(e)
    pid = await edit_prompt(e, d)
    for target in (d.owner_msg_id, pid):
        r = owner_reply(target, "/who anna")
        assert e.dm.classify_reply(r) is None
        assert await e.dm.on_owner_edit(r) is False
    assert e.bot.to_contact() == [] and e.app.llm.calls == 1


async def test_reply_to_unrelated_message_not_handled(env):
    e = env
    await make_pending(e)
    assert await e.dm.on_owner_edit(owner_reply(4, "question?")) is False
    assert e.bot.to_contact() == []


async def test_expired_draft_refused(env):
    e = env
    d = await make_pending(e)
    e.db.update_contact(CID, last_incoming_ts=time.time() - 25 * 3600)
    cq = FakeCQ(f"d:send:{d.id}")
    await e.dm.on_callback(cq)
    assert cq.answers[0].startswith("Expired")
    assert e.bot.to_contact() == [] and e.db.get_draft(d.id).status == "expired"
    # edit route also refuses
    d2 = await make_pending(e)
    pid = await edit_prompt(e, d2)
    e.db.update_contact(CID, last_incoming_ts=time.time() - 25 * 3600)
    await e.dm.on_owner_edit(owner_reply(pid, "late"))
    assert e.bot.to_contact() == [] and e.db.get_draft(d2.id).status == "expired"


async def test_expire_old(env):
    e = env
    d = await make_pending(e)
    assert await e.dm.expire_old() == 0
    e.db.update_contact(CID, last_incoming_ts=time.time() - 25 * 3600)
    assert await e.dm.expire_old() == 1
    assert e.db.get_draft(d.id).status == "expired"
    assert "expired" in e.bot.edits[-1]["text"]


async def test_owner_typing_cancels_open_drafts_and_debounce(env):
    e = env
    logged: list[str] = []

    async def record(line):
        logged.append(line)
    e.dm.chat.history = record
    d = await make_pending(e)
    await incoming(e, "another one")               # debounce running
    assert CID in e.dm._tasks
    await incoming(e, "Answered myself", owner=True)
    assert e.dm._tasks == {}
    assert e.db.get_draft(d.id).status == "cancelled"
    assert "✋ answered manually" in e.bot.edits[-1]["text"]
    # the History line quotes what the owner wrote, not the unsent suggestion
    assert logged and logged[-1].endswith("✋ answered manually · «Answered myself»")
    await asyncio.sleep(0.05)
    assert e.app.llm.calls == 1


async def test_bot_echo_does_not_cancel(env):
    e = env
    d = await make_pending(e)
    await incoming(e, "Sure, Friday works.", owner=True, echo=True)
    assert e.db.get_draft(d.id).status == "pending"
    assert e.bot.edits == []


async def test_new_burst_supersedes_old_draft(env):
    e = env
    d = await make_pending(e)
    await incoming(e, "and also…")
    await settle(e)
    assert e.db.get_draft(d.id).status == "cancelled"
    assert "superseded" in e.bot.edits[-1]["text"]
    assert len(e.db.open_drafts(CID)) == 1


async def test_llm_failure_marks_failed_with_regen(env):
    e = env
    e.app.llm.error = RuntimeError("boom")
    await incoming(e, "hello?")
    await settle(e)
    [row] = e.db.conn.execute("SELECT * FROM drafts").fetchall()
    assert row["status"] == "failed"
    [dm] = e.bot.to_owner()
    assert "boom" in dm["text"]
    assert [[b.callback_data for b in r] for r in dm["reply_markup"].inline_keyboard] == [[f"d:edit:{row['id']}"], [f"d:regen:{row['id']}", f"d:skip:{row['id']}"]]
    # regen after recovery -> pending in the same DM
    e.app.llm.error = None
    await e.dm.on_callback(FakeCQ(f"d:regen:{row['id']}"))
    d = e.db.get_draft(row["id"])
    assert d.status == "pending" and d.owner_msg_id == dm["message_id"]


async def test_telegram_error_on_send_marks_failed(env):
    e = env
    d = await make_pending(e)
    e.bot.fail_business = TelegramForbiddenError(SendMessage(chat_id=CID, text="x"), "bot was blocked")
    cq = FakeCQ(f"d:send:{d.id}")
    await e.dm.on_callback(cq)
    assert cq.answers == ["Sending failed"]
    assert e.db.get_draft(d.id).status == "failed"
    assert "blocked" in e.bot.to_owner()[-1]["text"]


async def test_auto_mode_send_error_marks_failed(env):
    e = env
    e.bot.fail_business = TelegramForbiddenError(SendMessage(chat_id=CID, text="x"), "no rights")
    await incoming(e, "x")
    e.db.update_contact(CID, mode="auto")
    await settle(e)
    [row] = e.db.conn.execute("SELECT status FROM drafts").fetchall()
    assert row["status"] == "failed"
    assert "failed" in e.bot.to_owner()[-1]["text"]


async def test_shutdown_cancels_debounce(env):
    e = env
    e.app.cfg.bot.debounce_seconds = 5
    await incoming(e, "x")
    await e.dm.shutdown()
    assert e.dm._tasks == {} and e.app.llm.calls == 0


def test_router_builds(env):
    r = build_drafts_router(env.app)
    assert r.name == "drafts"


def history_lines(e):
    return [ln for p in sorted((e.app.cfg.paths.history_dir / str(CID)).glob("*.md"))
            for ln in p.read_text(encoding="utf-8").splitlines() if ln.startswith("- ")]


async def test_sent_reply_recorded_once_even_with_echo(env):
    e = env
    d = await make_pending(e)
    await e.dm.on_callback(FakeCQ(f"d:send:{d.id}"))
    [sent] = e.bot.to_contact()
    me = [ln for ln in history_lines(e) if "**Me:**" in ln]
    assert len(me) == 1 and f"#m{sent['message_id']} **Me:** Sure, Friday works." in me[0]
    # Telegram's echo of the same message arrives later: deduped, no side effects
    echo = Message(message_id=sent["message_id"], date=datetime.now(timezone.utc),
                   chat=Chat(id=CID, type="private", first_name="Anna", last_name="Petrova", username="anna_p"),
                   from_user=User(id=OWNER, is_bot=False, first_name="x"), business_connection_id="c1",
                   text="Sure, Friday works.", sender_business_bot=User(id=777, is_bot=True, first_name="b"))
    await handle_business_message(e.app, echo)
    assert len([ln for ln in history_lines(e) if "**Me:**" in ln]) == 1
    c = e.db.get_contact(CID)
    assert c.name == "Anna Petrova" and c.last_msg_id == sent["message_id"]


async def test_llm_called_with_max_tokens(env):
    await make_pending(env)
    assert env.app.llm.kw[-1].get("max_tokens") == 800


def test_split_message_utf16():
    from secretary.drafts import split_message, tg_len
    para = ("Привет! " * 300).strip()                    # 2399 units
    text = para + "\n\n" + para
    assert split_message(text, 4096) == [para, para]
    emoji = "😀" * 3000                                     # 6000 units, no boundaries
    parts = split_message(emoji, 4096)
    assert all(tg_len(p) <= 4096 for p in parts) and "".join(parts) == emoji
    sent = ("Sentence number one. " * 400).strip()
    parts = split_message(sent, 4096)
    assert len(parts) == 3 and all(tg_len(p) <= 4096 for p in parts) and all(p.endswith(".") for p in parts)


async def test_long_auto_reply_split(env):
    e = env
    e.app.llm.replies = [("Абзац. " * 400).strip() + "\n\n" + ("Ещё. " * 600).strip()]
    await incoming(e, "hello")
    e.db.update_contact(CID, mode="auto")
    await settle(e)
    parts = e.bot.to_contact()
    assert len(parts) >= 2 and all(len(p["text"].encode("utf-16-le")) // 2 <= 4096 for p in parts)
    me = [ln for ln in history_lines(e) if "**Me:**" in ln]
    assert len(me) == len(parts)


async def test_owner_dm_capped_in_utf16_units(env):
    e = env
    e.app.llm.replies = ["😀" * 3000]
    await make_pending(e)
    t = e.bot.to_owner()[0]["text"]
    assert len(t.encode("utf-16-le")) // 2 <= 4096


async def test_new_message_cancels_inflight_generation(env):
    """Auto mode: exactly one reply is sent, generated for the newest message."""
    e = env
    e.app.llm.delay = 0.2
    e.app.llm.replies = ["old reply", "new reply"]
    await incoming(e, "first")
    e.db.update_contact(CID, mode="auto")
    await until(lambda: e.app.llm.calls == 1)           # LLM call in flight
    await incoming(e, "second")
    await settle(e)
    assert e.app.llm.calls == 2
    assert [s["text"] for s in e.bot.to_contact()] == ["new reply"]
    rows = [r["status"] for r in e.db.conn.execute("SELECT status FROM drafts ORDER BY id")]
    assert rows == ["cancelled", "sent"]


async def test_owner_message_cancels_inflight_generation(env):
    e = env
    e.app.llm.delay = 0.2
    await incoming(e, "first")
    await until(lambda: e.app.llm.calls == 1)
    await incoming(e, "I will answer myself", owner=True)
    assert e.dm._tasks == {}
    await asyncio.sleep(0.3)
    assert e.bot.sent == []
    [row] = e.db.conn.execute("SELECT status FROM drafts").fetchall()
    assert row["status"] == "cancelled"


async def test_auto_dropped_if_chat_moved_on(env):
    e = env
    e.app.llm.delay = 0.1
    await incoming(e, "first")
    e.db.update_contact(CID, mode="auto")
    await until(lambda: e.app.llm.calls == 1)
    # a message the drafting task was not told about
    e.db.update_contact(CID, last_msg_id=10**6)
    await settle(e)
    assert e.bot.to_contact() == []
    [row] = e.db.conn.execute("SELECT status FROM drafts").fetchall()
    assert row["status"] == "cancelled"


async def test_recover_fails_stuck_and_requeues_unanswered(env):
    e = env
    e.app.cfg.bot.debounce_seconds = 5
    await incoming(e, "unanswered")                     # recorded; debounce never fires
    await e.dm.shutdown()                               # "crash"
    # second contact with a draft stuck in generating
    chat = Chat(id=43, type="private", first_name="Bob")
    m = Message(message_id=9999, date=datetime.now(timezone.utc), chat=chat,
                from_user=User(id=43, is_bot=False, first_name="Bob"), business_connection_id="c1", text="yo")
    res = e.app.ingestor.on_message(m)
    stuck = e.db.create_draft(res.contact_id, 43, "c1", 9999)
    e.app.cfg.bot.debounce_seconds = 0.01
    dm2 = DraftManager(e.app, e.bot)
    assert await dm2.recover() == 1 and set(dm2._tasks) == {CID}
    assert e.db.get_draft(stuck.id).status == "failed"
    note = e.bot.to_owner()[-1]
    assert "restart" in note["text"]
    assert note["reply_markup"].inline_keyboard[1][0].callback_data == f"d:regen:{stuck.id}"
    await until(lambda: not dm2._tasks)
    [d] = e.db.open_drafts(CID)
    assert d.status == "pending"
    # the draft now covers the newest message -> nothing re-queued
    assert await DraftManager(e.app, e.bot).recover() == 0


async def test_recover_skips_answered_ignored_expired(env):
    e = env
    e.app.cfg.bot.debounce_seconds = 5
    await incoming(e, "hi")
    await e.dm.shutdown()
    await incoming(e, "answered", owner=True)
    assert await DraftManager(e.app, e.bot).recover() == 0
    await incoming(e, "again")
    await e.dm.shutdown()
    e.db.update_contact(CID, mode="ignore")
    assert await DraftManager(e.app, e.bot).recover() == 0
    e.db.update_contact(CID, mode="draft", last_incoming_ts=time.time() - 25 * 3600)
    assert await DraftManager(e.app, e.bot).recover() == 0
    e.db.update_contact(CID, last_incoming_ts=time.time())
    dm = DraftManager(e.app, e.bot)
    assert await dm.recover() == 1
    await dm.shutdown()


async def test_copied_timestamp_is_stripped_from_draft(env):
    e = env
    e.app.llm.replies = ["[00:47] Sure, Friday works."]
    d = await make_pending(e)
    assert d.text == "Sure, Friday works."
    assert "[00:47]" not in e.bot.to_owner()[0]["text"]
