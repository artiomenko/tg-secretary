"""Telegram Desktop HTML export: parser, importer, adoption (CONTRACT §11)."""
from __future__ import annotations

import html as htmllib
import importlib.util
import json
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest
from aiogram.types import Chat, Message, User

from secretary import tgexport
from secretary.adoption import Adopter, ImportState, import_root, merge_blocks, split_file, Block
from secretary.common.config import Config, Paths
from secretary.common.journal import Journal
from secretary.fts import FtsIndex
from secretary.history import HistoryLine, HistoryStore, parse_lines, resolve
from secretary.importer import EXIT_LOCKED, EXIT_OK, run
from secretary.index_md import IndexWriter
from secretary.ingest import Ingestor
from secretary.store import BotDB

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("validate_kb", ROOT / "scripts" / "validate_kb.py")
validate_kb = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(validate_kb)

OWNER_ID = 1000
OWNER = "Alex Owner"
TZ = timezone(timedelta(hours=1))
NOW = datetime(2026, 11, 5, 12, 0, tzinfo=TZ)


# ---- synthetic export ---------------------------------------------------------------------------

def _ts(dt: datetime) -> str:
    return dt.strftime("%d.%m.%Y %H:%M:%S UTC+01:00")


def _msg_html(m: dict) -> str:
    if m.get("service"):
        return f'<div class="message service" id="message-{m["id"]}"><div class="body details">{m["service"]}</div></div>'
    joined = m.get("author") is None
    parts = [f'<div class="message default clearfix{" joined" if joined else ""}" id="message{m["id"]}">']
    if not joined:
        parts.append('<div class="pull_left userpic_wrap"><div class="userpic"><div class="initials">X</div></div></div>')
    parts.append('<div class="body">')
    parts.append(f'<div class="pull_right date details" title="{_ts(m["at"])}">{m["at"]:%H:%M}</div>')
    if not joined:
        parts.append(f'<div class="from_name">\n{htmllib.escape(m["author"])}\n</div>')
    if m.get("reply"):
        parts.append(f'<div class="reply_to details">In reply to <a href="#go_to_message{m["reply"]}" '
                     f'onclick="return GoToMessage({m["reply"]})">this message</a></div>')
    inner = []
    if m.get("media"):
        cls, title, status = m["media"]
        inner.append(f'<div class="media_wrap clearfix"><div class="media clearfix pull_left {cls}">'
                     f'<div class="fill pull_left"></div><div class="body"><div class="title bold">\n{title}\n</div>'
                     f'<div class="status details">\n{status}\n</div></div></div></div>')
    if m.get("text") is not None:
        inner.append(f'<div class="text">\n{m["text"]}\n</div>')
    if m.get("fwd"):
        parts.append(f'<div class="pull_left forwarded userpic_wrap"></div><div class="forwarded body">'
                     f'<div class="from_name">\n{m["fwd"]}<span class="date details" title="x"> 01.01.2025</span>\n</div>'
                     + "".join(inner) + "</div>")
    else:
        parts += inner
    parts.append("</div></div>")
    return "\n".join(parts)


def make_export(root: Path, chats: list[dict]) -> Path:
    """chats: {folder, name, type, pages: [[msg, ...], ...]}"""
    (root / "lists").mkdir(parents=True)
    entries = []
    for c in chats:
        entries.append(
            f'<a class="entry block_link clearfix" href="../chats/{c["folder"]}/messages.html#allow_back">'
            f'<div class="pull_left userpic_wrap"><div class="userpic"><div class="initials">X</div></div></div>'
            f'<div class="body"><div class="pull_right info details">\n{c.get("type", "private")}\n</div>'
            f'<div class="name bold">\n{htmllib.escape(c["name"])}\n</div>'
            f'<div class="details_entry details">\n{sum(len(p) for p in c["pages"])} messages\n</div></div></a>')
        d = root / "chats" / c["folder"]
        d.mkdir(parents=True)
        for i, page in enumerate(c["pages"], 1):
            name = "messages.html" if i == 1 else f"messages{i}.html"
            body = "\n".join(_msg_html(m) for m in page)
            (d / name).write_text(
                f'<!DOCTYPE html><html><head><meta charset="utf-8"/><title>Exported Data</title></head><body>'
                f'<div class="page_wrap"><div class="page_header"><div class="text bold">{c["name"]}</div></div>'
                f'<div class="page_body chat_page"><div class="history">\n{body}\n</div></div></div></body></html>',
                encoding="utf-8")
    (root / "lists" / "chats.html").write_text(
        '<!DOCTYPE html><html><body><div class="page_wrap"><div class="page_body list_page">'
        f'<div class="entry_list">{"".join(entries)}</div></div></div></body></html>', encoding="utf-8")
    (root / "chats").mkdir(exist_ok=True)
    return root


def at(days_ago: float, minute: int = 0) -> datetime:
    return NOW - timedelta(days=days_ago) + timedelta(minutes=minute)


def m(mid, author, text=None, when=None, **kw):
    return {"id": mid, "author": author, "text": text, "at": when or at(100), **kw}


def owner_filler(n_chats: int) -> list[dict]:
    """Extra chats so that only the owner appears in many chats (owner detection)."""
    out = []
    for i in range(n_chats):
        out.append({"folder": f"chat_09{i:02d}", "name": f"Filler {i}",
                    "pages": [[m(900 + i * 2, f"Filler {i}", "hello", at(400)),
                               m(901 + i * 2, OWNER, "hi", at(400, 1))]]})
    return out


@pytest.fixture
def export(tmp_path) -> Path:
    chats = [
        {"folder": "chat_0001", "name": "Anna (work)", "pages": [
            [m(100, "Anna Smith", "first<br>second &amp; more", at(200)),
             m(101, OWNER, "reply", at(200, 1)),
             {"id": -1, "service": "1 November 2026"},
             m(102, None, "joined line", at(200, 2))],          # joined: still the owner
            [m(103, None, None, at(10), media=("media_voice_message", "Voice message", "00:12, 20 KB")),
             m(500, "Anna Smith", "already live", at(1))],
        ]},
        {"folder": "chat_0002", "name": "Bob", "pages": [[
            m(110, "Bob", None, at(5), media=("media_file", "report.pdf", "1 MB"), ),
            m(111, OWNER, "thanks", at(5, 1), fwd="Someone Else"),
            m(112, "Bob", None, at(5, 2), media=("media_call", "Bob", "Missed")),
            m(113, "Bob", None, at(5, 3), media=("media_contact", "Nina", "+1 555 0100")),
        ]]},
        {"folder": "chat_0003", "name": "Some group", "type": "group", "pages": [[m(120, "X", "g", at(5))]]},
        {"folder": "chat_0004", "name": "Carol", "pages": [[
            m(130, "Carol", "old", at(300)), m(131, OWNER, "ok", at(300, 1))]]},
        {"folder": "chat_0005", "name": "Dave", "pages": [[m(140, "Dave", "d1", at(50))]]},
        {"folder": "chat_0006", "name": "Dave", "pages": [[m(150, "Dave", "d2", at(60))]]},
        {"folder": "chat_0007", "name": "Deleted Account", "pages": [[m(160, "Deleted Account", "x", at(70))]]},
        {"folder": "chat_0008", "name": "Empty", "pages": [[{"id": -2, "service": "created"}]]},
    ] + owner_filler(4)
    return make_export(tmp_path / "export", chats)


@pytest.fixture
def env(tmp_path):
    paths = Paths(tmp_path / "data")
    paths.ensure()
    cfg = Config(paths=paths)
    cfg.telegram.owner_id = OWNER_ID
    db = BotDB(paths.bot_db)
    journal = Journal(paths.journal)
    h = HistoryStore(paths)
    # live state: Anna (111) wrote #m500 through the bot; Carol (222) and Dave (333) are known
    live_ts = at(1).astimezone().replace(tzinfo=None, second=0)
    db.insert_contact(111, "Anna S", "anna_s", "draft", "c1")
    h.append(111, HistoryLine(live_ts, 500, "new", "Anna S", "already live", False), name="Anna S", username="anna_s")
    h.append(111, HistoryLine(live_ts, 501, "new", "Anna S", "newer live", False), name="Anna S", username="anna_s")
    db.record_message(111, 500, at(1).timestamp(), False)
    db.record_message(111, 501, at(1).timestamp(), False)
    db.update_contact(111, last_msg_id=501, last_msg_ts=at(1).timestamp())
    db.insert_contact(222, "Carol", None, "draft", "c1")
    db.insert_contact(333, "Dave", None, "draft", "c1")
    db.close()
    return cfg


def do_import(export, cfg, **kw):
    out: list[str] = []
    kw.setdefault("as_of", date(2026, 11, 5))
    rc = run(export, cfg, out=out.append, **kw)
    return rc, "\n".join(out)


def journal_events(cfg):
    return [json.loads(x) for x in cfg.paths.journal.read_text(encoding="utf-8").splitlines() if x.strip()]


# ---- parser ---------------------------------------------------------------------------------------

def test_parser_reads_chats_pages_and_tags(export):
    chats = tgexport.list_chats(export)
    assert [c.folder for c in chats][:3] == ["chat_0001", "chat_0002", "chat_0003"]
    assert chats[2].type == "group" and chats[0].name == "Anna (work)"
    msgs = tgexport.chat_messages(export / "chats" / "chat_0001")
    assert [x.msg_id for x in msgs] == [100, 101, 102, 103, 500]
    assert msgs[0].text == "first\nsecond & more" and msgs[0].author == "Anna Smith"
    assert msgs[2].author == OWNER                       # joined message inherits the sender
    assert msgs[3].author == OWNER and msgs[3].text == "[voice 0:12]"   # also across pages
    assert msgs[0].ts == at(200)
    bob = tgexport.chat_messages(export / "chats" / "chat_0002")
    assert bob[0].text == "[document report.pdf]"
    assert bob[1].text == "[forwarded from Someone Else] thanks" and bob[1].forwarded_from == "Someone Else"
    assert bob[2].text == "[call Missed]"
    assert bob[3].text == "[contact Nina]" and "555" not in bob[3].text


def test_merge_blocks_keeps_id_order_and_skips_duplicates(tmp_path):
    f = tmp_path / "2026-11.md"
    f.write_text("---\ntg_id: 1\n---\n- 2026-11-05 10:00 #m500 **A:** x\n  more\n- 2026-11-05 10:05 #m500 (edited) **A:** e\n",
                 encoding="utf-8")
    added = merge_blocks(f, [Block(300, "new", "- 2026-11-01 09:00 #m300 **A:** old\n"),
                             Block(500, "new", "- dup\n"),
                             Block(600, "new", "- 2026-11-06 09:00 #m600 **A:** later\n")], "IGNORED")
    assert [b.msg_id for b in added] == [300, 600]
    text = f.read_text(encoding="utf-8")
    assert text.startswith("---\ntg_id: 1\n---\n- 2026-11-01 09:00 #m300 **A:** old\n- 2026-11-05 10:00 #m500")
    assert text.endswith("#m500 (edited) **A:** e\n- 2026-11-06 09:00 #m600 **A:** later\n")
    header, blocks = split_file(text)
    assert header == "---\ntg_id: 1\n---\n" and [b.msg_id for b in blocks] == [300, 500, 500, 600]


# ---- importer -------------------------------------------------------------------------------------

def test_import_matches_parks_and_journals(export, env):
    cfg = env
    rc, report = do_import(export, cfg)
    assert rc == EXIT_OK, report
    paths = cfg.paths
    assert f"Owner name(s): {OWNER}" in report
    assert "Matched to contacts: 2 (id: 1, name: 1)" in report
    assert "contact 333 matches several chats by name" in report

    # Anna: matched by the shared message id 500 although the names differ
    files = sorted(p.name for p in (paths.history_dir / "111").glob("*.md"))
    assert len(files) >= 2
    lines = [ln for f in sorted((paths.history_dir / "111").glob("*.md"))
             for ln in parse_lines(f.read_text(encoding="utf-8"))]
    assert [ln.msg_id for ln in lines] == [100, 101, 102, 103, 500, 501]       # no duplicate #m500
    assert lines[1].from_owner and lines[2].from_owner and lines[0].author == "Anna Smith"
    newest = (paths.history_dir / "111" / files[-1]).read_text(encoding="utf-8")
    assert newest.startswith("---\ntg_id: 111\nname: Anna S\nusername: anna_s\n")   # live header kept

    # Carol: unique exact name -> matched, Dave: two chats -> both parked, Bob: unknown -> parked
    assert (paths.history_dir / "222").is_dir()
    st = ImportState.load(paths)
    parked = {k for k, c in st.chats.items() if not c["adopted_by"] and not k.startswith("filler")}
    assert parked == {"bob", "dave", "dave-2", "deleted-account"}
    assert st.chats["anna-work"]["adopted_by"] == "111" and st.chats["anna-work"]["match"] == "id"
    assert st.chats["carol"]["match"] == "name" and st.chats["anna-work"]["aliases"] == ["Anna Smith"]
    assert st.chats["bob"]["recent"] and not st.chats["carol"]["recent"]
    assert "chat_0003" not in {c["folder"] for c in st.chats.values()}          # group skipped
    bob = (import_root(paths) / "bob").glob("*.md")
    text = "".join(p.read_text(encoding="utf-8") for p in bob)
    assert text.startswith("---\ntg_id: null\nname: Bob\n") and "**Me:** [forwarded from Someone Else] thanks" in text

    evs = [e for e in journal_events(cfg) if e["event"] == "import"]
    assert {e["contact"] for e in evs} == {"111", "222"}
    anna = next(e for e in evs if e["contact"] == "111")
    assert anna["msg"] == 103 and anna["first_msg"] == 100 and anna["messages"] == 4
    assert anna["recent_from"] == "2026-10-06" and anna["file"] == anna["files"][-1]
    carol = next(e for e in evs if e["contact"] == "222")
    assert carol["recent_from"] is None                                         # nothing recent
    assert anna["chat"] == "anna-work"

    # only the recent parked chat (Bob, 5 days ago) is announced for onboarding topics
    pend = [e for e in journal_events(cfg) if e["event"] == "import_pending"]
    assert [e["chat"] for e in pend] == ["bob"]
    assert pend[0]["contact"] == "" and pend[0]["name"] == "Bob" and pend[0]["recent_from"] == "2026-10-06"
    assert pend[0]["first_msg"] == 110 and pend[0]["msg"] == 113
    assert all(f.startswith("history/_import/bob/") for f in pend[0]["files"]) and pend[0]["file"] == pend[0]["files"][-1]
    assert st.chats["bob"]["pending_seq"] == pend[0]["seq"] and st.chats["bob"]["pending_msg"] == 113
    assert "import_pending` events (recent parked chats, for topics): 1" in report

    db = BotDB(paths.bot_db)
    assert db.find_message_contact(100) == 111 and db.import_key_for([110]) == "bob"
    assert db.get_contact(111).last_msg_id == 501                               # not lowered
    db.close()
    assert "Anna S" in paths.index_md.read_text(encoding="utf-8")
    assert validate_kb.Validator(paths.data_dir).run() == []

    # second run: nothing new
    before = {p: p.read_bytes() for p in paths.history_dir.rglob("*.md")}
    rc, report = do_import(export, cfg)
    assert rc == EXIT_OK and "Messages written: 0" in report and "`import` events: 0" in report
    assert "for topics): 0" in report                                           # announced once
    assert {p: p.read_bytes() for p in paths.history_dir.rglob("*.md")} == before

    # a topic built from the pending chat validates; an unknown key does not
    topic = ("---\ntitle: Quarterly report\nstatus: active\ncontacts: []\npending_chats: [bob]\n"
             "updated: 2026-11-05\n---\n## Summary\n\nBob sends the report.\n\n## Decisions\n\n"
             "## Open items\n\n- [ ] Bob: send the final report <!-- _import/bob #m110 -->\n\n"
             "## Timeline\n\n- 2026-10-31 Bob: report draft shared\n")
    (paths.topics_dir / "quarterly-report.md").write_text(topic, encoding="utf-8", newline="\n")
    (paths.kb_dir / "TOPICS.md").write_text(
        "# Topics\n\n| Topic | Slug | Status | Contacts | Updated |\n|---|---|---|---|---|\n"
        "| Quarterly report | quarterly-report | active | Bob | 2026-11-05 |\n", encoding="utf-8", newline="\n")
    assert validate_kb.Validator(paths.data_dir).run() == []
    (paths.topics_dir / "quarterly-report.md").write_text(topic.replace("[bob]", "[nobody-here]"),
                                                          encoding="utf-8", newline="\n")
    assert any("nobody-here" in e for e in validate_kb.Validator(paths.data_dir).run())


def _ids(folder):
    return {ln.msg_id for f in folder.glob("*.md") for ln in parse_lines(f.read_text(encoding="utf-8"))}


def test_reimport_with_renumbered_folders(export, env, tmp_path):
    """Every export numbers its chat folders anew: the number must not decide which chat it is."""
    paths = env.paths
    do_import(export, env)
    newer = make_export(tmp_path / "export2", [
        {"folder": "chat_0001", "name": "Bob", "pages": [[                 # was Anna's number
            m(113, "Bob", "old", at(5)), m(114, "Bob", "new from Bob", at(1))]]},
        {"folder": "chat_0002", "name": "Anna renamed", "pages": [[        # was Bob's number
            m(103, "Anna Smith", "old", at(10)), m(104, "Anna Smith", "new from Anna", at(2))]]},
        {"folder": "chat_0004", "name": "Newcomer", "pages": [[            # was Carol's number
            m(600, "Newcomer", "hello", at(1))]]},
        {"folder": "chat_0005", "name": "Dave", "pages": [[                # was the other Dave's number
            m(150, "Dave", "d2", at(60)), m(151, "Dave", "d2 more", at(2))]]},
        {"folder": "chat_0006", "name": "Dave", "pages": [[m(140, "Dave", "d1", at(50))]]},
    ] + owner_filler(4))
    rc, report = do_import(newer, env, owner_names=[OWNER])
    assert rc == EXIT_OK, report
    st = ImportState.load(paths)
    assert st.chats["anna-work"]["adopted_by"] == "111" and st.chats["carol"]["adopted_by"] == "222"
    assert not st.chats["bob"]["adopted_by"] and not st.chats["newcomer"]["adopted_by"]
    assert _ids(paths.history_dir / "111") == {100, 101, 102, 103, 104, 500, 501}
    assert _ids(paths.history_dir / "222") == {130, 131}
    assert _ids(import_root(paths) / "bob") == {110, 111, 112, 113, 114}
    assert _ids(import_root(paths) / "newcomer") == {600}
    assert _ids(import_root(paths) / "dave") == {140}
    assert _ids(import_root(paths) / "dave-2") == {150, 151}
    assert not (import_root(paths) / "bob-2").exists()
    assert validate_kb.Validator(paths.data_dir).run() == []


def test_reimport_of_newer_messages_only_matches_parked_chat_by_name(export, env, tmp_path):
    paths = env.paths
    do_import(export, env)
    newer = make_export(tmp_path / "export2", [
        {"folder": "chat_0007", "name": "Bob", "pages": [[m(610, "Bob", "continues", at(1))]]},
        {"folder": "chat_0001", "name": "Deleted Account", "pages": [[m(630, "Deleted Account", "y", at(1))]]},
        {"folder": "chat_0002", "name": "Carol", "pages": [[m(50, "Carol", "another one", at(350))]]},
    ] + owner_filler(4))
    rc, report = do_import(newer, env, owner_names=[OWNER])
    assert rc == EXIT_OK, report
    assert _ids(import_root(paths) / "bob") == {110, 111, 112, 113, 610}
    assert _ids(import_root(paths) / "deleted-account") == {160}           # generic names never match


def test_reimport_same_name_but_older_messages_is_another_chat(export, env, tmp_path):
    do_import(export, env)
    newer = make_export(tmp_path / "export2", [
        {"folder": "chat_0002", "name": "Bob", "pages": [[m(90, "Bob", "other Bob", at(250))]]}] + owner_filler(4))
    do_import(newer, env, owner_names=[OWNER])
    assert _ids(import_root(env.paths) / "bob") == {110, 111, 112, 113}
    assert _ids(import_root(env.paths) / "bob-2") == {90}


def test_reimport_skips_chats_that_mix_known_chats(export, env, tmp_path):
    do_import(export, env)
    before = {p: p.read_bytes() for p in env.paths.history_dir.rglob("*.md")}
    newer = make_export(tmp_path / "export2", [
        {"folder": "chat_0002", "name": "Bob", "pages": [[
            m(113, "Bob", "x", at(5)), m(140, "Dave", "d1", at(4)), m(640, "Bob", "new", at(1))]]}] + owner_filler(4))
    rc, report = do_import(newer, env, owner_names=[OWNER])
    assert rc == EXIT_OK and "several imported chats (bob, dave); skipped" in report
    assert {p: p.read_bytes() for p in env.paths.history_dir.rglob("*.md")} == before


def test_reimport_moves_a_parked_chat_that_now_matches_a_contact(export, env, tmp_path):
    paths = env.paths
    do_import(export, env)
    db = BotDB(paths.bot_db)
    db.insert_contact(444, "Roberto", None, "draft", "c1")
    db.record_message(444, 115, at(1).timestamp(), False)          # Bob's chat has a live message now
    db.close()
    newer = make_export(tmp_path / "export2", [
        {"folder": "chat_0001", "name": "Bob", "pages": [[          # 110..112 are only in the parked files
            m(113, "Bob", "old", at(5)), m(114, "Bob", "new", at(2)), m(115, "Bob", "live", at(1))]]},
    ] + owner_filler(4))
    rc, report = do_import(newer, env, owner_names=[OWNER])
    assert rc == EXIT_OK, report
    assert not (import_root(paths) / "bob").exists()
    assert _ids(paths.history_dir / "444") == {110, 111, 112, 113, 114}
    st = ImportState.load(paths)
    assert st.chats["bob"]["adopted_by"] == "444" and st.chats["bob"]["match"] == "id"
    ev = [e for e in journal_events(env) if e["event"] == "import" and e["contact"] == "444"]
    assert len(ev) == 1 and ev[0]["chat"] == "bob" and ev[0]["first_msg"] == 110 and ev[0]["pending_seq"]
    db = BotDB(paths.bot_db)
    assert db.find_message_contact(110) == 444 and db.find_message_contact(114) == 444
    db.close()
    assert validate_kb.Validator(paths.data_dir).run() == []


def test_dry_run_writes_nothing(export, env):
    cfg = env
    snapshot = {p: p.read_bytes() for p in cfg.paths.data_dir.rglob("*") if p.is_file() and "bot.db" not in p.name}
    rc, report = do_import(export, cfg, dry_run=True)
    assert rc == EXIT_OK and "DRY RUN" in report
    assert "Messages to write: " in report
    after = {p: p.read_bytes() for p in cfg.paths.data_dir.rglob("*") if p.is_file() and "bot.db" not in p.name}
    assert after == snapshot


def test_refuses_while_bot_runs(export, env):
    from secretary.bot_app import acquire_lock, release_lock
    lock = acquire_lock(env.paths.state_dir / "bot.lock")
    try:
        rc, report = do_import(export, env)
    finally:
        release_lock(lock)
    assert rc == EXIT_LOCKED and "Stop it first" in report


def test_owner_name_override(export, env):
    rc, report = do_import(export, env, owner_names=["Bob"], dry_run=True)
    assert "Owner name(s): Bob" in report


def test_not_an_export(tmp_path, env):
    rc, report = do_import(tmp_path, env)
    assert rc == 2 and "not a Telegram Desktop HTML export" in report


# ---- adoption -------------------------------------------------------------------------------------

@pytest.fixture
def imported(export, env):
    rc, report = do_import(export, env)
    assert rc == EXIT_OK, report
    paths = env.paths
    db = BotDB(paths.bot_db)
    journal = Journal(paths.journal)
    h = HistoryStore(paths)
    idx = IndexWriter(db, paths, h, lambda: journal.last_seq, interval=30)
    ing = Ingestor(env, db, journal, h, idx)
    ing.adopter = Adopter(env, db, journal, idx)
    yield ing
    db.close()


def _chat(cid, first, username=None):
    return Chat(id=cid, type="private", first_name=first, username=username)


def _msg(mid, c, text="hi", reply=None, from_id=None):
    kw = {}
    if reply is not None:
        kw["reply_to_message"] = Message(message_id=reply, date=datetime.now(timezone.utc), chat=c, text="old")
    return Message(message_id=mid, date=datetime.now(timezone.utc), chat=c,
                   from_user=User(id=from_id or c.id, is_bot=False, first_name="x"),
                   business_connection_id="c1", text=text, **kw)


def test_live_reply_to_old_message_adopts_chat(imported):
    ing = imported
    paths = ing.paths
    r = ing.on_message(_msg(900_001, _chat(444, "Roberto"), "re your file", reply=110))
    assert r is not None and r.contact_id == 444
    assert not (import_root(paths) / "bob").exists()
    lines = [ln for f in sorted((paths.history_dir / "444").glob("*.md"))
             for ln in parse_lines(f.read_text(encoding="utf-8"))]
    assert [ln.msg_id for ln in lines] == [110, 111, 112, 113, 900_001]
    assert lines[0].author == "Bob" and lines[-1].author == "Roberto"
    evs = [e for e in ing.journal.read_from(0) if e.contact == "444"]
    assert [e.event for e in evs] == ["contact_new", "import", "new"]
    pending = next(e for e in ing.journal.read_from(0) if e.event == "import_pending")
    assert evs[1].extra["chat"] == "bob" and evs[1].extra["pending_seq"] == pending.seq
    st = ImportState.load(paths)
    assert st.chats["bob"]["adopted_by"] == "444" and st.chats["bob"]["match"] == "id"
    assert ing.db.find_message_contact(111) == 444
    # an edit of an imported message is now a proper (edited) line
    ed = _msg(111, _chat(444, "Roberto"), "thanks!!", from_id=OWNER_ID)
    ed = ed.model_copy(update={"edit_date": datetime.now(timezone.utc)})
    ing.on_edited(ed)
    assert any(e.event == "edit" and e.msg == 111 for e in ing.journal.read_from(0))
    assert validate_kb.Validator(paths.data_dir).run() == []


def test_new_contact_name_match_and_ambiguity(imported):
    ing = imported
    notes: list[str] = []
    ing.adopter.notify = notes.append
    ing.on_message(_msg(900_010, _chat(555, "Bob")))
    st = ImportState.load(ing.paths)
    assert st.chats["bob"]["adopted_by"] == "555" and st.chats["bob"]["match"] == "name"
    # "Dave" fits two parked chats -> nothing adopted, the owner gets one hint
    ing.on_message(_msg(900_011, _chat(666, "Dave")))
    ing.on_message(_msg(900_012, _chat(666, "Dave")))
    st = ImportState.load(ing.paths)
    assert not st.chats["dave"]["adopted_by"] and not st.chats["dave-2"]["adopted_by"]
    assert len(notes) == 1 and "/link" in notes[0] and "[dave]" in notes[0]


def test_manual_link_and_unlink(imported):
    ing = imported
    paths = ing.paths
    ing.on_message(_msg(900_020, _chat(777, "Dave")))
    c = ing.db.get_contact(777)
    ev = ing.adopter.adopt("dave-2", c, "manual")
    assert ev.event == "import" and ev.extra["recent_from"] is None and ev.msg == 150
    assert resolve(parse_lines((paths.history_dir / "777" / sorted(
        p.name for p in (paths.history_dir / "777").glob("*.md"))[0]).read_text(encoding="utf-8")))[0].msg_id == 150
    key = ing.adopter.unlink(777)
    assert key == "dave-2" and (import_root(paths) / "dave-2").is_dir()
    remaining = [ln.msg_id for f in (paths.history_dir / "777").glob("*.md")
                 for ln in parse_lines(f.read_text(encoding="utf-8"))]
    assert remaining == [900_020]
    assert ing.db.find_message_contact(150) is None
    assert not ImportState.load(paths).chats["dave-2"]["adopted_by"]
    # once the agent has passed the import event, unlink is refused
    ev = ing.adopter.adopt("dave-2", c, "manual")
    paths.agent_state.write_text(json.dumps({"version": 2, "journal_seq": ev.seq, "contacts": {}}), encoding="utf-8")
    with pytest.raises(ValueError, match="already summarized"):
        ing.adopter.unlink(777)


def test_fts_indexes_parked_chats(imported):
    ing = imported
    idx = FtsIndex(ing.db.conn, ing.paths)
    idx.refresh()
    hits = idx.search("report.pdf")
    assert hits and hits[0].key == "_import/bob" and hits[0].path.startswith("history/_import/bob/")


def test_topics_period_journals_import_topics_for_linked_and_parked_chats(export, env):
    cfg = env
    rc, report = do_import(export, cfg)
    assert rc == EXIT_OK, report
    before = {p: p.read_bytes() for p in cfg.paths.history_dir.rglob("*.md")}
    seq = len(journal_events(cfg))

    # Anna's old messages (linked, contact 111) in April; nothing else in that period
    rc, report = do_import(export, cfg, topics_period=(date(2026, 4, 15), date(2026, 4, 25)))
    assert rc == EXIT_OK, report
    assert "Messages written: 0" in report
    assert "`import_topics` events (topics for 2026-04-15 .. 2026-04-25): 1" in report
    evs = [e for e in journal_events(cfg)[seq:] if e["event"] == "import_topics"]
    assert len(evs) == 1
    e = evs[0]
    assert e["contact"] == "111" and e["chat"] == "anna-work" and e["name"] == "Anna S"
    assert (e["first_msg"], e["msg"], e["messages"]) == (100, 102, 3)
    assert (e["period_from"], e["period_to"]) == ("2026-04-15", "2026-04-25")
    assert e["files"] == ["history/111/2026-04.md"] and e["file"] == "history/111/2026-04.md"
    assert {p: p.read_bytes() for p in cfg.paths.history_dir.rglob("*.md")} == before

    # parked chats (the two Daves) in September: contact "" and files under history/_import/
    seq = len(journal_events(cfg))
    rc, report = do_import(export, cfg, topics_period=(date(2026, 9, 1), date(2026, 9, 30)))
    assert rc == EXIT_OK, report
    evs = [e for e in journal_events(cfg)[seq:] if e["event"] == "import_topics"]
    assert sorted(e["chat"] for e in evs) == ["dave", "dave-2"]
    assert all(e["contact"] == "" and e["file"].startswith(f"history/_import/{e['chat']}/") for e in evs)
    assert validate_kb.Validator(cfg.paths.data_dir).run() == []


def test_topics_period_dry_run_and_bad_range(export, env):
    cfg = env
    rc, report = do_import(export, cfg, dry_run=True, topics_period=(date(2026, 9, 1), date(2026, 9, 30)))
    assert rc == EXIT_OK and "`import_topics` events (topics for 2026-09-01 .. 2026-09-30): 2" in report
    assert not cfg.paths.journal.exists() or "import_topics" not in cfg.paths.journal.read_text(encoding="utf-8")
    rc, report = do_import(export, cfg, topics_period=(date(2026, 9, 30), date(2026, 9, 1)))
    assert rc != EXIT_OK and "is after" in report


def test_validator_rejects_incomplete_import_topics(env):
    paths = env.paths
    Journal(paths.journal).append("import_topics", "", file="history/_import/bob/2026-10.md", msg=5, chat="bob")
    errs = validate_kb.Validator(paths.data_dir).run()
    assert any("import_topics needs 'file', 'msg', 'first_msg', 'period_from'" in x for x in errs)
