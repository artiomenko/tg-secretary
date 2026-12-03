from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from aiogram import Bot, Router
from aiogram.types import Chat, Message, Update, User

from secretary import bot_app
from secretary.app_context import AppContext
from secretary.common.config import Config, Paths
from secretary.common.journal import Journal
from secretary.drafts import DraftManager
from secretary.history import HistoryStore
from secretary.index_md import IndexWriter
from secretary.ingest import Ingestor
from secretary.store import BotDB

OWNER = 1000
TOKEN = "123456:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi"


def write_cfg(tmp_path, token=TOKEN, owner=OWNER):
    data = (tmp_path / "data").as_posix()
    p = tmp_path / "config.toml"
    p.write_text(f'[telegram]\ntoken = "{token}"\nowner_id = {owner}\n\n[paths]\ndata_dir = "{data}"\n',
                 encoding="utf-8")
    return p


@pytest.fixture(autouse=True)
def _no_env(monkeypatch):
    for k in ("SECRETARY_BOT_TOKEN", "SECRETARY_OWNER_ID", "SECRETARY_LLM_API_KEY", "SECRETARY_DATA_DIR"):
        monkeypatch.delenv(k, raising=False)


def test_main_empty_config_exits_2(tmp_path):
    p = tmp_path / "config.toml"
    p.write_text("", encoding="utf-8")
    assert bot_app.main(p) == 2


def test_main_broken_toml_exits_2(tmp_path):
    p = tmp_path / "config.toml"
    p.write_text("[telegram\n", encoding="utf-8")
    assert bot_app.main(p) == 2


def test_main_lock_held_exits_3(tmp_path):
    p = write_cfg(tmp_path)
    lock = bot_app.acquire_lock(tmp_path / "data" / "state" / "bot.lock")
    assert lock is not None
    try:
        assert bot_app.main(p) == 3
    finally:
        bot_app.release_lock(lock)
    again = bot_app.acquire_lock(tmp_path / "data" / "state" / "bot.lock")
    assert again is not None
    bot_app.release_lock(again)


def test_main_no_fts5_exits_4(tmp_path, monkeypatch):
    import logging
    p = write_cfg(tmp_path)
    monkeypatch.setattr(bot_app, "has_fts5", lambda: False)
    root = logging.getLogger()
    before = list(root.handlers)
    try:
        assert bot_app.main(p) == 4
    finally:
        for h in list(root.handlers):
            if h not in before:
                root.removeHandler(h)
                h.close()
    log = (tmp_path / "data" / "logs" / "secretary.log").read_text(encoding="utf-8")
    assert "FTS5" in log
    # lock released after exit
    lk = bot_app.acquire_lock(tmp_path / "data" / "state" / "bot.lock")
    assert lk is not None
    bot_app.release_lock(lk)


def test_has_fts5():
    assert bot_app.has_fts5() is True


def test_next_digest_at():
    now = datetime(2026, 11, 5, 8, 30)
    assert bot_app.next_digest_at(now, "09:00") == datetime(2026, 11, 5, 9, 0)
    assert bot_app.next_digest_at(now, "08:30") == datetime(2026, 11, 6, 8, 30)
    assert bot_app.next_digest_at(now, "") is None
    assert bot_app.next_digest_at(now, "nope") is None


# ---- dispatcher -------------------------------------------------------------------------
class FakeBot:
    def __init__(self):
        self.sent = []
        self._mid = 100

    async def send_message(self, chat_id, text, **kw):
        self._mid += 1
        self.sent.append({"chat_id": chat_id, "text": text, "message_id": self._mid, **kw})
        return SimpleNamespace(message_id=self._mid)

    async def edit_message_text(self, **kw):
        return True


@pytest.fixture
def app(tmp_path, monkeypatch):
    paths = Paths(tmp_path / "data")
    paths.ensure()
    cfg = Config(paths=paths)
    cfg.telegram.owner_id = OWNER
    db = BotDB(paths.bot_db)
    journal = Journal(paths.journal)
    history = HistoryStore(paths)
    index = IndexWriter(db, paths, history, lambda: journal.last_seq, interval=30)
    ing = Ingestor(cfg, db, journal, history, index)
    a = AppContext(cfg=cfg, db=db, journal=journal, history=history, index=index, ingestor=ing,
                   fts=None, packer=None, llm=None)
    a.drafts = DraftManager(a, FakeBot())
    yield a
    db.close()


def test_dispatcher_routers_and_update_types(app, monkeypatch):
    monkeypatch.setattr(bot_app, "build_owner_router", lambda a: Router(name="owner"))
    dp = bot_app.build_dispatcher(app)
    names = [r.name for r in dp.sub_routers]
    assert names == ["groups", "business", "drafts", "owner"]
    types = set(dp.resolve_used_update_types())
    assert {"business_connection", "business_message", "edited_business_message",
            "deleted_business_messages", "callback_query", "message", "edited_message",
            "my_chat_member"} <= types


class _Packer:
    def __init__(self):
        self.instructions = []

    def build_reply(self, contact_id, name, *, instruction=None):
        self.instructions.append(instruction)
        return SimpleNamespace(messages=[{"role": "user", "content": "hi"}])


class _LLM:
    async def chat(self, messages, **kw):
        return "regenerated text"


async def test_draft_reply_routing(app, monkeypatch):
    """Reply to the edit prompt -> sent as-is; quote-reply to the draft DM -> regeneration with the
    text as instruction (nothing sent); commands and plain text -> owner router."""
    seen = []
    owner = Router(name="owner")

    @owner.message()
    async def _qa(msg: Message):
        seen.append(msg.text)

    monkeypatch.setattr(bot_app, "build_owner_router", lambda a: owner)
    app.packer, app.llm = _Packer(), _LLM()
    dp = bot_app.build_dispatcher(app)
    app.db.insert_contact(42, "Anna", None, "draft", "c1")
    app.db.update_contact(42, last_incoming_ts=datetime.now().timestamp())
    d = app.db.create_draft(42, 42, "c1", 5, status="pending", text="draft")
    app.db.update_draft(d.id, owner_msg_id=77)
    app.db.kv_set("editprompt:76", str(d.id))
    sent = []

    async def fake_send(draft, text, **kw):
        sent.append(text)

    monkeypatch.setattr(app.drafts, "_send_to_contact", fake_send)
    bot = Bot(TOKEN)
    chat = Chat(id=OWNER, type="private", first_name="Me")
    me = User(id=OWNER, is_bot=False, first_name="Me")
    now = datetime.now(timezone.utc)
    bot_user = User(id=1, is_bot=True, first_name="b")
    dm = Message(message_id=77, date=now, chat=chat, from_user=bot_user, text="x")
    prompt = Message(message_id=76, date=now, chat=chat, from_user=bot_user, text="Reply with new text")

    def m(mid, text, reply_to=None):
        return Message(message_id=mid, date=now, chat=chat, from_user=me, text=text, reply_to_message=reply_to)

    try:
        await dp.feed_update(bot, Update(update_id=1, message=m(80, "/who anna", dm)))
        await dp.feed_update(bot, Update(update_id=2, message=m(81, "shorter please", dm)))
        assert sent == [] and app.packer.instructions == ["shorter please"]
        d2 = app.db.get_draft(d.id)
        assert d2.status == "pending" and d2.text == "regenerated text" and d2.owner_msg_id == 77
        await dp.feed_update(bot, Update(update_id=3, message=m(82, "my text", prompt)))
        await dp.feed_update(bot, Update(update_id=4, message=m(83, "what's up?")))
        # a sent draft's DM is no longer an open draft: a quote-reply is a normal question
        await dp.feed_update(bot, Update(update_id=5, message=m(84, "why this?", dm)))
    finally:
        await bot.session.close()
    assert sent == ["my text"]
    assert seen == ["/who anna", "what's up?", "why this?"]
    assert app.db.get_draft(d.id).status == "sent"


async def test_connection_ok_only_for_owner(app):
    app.db.upsert_connection("mine", OWNER, True, True)
    app.db.upsert_connection("theirs", 555, True, True)

    class NoNet:
        async def get_business_connection(self, **kw):
            raise RuntimeError("offline")

    assert await bot_app._connection_ok(app, NoNet(), "mine") is True
    assert await bot_app._connection_ok(app, NoNet(), "theirs") is False
    assert await bot_app._connection_ok(app, NoNet(), "unknown") is False
    assert await bot_app._connection_ok(app, NoNet(), None) is False


async def test_foreign_connection_cached_and_notified_once(app):
    calls = []

    class Api:
        def __init__(self):
            self.sent = []

        async def get_business_connection(self, business_connection_id):
            calls.append(business_connection_id)
            return SimpleNamespace(id=business_connection_id, user=SimpleNamespace(id=555), is_enabled=True,
                                   rights=SimpleNamespace(can_reply=True))

        async def send_message(self, chat_id, text, **kw):
            self.sent.append(text)

    api = Api()
    app.owner_chat.bot = api            # owner DMs go through OwnerChat
    for _ in range(3):
        assert await bot_app._connection_ok(app, api, "foreign") is False
    assert calls == ["foreign"]
    assert app.db.get_connection("foreign").user_id == 555
    assert len(api.sent) == 1 and "another account" in api.sent[0]


def test_safe_rotating_handler_keeps_records_when_rename_blocked(tmp_path):
    import logging
    path = tmp_path / "secretary.log"
    # many backups so that rotation itself never drops a record in this test
    h = bot_app.SafeRotatingFileHandler(path, maxBytes=300, backupCount=50, encoding="utf-8")
    h.retry_seconds = 0.0
    h.setFormatter(logging.Formatter("%(message)s"))
    lg = logging.getLogger("test.rotation")
    lg.propagate = False
    lg.setLevel(logging.INFO)
    lg.addHandler(h)
    try:
        lg.info("rec 000 xxxxxxxxxxxxxxxxxxxx")
        reader = open(path, "r", encoding="utf-8")   # a tailing reader: blocks rename on Windows
        try:
            for i in range(1, 60):
                lg.info("rec %03d xxxxxxxxxxxxxxxxxxxx", i)
        finally:
            reader.close()
        for i in range(60, 80):                      # rotation works again once the reader is gone
            lg.info("rec %03d xxxxxxxxxxxxxxxxxxxx", i)
    finally:
        lg.removeHandler(h)
        h.close()
    files = sorted(tmp_path.glob("secretary.log*"))
    text = "".join(f.read_text(encoding="utf-8") for f in files)
    for i in range(80):
        assert text.count(f"rec {i:03d} ") == 1, i
    assert len(files) > 1                            # rotated after the reader closed
    assert path.stat().st_size <= 600


async def test_set_menu_only_digest_in_owner_chat():
    calls = []

    class B:
        async def set_my_commands(self, commands, scope=None):
            calls.append((commands, scope))

    await bot_app.set_menu(B(), 1000)
    ((cmds, scope),) = calls
    assert [c.command for c in cmds] == ["digest"] and scope.chat_id == 1000

    class Broken:
        async def set_my_commands(self, *a, **kw):
            raise RuntimeError("network")

    await bot_app.set_menu(Broken(), 1000)          # never raises
