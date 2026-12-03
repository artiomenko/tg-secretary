import json
import shutil
import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from aiogram import Bot, Dispatcher
from aiogram.client.session.base import BaseSession
from aiogram.methods import DeleteMessages, SendChatAction, SendMessage
from aiogram.types import CallbackQuery, Chat, Message, Update, User

from secretary import owner as owner_mod
from secretary.app_context import AppContext
from secretary.common import mdfile
from secretary.common.config import Config, LLMCfg, Paths, TelegramCfg
from secretary.common.journal import Journal
from secretary.common.llm import LLM
from secretary.fts import Hit
from secretary.history import HistoryStore
from secretary.index_md import IndexWriter
from secretary.ingest import Ingestor
from secretary.store import BotDB

OWNER = 1000
STRANGER = 2000
EXAMPLE = Path(__file__).resolve().parents[1] / "agent" / "examples" / "after"
JAMES, MARINA = 482910377, 731004582


# ---- fakes ------------------------------------------------------------------------------------

class FakeSession(BaseSession):
    def __init__(self):
        super().__init__()
        self.calls: list = []
        self._next_id = 100

    async def make_request(self, bot, method, timeout=None):
        self.calls.append(method)
        if isinstance(method, SendMessage):
            self._next_id += 1
            return Message(message_id=self._next_id, date=datetime.now(),
                           chat=Chat(id=method.chat_id, type="private"), text=method.text)
        return True

    async def stream_content(self, url, headers=None, timeout=30, chunk_size=65536, raise_for_status=True):
        if False:  # pragma: no cover
            yield b""

    async def close(self):
        pass

    def sent(self) -> list[str]:
        return [m.text for m in self.calls if isinstance(m, SendMessage)]


class FakeFts:
    def __init__(self):
        self.queries: list = []
        self.refreshed = 0

    def search(self, query, *, keys=None, kinds=None, limit=8, scopes=None):
        self.queries.append((query, keys, limit, scopes))
        if "nothing" in query:
            return []
        return [Hit(path=f"kb/contacts/{JAMES}.md", kind="contact", key=str(JAMES),
                    section="Key facts", snippet="My quoted [rate]: EUR 85/h", text="", score=-1.0)]

    def refresh(self):
        self.refreshed += 1
        return 4

    def rebuild(self):
        self.rebuilt = getattr(self, "rebuilt", 0) + 1
        return 4


class FakePacker:
    def __init__(self):
        self.calls: list = []

    def build_qa(self, question, *, contact_id=None):
        self.calls.append(("qa", question, contact_id))
        return SimpleNamespace(messages=[{"role": "user", "content": "QA:" + question}], tokens=1, debug={})

    def build_brief(self, contact_id, contact_name):
        self.calls.append(("brief", contact_id, contact_name))
        return SimpleNamespace(messages=[{"role": "user", "content": f"BRIEF:{contact_id}"}], tokens=1, debug={})


def _msg(content=None, tool_calls=None):
    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=content, tool_calls=tool_calls))])


def _call(id_, name, args):
    return SimpleNamespace(id=id_, function=SimpleNamespace(name=name, arguments=json.dumps(args, ensure_ascii=False)))


class FakeClient:
    """Scripted OpenAI-like client: pops responses in order, records request kwargs."""

    def __init__(self, responses):
        self.responses = list(responses)
        self.requests: list = []
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    async def _create(self, **kwargs):
        self.requests.append(kwargs)
        r = self.responses.pop(0)
        return r(kwargs) if callable(r) else r


# ---- fixture ----------------------------------------------------------------------------------

def _frontmatter(path: Path) -> dict:
    return mdfile.read(path).meta


@pytest.fixture
def env(tmp_path):
    data = tmp_path / "data"
    shutil.copytree(EXAMPLE, data)
    cfg = Config(telegram=TelegramCfg(token="123:abc", owner_id=OWNER), paths=Paths(data))
    paths = cfg.paths
    paths.ensure()
    db = BotDB(":memory:")
    journal = Journal(paths.journal)
    history = HistoryStore(paths)
    index = IndexWriter(db, paths, history, lambda: journal.last_seq, 30)
    now = time.time()
    for d in sorted(paths.history_dir.iterdir()):
        cid = int(d.name)
        months = history.months(cid)
        meta = _frontmatter(paths.history_file(cid, months[-1]))
        assert int(meta["tg_id"]) == cid
        db.insert_contact(cid, meta["name"], meta.get("username"), "draft", "bc1")
        msgs = history.messages(cid)
        for m in msgs:
            db.record_message(cid, m.msg_id, m.ts.timestamp(), m.from_owner)
        db.update_contact(cid, last_msg_id=msgs[-1].msg_id, last_msg_ts=msgs[-1].ts.timestamp())
    # James: two new unsummarized messages, active now; Marina stays old and fully summarized.
    db.record_message(JAMES, 249, now - 60, False)
    db.record_message(JAMES, 250, now - 30, True)
    db.update_contact(JAMES, last_msg_id=250, last_msg_ts=now - 30)
    db.update_contact(MARINA, last_msg_ts=now - 3 * 86400)
    db.upsert_connection("bc1", OWNER, True, True)
    index._dirty = False

    def make(llm_responses=(), tools=True):
        llm_cfg = LLMCfg(tools=tools)
        client = FakeClient(llm_responses)
        llm = LLM(llm_cfg, client=client)
        cfg.llm = llm_cfg
        app = AppContext(cfg=cfg, db=db, journal=journal, history=history, index=index,
                         ingestor=Ingestor(cfg, db, journal, history, index), fts=FakeFts(),
                         packer=FakePacker(), llm=llm)
        session = FakeSession()
        bot = Bot(token="123:abc", session=session)
        dp = Dispatcher()
        dp.include_router(owner_mod.build_owner_router(app))
        counter = {"n": 0}

        async def send(text, user=OWNER, chat_type="private"):
            counter["n"] += 1
            n = counter["n"]
            upd = Update(update_id=n, message=Message(
                message_id=n, date=datetime.now(),
                chat=Chat(id=user if chat_type == "private" else -5, type=chat_type),
                from_user=User(id=user, is_bot=False, first_name="U"), text=text))
            before = len(session.sent())
            await dp.feed_update(bot, upd)
            return "\n".join(session.sent()[before:])

        return SimpleNamespace(app=app, send=send, session=session, client=client, bot=bot, dp=dp)

    yield make
    db.close()


def _journal_events(app):
    return list(app.journal.read_from(0))


# ---- tests ------------------------------------------------------------------------------------

async def test_non_owner_ignored(env):
    e = env()
    assert await e.send("/status", user=STRANGER) == ""
    assert await e.send("who is james?", user=STRANGER) == ""
    assert await e.send("/status", chat_type="group") == ""
    assert e.session.calls == []
    assert e.client.requests == []


async def test_help(env):
    e = env()
    out = await e.send("/help")
    assert "/who" in out and "/mode" in out


async def test_who_cyrillic_and_alias(env):
    e = env()
    out = await e.send("/who Марина")
    assert out.splitlines()[0] == f"Марина Белова ({MARINA}) · @marina_buh"
    assert "Mode: draft" in out and "Open items:" in out and "Медлайн" in out
    assert "<!--" not in out
    out2 = await e.send("/who marina")
    assert f"Марина Белова ({MARINA})" in out2
    out3 = await e.send("/who James")
    assert f"James Carter ({JAMES})" in out3 and "Unsummarized messages: 2" in out3
    assert "Tags: client, logistics" in out3
    out4 = await e.send("/who @jcarter")
    assert f"({JAMES})" in out4
    out5 = await e.send(f"/who {MARINA}")                          # numeric id works too
    assert f"Марина Белова ({MARINA})" in out5
    assert "No contact matching" in await e.send(f"/who {MARINA + 1}")   # ids never match fuzzily


async def test_who_missing_card_and_unknown(env):
    e = env()
    e.app.db.insert_contact(555, "Olga New", None, "draft", "bc1")
    e.app.db.record_message(555, 1, time.time(), False)
    out = await e.send("/who Olga")
    assert "Olga New (555)" in out and "No card yet — 1 unsummarized" in out
    assert "No contact matching" in await e.send("/who Zzyzx Qwrt")
    assert "Give a contact name" in await e.send("/who")


async def test_ambiguous_name(env):
    e = env()
    e.app.db.insert_contact(556, "James Bond", None, "draft", "bc1")
    out = await e.send("/who James")
    # "James" is an exact alias of James Carter -> unique exact hit wins
    assert f"James Carter ({JAMES})" in out and "Did you mean" not in out
    out = await e.send("/who Jame")
    assert out.startswith("Did you mean:") and f"James Carter ({JAMES})" in out and "James Bond (556)" in out


async def test_mode_writes_db_journal_index(env):
    e = env()
    seq = e.app.journal.last_seq
    out = await e.send("/mode Марина auto")
    assert "draft → auto" in out
    assert e.app.db.get_contact(MARINA).mode == "auto"
    ev = _journal_events(e.app)[-1]
    assert ev.seq == seq + 1 and ev.event == "mode_change" and ev.contact == str(MARINA)
    assert ev.extra["mode"] == "auto"
    assert e.app.index.dirty
    assert "Unknown mode" in await e.send("/mode Марина sometimes")
    assert "Usage" in await e.send("/mode")
    assert e.app.journal.last_seq == seq + 1


async def test_sync_one_and_all(env):
    e = env()
    seq = e.app.journal.last_seq
    out = await e.send("/sync")
    assert "1 contact" in out and f"James Carter ({JAMES})" in out
    evs = _journal_events(e.app)
    assert [(x.event, x.contact) for x in evs if x.seq > seq] == [("sync_request", str(JAMES))]
    out = await e.send("/sync Марина Белова")
    assert f"Марина Белова ({MARINA})" in out
    assert _journal_events(e.app)[-1].contact == str(MARINA)


async def test_open_all_and_one(env):
    e = env()
    out = await e.send("/open")
    assert f"James Carter ({JAMES}):" in out and f"Марина Белова ({MARINA}):" in out and "net 30" in out
    assert "Agree on" not in out and "send my INN" not in out          # done items excluded
    out = await e.send("/open james")
    assert f"Open items — James Carter ({JAMES})" in out and "Медлайн" not in out


async def test_find(env):
    e = env()
    out = await e.send("/find rate")
    assert f"kb/contacts/{JAMES}.md › Key facts" in out and "EUR 85/h" in out
    assert e.app.fts.queries[-1][0] == "rate"
    assert "Nothing found" in await e.send("/find nothing here")
    assert "Usage" in await e.send("/find")


async def test_topic_topics_reindex_pause(env):
    e = env()
    out = await e.send("/topic northwind")
    assert "Northwind fleet dashboard" in out and "Decisions:" in out and "net 30" in out
    assert f"Contacts: James Carter ({JAMES})" in out                 # topic contacts shown by name
    out = await e.send("/topics")
    assert "northwind-dashboard" in out and "tax-return-2025" in out
    assert "4 file" in await e.send("/reindex")
    assert e.app.fts.rebuilt == 1 and e.app.fts.refreshed == 0
    await e.send("/pause")
    assert e.app.db.paused
    assert "Paused: yes" in await e.send("/status")
    await e.send("/resume")
    assert not e.app.db.paused


async def test_status(env):
    e = env()
    e.app.journal.append("sync_request", str(JAMES))      # journal 44 vs agent 43
    paths = e.app.cfg.paths
    st = json.loads(paths.agent_state.read_text(encoding="utf-8"))
    st["updated"] = datetime.now().astimezone().isoformat(timespec="seconds")
    paths.agent_state.write_text(json.dumps(st), encoding="utf-8")
    out = await e.send("/status")
    assert "Paused: no" in out and "bc1" in out and "can reply" in out
    assert "Contacts: 2" in out and "Open drafts: 0" in out
    assert "Journal seq 44 · agent seq 43 (lag 1)" in out
    assert "KB agent last update" in out and "⚠️" not in out      # lagging but recently active
    st["updated"] = datetime.fromtimestamp(time.time() - 2 * 3600).astimezone().isoformat(timespec="seconds")
    paths.agent_state.write_text(json.dumps(st), encoding="utf-8")
    out = await e.send("/status")
    assert "2h" in out and "⚠️ KB agent is behind by 1" in out
    paths.agent_state.unlink()
    assert "KB agent last update: never" in await e.send("/status")


async def test_digest(env):
    e = env()
    e.app.db.create_draft(JAMES, JAMES, "bc1", 249, status="pending")
    out = await e.send("/digest")
    assert f"James Carter ({JAMES}): last" in out and "2 unsummarized" in out
    assert f"• James Carter ({JAMES}): pending" in out
    assert "Марина Белова (731004582): last" not in out                       # no activity in 24h
    assert "Open drafts: 1" in out
    assert "☐ Марина Белова:" in out and "☐ James Carter:" in out
    e.app.db.paused = True
    text = await owner_mod.build_digest(e.app)
    assert "paused" in text


async def test_digest_read_button(env):
    e = env()
    await e.send("/digest")
    reply = [m for m in e.session.calls if isinstance(m, SendMessage)][-1]
    assert reply.reply_markup.inline_keyboard[0][0].callback_data == owner_mod.DIGEST_CB
    cmd_id, reply_id = 1, e.session._next_id
    assert e.app.db.kv_get(f"digest:read:{reply_id}") == f"{cmd_id},{reply_id}"

    def press(user):
        return Update(update_id=99, callback_query=CallbackQuery(
            id="cq", from_user=User(id=user, is_bot=False, first_name="U"), chat_instance="ci",
            data=owner_mod.DIGEST_CB,
            message=Message(message_id=reply_id, date=datetime.now(), chat=Chat(id=OWNER, type="private"),
                            text="📋 Digest")))

    await e.dp.feed_update(e.bot, press(STRANGER))
    assert not any(isinstance(m, DeleteMessages) for m in e.session.calls)
    await e.dp.feed_update(e.bot, press(OWNER))
    (deleted,) = [m for m in e.session.calls if isinstance(m, DeleteMessages)]
    assert deleted.message_ids == [cmd_id, reply_id]                # the answer and the /digest command
    assert e.app.db.kv_get(f"digest:read:{reply_id}") is None


async def test_brief(env):
    e = env([_msg("line1\nline2")])
    out = await e.send("/brief James")
    assert "Brief — James Carter" in out and "line1" in out
    assert e.app.packer.calls == [("brief", JAMES, "James Carter")]
    assert any(isinstance(c, SendChatAction) for c in e.session.calls)


async def test_free_text_tool_calling(env):
    def final(kwargs):
        tool_msgs = [m for m in kwargs["messages"] if m["role"] == "tool"]
        assert "Медлайн" in tool_msgs[0]["content"] and f"kb/contacts/{MARINA}.md" in tool_msgs[0]["content"]
        assert f"id: {MARINA}" in tool_msgs[0]["content"] and "name: Марина Белова" in tool_msgs[0]["content"]
        assert "[2026-11-0" in tool_msgs[1]["content"]
        return _msg(f"Нужна справка из клиники (kb/contacts/{MARINA}.md).")

    e = env([
        _msg(None, [_call("c1", "get_contact", {"name": "Марина", "section": "Open items"}),
                    _call("c2", "recent_messages", {"name": "marina", "n": 3})]),
        final,
    ])
    out = await e.send("Что нужно отправить Марине?")
    assert "справка" in out
    first = e.client.requests[0]
    assert {t["function"]["name"] for t in first["tools"]} == {
        "search_kb", "get_contact", "get_topic", "list_open_items", "recent_messages"}
    assert first["messages"][0]["role"] == "system" and "secretary" in first["messages"][0]["content"]
    assert any(isinstance(c, SendChatAction) for c in e.session.calls)


def test_tool_handlers_direct(env):
    e = env()
    t = owner_mod.QATools(e.app)
    assert "EUR 85/h" in t.search_kb("rate", contact="James")
    assert e.app.fts.queries[-1][3] == [("contact", str(JAMES)), ("history", str(JAMES))]
    assert "No contact matching" in t.search_kb("x", contact="Nobody Atall")
    head = t.get_contact("James").splitlines()[0]
    assert "name: James Carter" in head and f"id: {JAMES}" in head and "mode: draft" in head
    summ = t.get_contact("James", "summary")
    assert f"kb/contacts/{JAMES}.md › Summary" in summ and "Key facts" not in summ
    assert "kb/topics/tax-return-2025.md" in t.get_topic("tax return")
    assert "Decisions" in t.get_topic("northwind", "decisions")
    items = t.list_open_items()
    assert f"kb/contacts/{JAMES}.md: James Carter ({JAMES}):" in items and f"kb/contacts/{MARINA}.md" in items
    assert "Медлайн" not in t.list_open_items("James")
    rm = t.recent_messages("James", 100)
    assert rm.startswith(f"name: James Carter; id: {JAMES}\nhistory/{JAMES}/2026-11.md")
    assert all(len(v(*a)) <= 3000 for v, a in [(t.get_contact, ("James",)), (t.list_open_items, ())])


async def test_tools_unsupported_fallback(env):
    e = env([_msg("fallback answer")], tools=False)
    out = await e.send("when is the call with James?")
    assert out == "fallback answer"
    assert e.app.packer.calls[0][0] == "qa" and e.app.packer.calls[0][2] == JAMES
    assert e.client.requests[0]["messages"] == [{"role": "user", "content": "QA:when is the call with James?"}]
    assert "tools" not in e.client.requests[0]


async def test_long_output_chunked(env):
    e = env([_msg(("word " * 30 + "\n") * 120)])
    await e.send("tell me everything")
    sent = e.session.sent()
    assert len(sent) >= 4 and all(len(s) <= 4000 for s in sent)
    assert all(isinstance(c.parse_mode, type(None)) for c in e.session.calls if isinstance(c, SendMessage))


def test_chunk_text():
    assert owner_mod.chunk_text("") == ["(empty)"]
    parts = owner_mod.chunk_text("x" * 9000)
    assert [len(p) for p in parts] == [4000, 4000, 1000]
    parts = owner_mod.chunk_text("a\n" * 3000)
    assert "".join(p + "\n" for p in parts).count("a") == 3000


async def test_errors_reported(env):
    e = env([])                                                   # LLM client has no responses -> IndexError
    out = await e.send("anything?")
    assert out.startswith("⚠️")
    assert "Unknown command" in await e.send("/nosuch")
