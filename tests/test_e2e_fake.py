"""End-to-end test of the real secretary app with only Telegram and the LLM faked.

Real: build_app() (BotDB, Journal, HistoryStore, IndexWriter, Ingestor, FtsIndex, ContextPacker, LLM with
the real openai SDK), DraftManager, build_dispatcher() (business, drafts and owner routers), updates fed
through `dp.feed_update`.
Fake: (a) the aiogram Bot session (records every API method, returns plausible results);
      (b) an OpenAI-compatible HTTP server on 127.0.0.1 (stdlib http.server in a thread).
"""
from __future__ import annotations

import asyncio
import itertools
import json
import re
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable

import pytest
import yaml
from aiogram import Bot
from aiogram.client.session.base import BaseSession
from aiogram.methods import (AnswerCallbackQuery, EditMessageText, GetBusinessConnection, GetMe,
                             SendMessage)
from aiogram.types import (BusinessBotRights, BusinessConnection, BusinessMessagesDeleted, CallbackQuery,
                           Chat, ForceReply, InlineKeyboardMarkup, Message, Update, User)

from secretary import kb
from secretary.bot_app import build_app, build_dispatcher
from secretary.common.config import Config, Paths
from secretary.drafts import DraftManager

ROOT = Path(__file__).resolve().parents[1]
OWNER = 1000
BOT_TOKEN = "123456:TEST"
BOT_ID = 123456
CONN = "bc-e2e-1"
MARINA_ID = 731004582
STRANGER = 2000
OWNER_USER = User(id=OWNER, is_bot=False, first_name="Alex")
BOT_USER = User(id=BOT_ID, is_bot=True, first_name="Secretary", username="secretary_e2e_bot")
MARINA_USER = User(id=MARINA_ID, is_bot=False, first_name="Марина", last_name="Белова", username="marina_b")
MARINA_CHAT = Chat(id=MARINA_ID, type="private", first_name="Марина", last_name="Белова", username="marina_b")
OWNER_CHAT = Chat(id=OWNER, type="private", first_name="Alex")
KEY = str(MARINA_ID)          # contact key: history/<id>/, kb/contacts/<id>.md, journal "contact"

# message ids: one monotonically increasing counter shared by the test and the fake Telegram session
_IDS = itertools.count(5001)
_UPD = itertools.count(1)


def next_id() -> int:
    return next(_IDS)


def now_utc() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


# ---- fake Telegram ---------------------------------------------------------------------------------

class RecordingSession(BaseSession):
    """Records every Bot API call and returns plausible results without any network."""

    def __init__(self) -> None:
        super().__init__()
        self.calls: list[tuple[Any, Any]] = []        # (method, result)

    async def make_request(self, bot, method, timeout=None):
        result: Any = True
        if isinstance(method, SendMessage):
            result = Message(message_id=next_id(), date=now_utc(),
                             chat=Chat(id=int(method.chat_id), type="private"), from_user=BOT_USER,
                             text=method.text, business_connection_id=method.business_connection_id)
        elif isinstance(method, GetBusinessConnection):
            result = BusinessConnection(id=method.business_connection_id, user=OWNER_USER, user_chat_id=OWNER,
                                        date=now_utc(), is_enabled=True,
                                        rights=BusinessBotRights(can_reply=True))
        elif isinstance(method, GetMe):
            result = BOT_USER
        self.calls.append((method, result))
        return result

    async def stream_content(self, url, headers=None, timeout=30, chunk_size=65536, raise_for_status=True):
        if False:  # pragma: no cover
            yield b""

    async def close(self) -> None:
        pass

    # helpers
    def mark(self) -> int:
        return len(self.calls)

    def since(self, mark: int, kind: type | None = None) -> list[tuple[Any, Any]]:
        return [(m, r) for m, r in self.calls[mark:] if kind is None or isinstance(m, kind)]

    def sends(self, mark: int = 0, chat_id: int | None = None) -> list[tuple[SendMessage, Message]]:
        return [(m, r) for m, r in self.since(mark, SendMessage) if chat_id is None or int(m.chat_id) == chat_id]

    def edits(self, mark: int = 0) -> list[EditMessageText]:
        return [m for m, _ in self.since(mark, EditMessageText)]


# ---- fake LLM ------------------------------------------------------------------------------------------

class StubLLM:
    """OpenAI-compatible POST /v1/chat/completions. `script` holds queued responses (str = text reply,
    dict = raw `message` object); when empty a numbered canned reply is returned."""

    def __init__(self) -> None:
        self.requests: list[dict] = []
        self.script: list[str | dict] = []
        self.lock = threading.Lock()
        self.n = 0
        stub = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):  # silence
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
                if not self.path.endswith("/chat/completions"):
                    self.send_response(404)
                    self.end_headers()
                    return
                with stub.lock:
                    stub.requests.append(body)
                    stub.n += 1
                    item = stub.script.pop(0) if stub.script else f"Canned reply {stub.n} — добрый день!"
                if isinstance(item, str):
                    message, finish = {"role": "assistant", "content": item}, "stop"
                else:
                    message, finish = item, ("tool_calls" if item.get("tool_calls") else "stop")
                data = json.dumps({
                    "id": f"chatcmpl-{stub.n}", "object": "chat.completion", "created": int(time.time()),
                    "model": body.get("model", "stub"),
                    "choices": [{"index": 0, "message": message, "finish_reason": finish}],
                    "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
                }, ensure_ascii=False).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}/v1"

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def llm_stub(monkeypatch):
    for k in ("SECRETARY_BOT_TOKEN", "SECRETARY_OWNER_ID", "SECRETARY_LLM_API_KEY", "SECRETARY_DATA_DIR",
              "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    s = StubLLM()
    yield s
    s.close()


def make_cfg(data_dir: Path, stub: StubLLM, *, tools: bool = False) -> Config:
    cfg = Config(paths=Paths(data_dir.resolve()), app_dir=ROOT)
    cfg.telegram.token = BOT_TOKEN
    cfg.telegram.owner_id = OWNER
    cfg.llm.base_url = stub.base_url
    cfg.llm.api_key = "test"
    cfg.llm.model = "stub-model"
    cfg.llm.tools = tools
    cfg.llm.timeout = 10
    cfg.llm.max_retries = 0
    cfg.bot.debounce_seconds = 0.05
    cfg.bot.index_interval_seconds = 3600
    cfg.bot.digest_time = ""
    cfg.paths.ensure()
    kb.ensure_owner_file(cfg.paths, ROOT / "agent" / "templates" / "owner.md")
    return cfg


class Harness:
    """One running instance of the app (as bot_app._run wires it, minus polling/background loops)."""

    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.app = build_app(cfg)
        self.session = RecordingSession()
        self.bot = Bot(BOT_TOKEN, session=self.session)
        self.app.drafts = DraftManager(self.app, self.bot)
        self.dp = build_dispatcher(self.app)

    async def feed(self, **kw) -> None:
        await self.dp.feed_update(self.bot, Update(update_id=next(_UPD), **kw))

    async def close(self) -> None:
        await self.app.drafts.shutdown()
        self.app.index.flush()
        await self.bot.session.close()
        self.app.fts.close()
        self.app.db.close()

    # --- update builders
    async def connect(self) -> None:
        await self.feed(business_connection=BusinessConnection(
            id=CONN, user=OWNER_USER, user_chat_id=OWNER, date=now_utc(), is_enabled=True,
            rights=BusinessBotRights(can_reply=True)))

    async def contact_says(self, text: str) -> Message:
        m = Message(message_id=next_id(), date=now_utc(), chat=MARINA_CHAT, from_user=MARINA_USER, text=text,
                    business_connection_id=CONN)
        await self.feed(business_message=m)
        return m

    async def owner_in_chat(self, text: str, *, msg_id: int | None = None, via_bot: bool = False) -> Message:
        m = Message(message_id=msg_id or next_id(), date=now_utc(), chat=MARINA_CHAT, from_user=OWNER_USER,
                    text=text, business_connection_id=CONN,
                    sender_business_bot=BOT_USER if via_bot else None)
        await self.feed(business_message=m)
        return m

    async def owner_dm(self, text: str, *, reply_to: Message | None = None, user: User = OWNER_USER) -> None:
        chat = OWNER_CHAT if user.id == OWNER else Chat(id=user.id, type="private", first_name=user.first_name)
        await self.feed(message=Message(message_id=next_id(), date=now_utc(), chat=chat, from_user=user,
                                        text=text, reply_to_message=reply_to))

    async def press(self, data: str, dm_msg_id: int) -> None:
        dm = Message(message_id=dm_msg_id, date=now_utc(), chat=OWNER_CHAT, from_user=BOT_USER, text="draft")
        await self.feed(callback_query=CallbackQuery(id=str(next_id()), from_user=OWNER_USER, chat_instance="ci",
                                                     data=data, message=dm))


async def wait_until(pred: Callable[[], bool], timeout: float = 10.0) -> None:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return
        await asyncio.sleep(0.02)
    raise AssertionError("condition not reached in time")


async def settle(h: Harness, extra: float = 0.3) -> None:
    """Let debounce tasks fire and finish."""
    await asyncio.sleep(h.cfg.bot.debounce_seconds + 0.05)
    await wait_until(lambda: not any(not t.done() for t in h.app.drafts._tasks.values()))
    await asyncio.sleep(extra)


def journal(data_dir: Path) -> list[dict]:
    return [json.loads(x) for x in (data_dir / "journal.jsonl").read_text(encoding="utf-8").splitlines() if x]


def history_text(data_dir: Path) -> str:
    return "".join(p.read_text(encoding="utf-8")
                   for p in sorted((data_dir / "history" / KEY).glob("*.md")))


def local_minute(dt: datetime) -> str:
    return dt.astimezone().strftime("%Y-%m-%d %H:%M")


def draft_dms(h: Harness, mark: int) -> list[tuple[SendMessage, Message]]:
    return [(m, r) for m, r in h.session.sends(mark, OWNER)
            if isinstance(m.reply_markup, InlineKeyboardMarkup)
            and any(b.callback_data.startswith("d:send:") for row in m.reply_markup.inline_keyboard for b in row)]


def draft_id_of(dm: SendMessage) -> int:
    return int(dm.reply_markup.inline_keyboard[0][0].callback_data.split(":")[2])


def est_tokens(messages: list[dict]) -> int:
    return sum((len(m.get("content") or "") + 3) // 4 + 4 for m in messages)


def write_card(data_dir: Path, summarized_through: int, journal_seq: int) -> str:
    summary = ("Марина Белова is an accountant preparing my 2025 tax declaration; the fee is 15000 RUB "
               "and she needs the zebracertificate from the clinic.")
    card = f"""---
tg_id: {MARINA_ID}
name: Марина Белова
aliases: [Marina, Марина]
tags: [accountant]
summarized_through: {summarized_through}
updated: {datetime.now():%Y-%m-%d}
---
## Profile
<!-- Owner notes. The KB agent never edits this section. -->

## Key facts
- Accountant; fee 15000 RUB <!-- {datetime.now():%Y-%m-%d} -->

## Open items
- [ ] Me: send the zebracertificate to Marina <!-- {datetime.now():%Y-%m-%d} #m{summarized_through} -->

## Summary
{summary}

## Recent
- {datetime.now():%Y-%m-%d}: first contact; asked about the declaration.
"""
    (data_dir / "kb" / "contacts").mkdir(parents=True, exist_ok=True)
    (data_dir / "kb" / "contacts" / f"{KEY}.md").write_text(card, encoding="utf-8", newline="\n")
    state = {"version": 2, "journal_seq": journal_seq,
             "contacts": {KEY: {"summarized_through": summarized_through}},
             "updated": datetime.now().astimezone().isoformat(timespec="seconds")}
    (data_dir / "state" / "agent.json").write_text(json.dumps(state), encoding="utf-8", newline="\n")
    return summary


def run_validator(data_dir: Path) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, str(ROOT / "scripts" / "validate_kb.py"), str(data_dir)],
                          capture_output=True, text=True, encoding="utf-8", timeout=60)


# ---- the scenario ---------------------------------------------------------------------------------------

async def test_e2e_full_scenario(tmp_path, llm_stub):
    data = tmp_path / "data"
    cfg = make_cfg(data, llm_stub)
    h = Harness(cfg)
    try:
        # 1. business connection --------------------------------------------------------------------
        mk = h.session.mark()
        await h.connect()
        conn = h.app.db.get_connection(CONN)
        assert conn is not None and conn.user_id == OWNER and conn.is_enabled and conn.can_reply
        dms = h.session.sends(mk, OWNER)
        assert len(dms) == 1 and "Business connection active" in dms[0][0].text

        # 2. two quick contact messages -> one debounced draft -------------------------------------------
        mk = h.session.mark()
        m1 = await h.contact_says("Здравствуйте! Это Марина, бухгалтер.")
        m2 = await h.contact_says("Когда сможете прислать документы\nдля декларации?")
        assert draft_dms(h, mk) == []                       # debounce not fired yet
        await h.feed(business_message=m2)                   # Telegram redelivers an update: ignored
        await settle(h)
        hist_file = data / "history" / KEY / f"{datetime.now():%Y-%m}.md"
        text = hist_file.read_text(encoding="utf-8")
        front, body = text.split("---\n")[1], text.split("---\n", 2)[2]
        meta = yaml.safe_load(front)
        assert meta == {"tg_id": MARINA_ID, "name": "Марина Белова", "username": "marina_b",
                        "month": f"{datetime.now():%Y-%m}"}
        assert body == (f"- {local_minute(m1.date)} #m{m1.message_id} **Марина Белова:** Здравствуйте! Это Марина, бухгалтер.\n"
                        f"- {local_minute(m2.date)} #m{m2.message_id} **Марина Белова:** Когда сможете прислать документы\n"
                        f"  для декларации?\n")
        j = journal(data)
        assert [(e["seq"], e["event"]) for e in j] == [(1, "contact_new"), (2, "new"), (3, "new")]
        assert j[0]["name"] == "Марина Белова" and j[0]["tg_id"] == MARINA_ID and j[0]["contact"] == KEY
        assert [e["msg"] for e in j[1:]] == [m1.message_id, m2.message_id]
        assert all(e["file"] == f"history/{KEY}/{datetime.now():%Y-%m}.md" and e["from_owner"] is False
                   for e in j[1:])
        h.app.index.flush()
        index = (data / "INDEX.md").read_text(encoding="utf-8")
        row = [ln for ln in index.splitlines() if f"| {KEY} |" in ln]
        assert len(row) == 1 and row[0].startswith(f"| Марина Белова (@marina_b) | {MARINA_ID} | draft |")
        assert "journal seq 3" in index
        drafts = draft_dms(h, mk)
        assert len(drafts) == 1
        dm, dm_res = drafts[0]
        buttons = [b for r in dm.reply_markup.inline_keyboard for b in r]
        did = draft_id_of(dm)
        assert [b.callback_data for b in buttons] == [f"d:{a}:{did}" for a in ("send", "edit", "regen", "skip")]
        assert dm.text.startswith("✉️ Марина Белова: Когда сможете прислать документы")
        assert len(llm_stub.requests) == 1
        req = llm_stub.requests[0]
        assert req["model"] == "stub-model"
        tail_text = "\n".join(m["content"] for m in req["messages"] if m["role"] in ("user", "assistant"))
        assert "Здравствуйте! Это Марина" in tail_text and "для декларации?" in tail_text
        assert est_tokens(req["messages"]) <= cfg.bot.context_budget_tokens
        canned1 = "Canned reply 1 — добрый день!"
        assert canned1 in dm.text

        # 3. Send -> delivered to contact; echo is recorded as "Me" without side effects -------------------
        mk = h.session.mark()
        await h.press(f"d:send:{did}", dm_res.message_id)
        to_contact = h.session.sends(mk, MARINA_ID)
        assert len(to_contact) == 1
        assert to_contact[0][0].text == canned1 and to_contact[0][0].business_connection_id == CONN
        assert h.app.db.get_draft(did).status == "sent"
        answers = [m for m, _ in h.session.since(mk, AnswerCallbackQuery)]
        assert len(answers) == 1 and answers[0].text == "Sent"
        assert any(e.message_id == dm_res.message_id and "✅ sent" in e.text for e in h.session.edits(mk))
        echo_id = to_contact[0][1].message_id
        mk = h.session.mark()
        n_llm = len(llm_stub.requests)
        await h.owner_in_chat(canned1, msg_id=echo_id, via_bot=True)
        await settle(h)
        assert f"#m{echo_id} **Me:** {canned1}" in history_text(data)
        assert journal(data)[-1]["event"] == "new" and journal(data)[-1]["from_owner"] is True
        assert h.session.since(mk) == []                     # no DMs, no edits
        assert len(llm_stub.requests) == n_llm
        assert h.app.db.get_draft(did).status == "sent"

        # 4. Edit -> ForceReply prompt -> owner's own text is sent ------------------------------------------
        mk = h.session.mark()
        await h.contact_says("Спасибо! И ещё: нужен ИНН.")
        await settle(h)
        (dm, dm_res), = draft_dms(h, mk)
        did = draft_id_of(dm)
        mk = h.session.mark()
        await h.press(f"d:edit:{did}", dm_res.message_id)
        prompts = [(m, r) for m, r in h.session.sends(mk, OWNER) if isinstance(m.reply_markup, ForceReply)]
        assert len(prompts) == 1 and "Марина Белова" in prompts[0][0].text
        prompt_msg = prompts[0][1]
        custom = "Пришлю ИНН сегодня вечером, спасибо!\nАлекс"
        mk = h.session.mark()
        await h.owner_dm(custom, reply_to=prompt_msg)
        to_contact = h.session.sends(mk, MARINA_ID)
        assert [m.text for m, _ in to_contact] == [custom]
        assert to_contact[0][0].business_connection_id == CONN
        d = h.app.db.get_draft(did)
        assert d.status == "sent" and d.text == custom
        assert any("Sent to Марина Белова" in m.text for m, _ in h.session.sends(mk, OWNER))
        assert f"#m{to_contact[0][1].message_id} **Me:** Пришлю ИНН сегодня вечером, спасибо!" in history_text(data)
        n_llm = len(llm_stub.requests)
        assert n_llm == 2          # free-text Q&A must not have been triggered by the edit reply

        # 5. owner answers in the chat himself -> open draft cancelled -----------------------------------
        mk = h.session.mark()
        await h.contact_says("Ок, жду.")
        await settle(h)
        (dm, dm_res), = draft_dms(h, mk)
        did5 = draft_id_of(dm)
        assert h.app.db.get_draft(did5).status == "pending"
        mk = h.session.mark()
        await h.owner_in_chat("Отлично, до связи!")
        assert h.app.db.get_draft(did5).status == "cancelled"
        edits = h.session.edits(mk)
        assert len(edits) == 1 and edits[0].message_id == dm_res.message_id and "answered manually" in edits[0].text
        assert edits[0].reply_markup is None
        assert "**Me:** Отлично, до связи!" in history_text(data)

        # 6. KB agent writes a card; validator passes; reply prompt uses card + only newer messages ------
        h.app.index.flush()
        st = m2.message_id                                       # summarized through the 2nd message
        summary = write_card(data, st, journal_seq=h.app.journal.last_seq)
        res = run_validator(data)
        assert res.returncode == 0, f"validate_kb.py complained:\n{res.stdout}{res.stderr}"
        mk = h.session.mark()
        n_llm = len(llm_stub.requests)
        await h.contact_says("Документы по квартире уже у меня.")
        await settle(h)
        assert len(draft_dms(h, mk)) == 1
        assert len(llm_stub.requests) == n_llm + 1
        req = llm_stub.requests[-1]
        all_text = "\n".join(m["content"] for m in req["messages"])
        assert summary in all_text
        tail_text = "\n".join(m["content"] for m in req["messages"] if m["role"] in ("user", "assistant"))
        assert "Здравствуйте! Это Марина" not in tail_text and "для декларации?" not in tail_text
        for newer in ("Спасибо! И ещё: нужен ИНН.", "Ок, жду.", "Документы по квартире уже у меня."):
            assert newer in tail_text
        assert canned1 in tail_text and "Отлично, до связи!" in tail_text   # owner lines after st
        assert est_tokens(req["messages"]) <= cfg.bot.context_budget_tokens
        h.app.index.flush()
        row = [ln for ln in (data / "INDEX.md").read_text(encoding="utf-8").splitlines() if f"| {KEY} |" in ln][0]
        cells = [c.strip() for c in row.strip("|").split("|")]
        # recorded after st: sent canned1, "нужен ИНН", sent custom edit, "Ок, жду.", "Отлично, до связи!",
        # "Документы по квартире" (replies sent by the bot are recorded at send time; echoes are deduped)
        assert cells[4] == "6"
        assert cells[6] == f"[card](kb/contacts/{KEY}.md)"
        res = run_validator(data)
        assert res.returncode == 0, f"validate_kb.py complained:\n{res.stdout}{res.stderr}"

        # 7. owner commands through the dispatcher ---------------------------------------------------------
        mk = h.session.mark()
        await h.owner_dm("/who марина")
        (who, _), = h.session.sends(mk, OWNER)
        assert who.text.startswith(f"Марина Белова ({MARINA_ID}) · @marina_b")
        assert "Mode: draft" in who.text and "zebracertificate" in who.text

        mk = h.session.mark()
        await h.owner_dm("/mode марина auto")
        (ans, _), = h.session.sends(mk, OWNER)
        assert "draft → auto" in ans.text
        assert journal(data)[-1]["event"] == "mode_change" and journal(data)[-1]["mode"] == "auto"
        assert h.app.db.get_contact(MARINA_ID).mode == "auto"
        # the pending draft from step 6 stays open; a new message supersedes it and is auto-sent
        mk = h.session.mark()
        await h.contact_says("Можно ли подать декларацию онлайн?")
        await settle(h)
        assert draft_dms(h, mk) == []
        auto = h.session.sends(mk, MARINA_ID)
        assert len(auto) == 1 and auto[0][0].business_connection_id == CONN
        auto_text = auto[0][0].text
        assert f"#m{auto[0][1].message_id} **Me:** {auto_text}" in history_text(data)
        assert auto_text.startswith("Canned reply")
        assert any(m.text.startswith("🤖 auto-replied to Марина Белова") for m, _ in h.session.sends(mk, OWNER))

        mk = h.session.mark()
        await h.owner_dm("/status")
        (status, _), = h.session.sends(mk, OWNER)
        assert f"{CONN} (user {OWNER}): enabled, can reply" in status.text and "Contacts: 1" in status.text

        mk = h.session.mark()
        await h.owner_dm("/reindex")
        (ri, _), = h.session.sends(mk, OWNER)
        assert ri.text.startswith("Search index refreshed")
        mk = h.session.mark()
        await h.owner_dm("/find zebracertificate")
        (found, _), = h.session.sends(mk, OWNER)
        assert f"kb/contacts/{KEY}.md" in found.text

        mk = h.session.mark()
        await h.owner_dm("/digest")
        (dg, _), = h.session.sends(mk, OWNER)
        assert dg.text.startswith("📋 Digest") and "Марина Белова" in dg.text and "zebracertificate" in dg.text
        assert dg.reply_markup.inline_keyboard[0][0].callback_data == "dg:read"

        # free-text Q&A with tools disabled -> packed Q&A prompt
        mk = h.session.mark()
        n_llm = len(llm_stub.requests)
        llm_stub.script.append("Марине нужен zebracertificate из клиники.")
        await h.owner_dm("Что нужно Марине от меня?")
        assert [m.text for m, _ in h.session.sends(mk, OWNER)] == ["Марине нужен zebracertificate из клиники."]
        assert len(llm_stub.requests) == n_llm + 1 and "tools" not in llm_stub.requests[-1]

        # non-owner gets nothing
        mk = h.session.mark()
        await h.owner_dm("/status", user=User(id=STRANGER, is_bot=False, first_name="Eve"))
        await h.owner_dm("hello?", user=User(id=STRANGER, is_bot=False, first_name="Eve"))
        assert h.session.since(mk) == []

        # 8. edited and deleted business messages -------------------------------------------------------
        seq0 = h.app.journal.last_seq
        m_edit = await h.contact_says("Встреча в 11:00")
        await settle(h, 0.1)                       # auto mode replies; irrelevant here
        edited = m_edit.model_copy(update={"text": "Встреча в 11:30", "edit_date": int(time.time())})
        await h.feed(edited_business_message=edited)
        await h.feed(deleted_business_messages=BusinessMessagesDeleted(
            business_connection_id=CONN, chat=MARINA_CHAT, message_ids=[m_edit.message_id]))
        ht = history_text(data)
        assert re.search(rf"^- \d{{4}}-\d\d-\d\d \d\d:\d\d #m{m_edit.message_id} \(edited\) "
                         rf"\*\*Марина Белова:\*\* Встреча в 11:30$", ht, re.M)
        assert re.search(rf"^- \d{{4}}-\d\d-\d\d \d\d:\d\d #m{m_edit.message_id} \(deleted\)$", ht, re.M)
        evs = [e for e in journal(data) if e["seq"] > seq0 and e.get("msg") == m_edit.message_id]
        assert [e["event"] for e in evs] == ["new", "edit", "delete"]
        assert all(e["file"] == f"history/{KEY}/{datetime.now():%Y-%m}.md" for e in evs)

        # leave a pending draft for the restart check
        mk = h.session.mark()
        await h.owner_dm("/mode марина draft")
        await h.contact_says("Перезвоните, пожалуйста, завтра.")
        await settle(h)
        (dm, dm_res), = draft_dms(h, mk)
        pending_id = draft_id_of(dm)
        assert h.app.db.get_draft(pending_id).status == "pending"
        last_seq = h.app.journal.last_seq
    finally:
        await h.close()

    # 9. restart on the same data_dir ----------------------------------------------------------------------
    h2 = Harness(make_cfg(data, llm_stub))
    try:
        assert h2.app.journal.last_seq == last_seq
        mk = h2.session.mark()
        await h2.press(f"d:send:{pending_id}", dm_res.message_id)
        sent = h2.session.sends(mk, MARINA_ID)
        assert len(sent) == 1 and sent[0][0].text == dm.text.split("\n\n", 1)[1]
        assert h2.app.db.get_draft(pending_id).status == "sent"
        mk = h2.session.mark()
        await h2.contact_says("Хорошо, созвонимся.")     # connection row is known: no GetBusinessConnection
        await settle(h2)
        assert h2.session.since(mk, GetBusinessConnection) == []
        j = journal(data)
        # +1 the sent draft recorded at send time, +1 the contact's message
        assert j[-1]["seq"] == last_seq + 2 and j[-1]["event"] == "new" and j[-1]["contact"] == KEY
        assert j[-2]["msg"] == sent[0][1].message_id and j[-2]["from_owner"] is True
        assert [e["seq"] for e in j] == list(range(1, len(j) + 1))
        assert sum(1 for e in j if e["event"] == "contact_new") == 1
        assert [c.tg_id for c in h2.app.db.list_contacts()] == [MARINA_ID]
        assert sorted(p.name for p in (data / "history").iterdir()) == [KEY]
        (dm2, dm2_res), = draft_dms(h2, mk)
        did2 = draft_id_of(dm2)
        mk = h2.session.mark()
        await h2.press(f"d:edit:{did2}", dm2_res.message_id)
        (_, prompt2), = [(m, r) for m, r in h2.session.sends(mk, OWNER) if isinstance(m.reply_markup, ForceReply)]
        h2.app.index.flush()
        res = run_validator(data)
        assert res.returncode == 0, f"validate_kb.py complained:\n{res.stdout}{res.stderr}"
    finally:
        await h2.close()

    # second restart: the edit prompt opened before the restart still routes the owner's reply
    h3 = Harness(make_cfg(data, llm_stub))
    try:
        mk = h3.session.mark()
        await h3.owner_dm("Созвонимся в 10:00.", reply_to=prompt2)
        assert [m.text for m, _ in h3.session.sends(mk, MARINA_ID)] == ["Созвонимся в 10:00."]
        assert h3.app.db.get_draft(did2).status == "sent"
    finally:
        await h3.close()


# ---- extra scenarios ----------------------------------------------------------------------------------

async def test_e2e_unknown_connection_verified_via_api(tmp_path, llm_stub):
    """A business message arriving before any business_connection update: the bot asks Telegram
    (GetBusinessConnection), stores the row and processes the message."""
    h = Harness(make_cfg(tmp_path / "data", llm_stub))
    try:
        mk = h.session.mark()
        await h.contact_says("Добрый вечер!")
        assert len(h.session.since(mk, GetBusinessConnection)) == 1
        assert h.app.db.get_connection(CONN).user_id == OWNER
        await settle(h)
        assert len(draft_dms(h, mk)) == 1
    finally:
        await h.close()


async def test_e2e_qa_with_tools(tmp_path, llm_stub):
    """Owner free-text question with tool calling: the stub asks for get_contact, then answers."""
    data = tmp_path / "data"
    cfg = make_cfg(data, llm_stub, tools=True)
    h = Harness(cfg)
    try:
        await h.connect()
        m = await h.contact_says("Нужен ИНН и справка zebracertificate.")
        await settle(h)
        write_card(data, m.message_id, journal_seq=h.app.journal.last_seq)
        n = len(llm_stub.requests)
        llm_stub.script += [
            {"role": "assistant", "content": None, "tool_calls": [{
                "id": "call_1", "type": "function",
                "function": {"name": "get_contact", "arguments": json.dumps({"name": "марина"}, ensure_ascii=False)}}]},
            f"Марине нужна справка zebracertificate (kb/contacts/{KEY}.md).",
        ]
        mk = h.session.mark()
        await h.owner_dm("Что нужно Марине?")
        reqs = llm_stub.requests[n:]
        assert len(reqs) == 2
        assert {t["function"]["name"] for t in reqs[0]["tools"]} >= {"search_kb", "get_contact", "recent_messages"}
        tool_msgs = [x for x in reqs[1]["messages"] if x["role"] == "tool"]
        assert len(tool_msgs) == 1 and tool_msgs[0]["tool_call_id"] == "call_1"
        assert f"kb/contacts/{KEY}.md" in tool_msgs[0]["content"] and "zebracertificate" in tool_msgs[0]["content"]
        assert [x.text for x, _ in h.session.sends(mk, OWNER)] == [
            f"Марине нужна справка zebracertificate (kb/contacts/{KEY}.md)."]
    finally:
        await h.close()


async def test_e2e_rename_keeps_folder(tmp_path, llm_stub):
    """A contact who changes their Telegram name stays the same contact: same history folder, same
    journal key; the journal gets a `rename` event and INDEX.md shows the new name with the same id."""
    data = tmp_path / "data"
    h = Harness(make_cfg(data, llm_stub))
    try:
        await h.connect()
        await h.contact_says("Здравствуйте!")
        renamed_chat = MARINA_CHAT.model_copy(update={"first_name": "Марья"})
        renamed_user = MARINA_USER.model_copy(update={"first_name": "Марья"})
        m = Message(message_id=next_id(), date=now_utc(), chat=renamed_chat, from_user=renamed_user,
                    text="Это снова я, сменила имя.", business_connection_id=CONN)
        await h.feed(business_message=m)
        await settle(h)
        assert sorted(p.name for p in (data / "history").iterdir()) == [KEY]
        ht = history_text(data)
        assert "**Марина Белова:** Здравствуйте!" in ht
        assert f"#m{m.message_id} **Марья Белова:** Это снова я, сменила имя." in ht
        j = journal(data)
        assert {e["contact"] for e in j} == {KEY}
        assert [e["event"] for e in j].count("contact_new") == 1
        ren = [e for e in j if e["event"] == "rename"]
        assert len(ren) == 1 and ren[0]["name"] == "Марья Белова"
        c = h.app.db.get_contact(MARINA_ID)
        assert c.name == "Марья Белова" and [x.tg_id for x in h.app.db.list_contacts()] == [MARINA_ID]
        h.app.index.flush()
        index = (data / "INDEX.md").read_text(encoding="utf-8")
        rows = [ln for ln in index.splitlines() if f"| {KEY} |" in ln]
        assert len(rows) == 1 and rows[0].startswith(f"| Марья Белова (@marina_b) | {MARINA_ID} |")
        # owner commands find the contact by the new name and by id
        mk = h.session.mark()
        await h.owner_dm("/who Марья")
        await h.owner_dm(f"/who {MARINA_ID}")
        outs = [x.text for x, _ in h.session.sends(mk, OWNER)]
        assert len(outs) == 2 and all(o.startswith(f"Марья Белова ({MARINA_ID})") for o in outs)
    finally:
        await h.close()


async def test_e2e_import_and_link(tmp_path, llm_stub):
    """A Telegram Desktop export is imported while the bot is stopped; the chat is saved under a
    different name than the contact's Telegram name, so it stays parked until the owner links it
    with /link. The history then holds the imported lines first, and the journal an `import` event."""
    from datetime import date, timedelta

    from secretary.importer import run as run_import
    from test_importer import make_export

    data = tmp_path / "data"
    cfg = make_cfg(data, llm_stub)
    recent = now_utc() - timedelta(days=3)
    owner = "Owner Person"
    chats = [{"folder": "chat_0001", "name": "Марина бухгалтер", "pages": [[
        {"id": 101, "author": "Марина бухгалтер", "text": "Пришлите выписку до пятницы", "at": recent},
        {"id": 102, "author": owner, "text": "Хорошо", "at": recent + timedelta(minutes=1)}]]}]
    chats += [{"folder": f"chat_00{9 + i}", "name": f"F{i}", "pages": [[
        {"id": 200 + i * 2, "author": f"F{i}", "text": "x", "at": recent},
        {"id": 201 + i * 2, "author": owner, "text": "y", "at": recent}]]} for i in range(3)]
    export = make_export(tmp_path / "export", chats)
    out: list[str] = []
    assert run_import(export, cfg, out=out.append, as_of=date.today()) == 0, out

    h = Harness(cfg)
    try:
        await h.connect()
        await h.contact_says("Добрый день, это Марина")
        await settle(h)
        mk = h.session.mark()
        await h.owner_dm("/imports марина")
        listing = [x.text for x, _ in h.session.sends(mk, OWNER)][-1]
        key = re.search(r"\[([a-z0-9-]+)\]", listing).group(1)
        assert key == "marina-bukhgalter" and "★" in listing
        mk = h.session.mark()
        await h.owner_dm(f"/link {key} Марина Белова")
        reply = [x.text for x, _ in h.session.sends(mk, OWNER)][-1]
        assert reply.startswith(f"Linked Марина бухгалтер [{key}] → Марина Белова ({MARINA_ID}): 2 message(s).")
        ht = history_text(data)
        assert ht.index("#m101 **Марина бухгалтер:** Пришлите выписку") < ht.index("Добрый день, это Марина")
        assert "#m102 **Me:** Хорошо" in ht
        imp = [e for e in journal(data) if e["event"] == "import"]
        assert len(imp) == 1 and imp[0]["contact"] == KEY and imp[0]["msg"] == 102 and imp[0]["recent_from"]
        assert not (data / "history" / "_import" / key).exists()
        h.app.index.flush()
        assert run_validator(data).returncode == 0
    finally:
        await h.close()
