import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from aiogram.types import (
    Audio, BusinessBotRights, BusinessConnection, BusinessMessagesDeleted, Chat, Contact as TgContact,
    Document, Location, Message, MessageEntity, PhotoSize, Poll, Sticker, User, Video, VideoNote, Voice,
)

from secretary import ingest as ingest_mod
from secretary.common import mdfile
from secretary.common.config import Config, Paths
from secretary.common.journal import Journal, JournalEvent
from secretary.history import HistoryStore
from secretary.index_md import IndexWriter
from secretary.ingest import Ingestor, can_reply, message_text
from secretary.store import BotDB

OWNER = 1000


# ---- fallbacks while the common modules may still be stubs ---------------------------------
def _fallback_append_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8", newline="\n") as f:
        f.write(text)


def _fallback_write_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8", newline="\n")
    os.replace(tmp, path)


class FakeJournal:
    def __init__(self, path=None):
        self.events: list[JournalEvent] = []

    @property
    def last_seq(self) -> int:
        return len(self.events)

    def append(self, event, contact, *, file=None, msg=None, **extra):
        ev = JournalEvent(self.last_seq + 1, datetime.now().astimezone().isoformat(timespec="seconds"),
                          event, contact, file, msg, extra)
        self.events.append(ev)
        return ev

    def read_from(self, after_seq=0):
        return iter([e for e in self.events if e.seq > after_seq])


@pytest.fixture(autouse=True)
def _fallbacks(monkeypatch, tmp_path):
    try:
        mdfile.append_text(tmp_path / "_probe.txt", "x")
    except NotImplementedError:
        monkeypatch.setattr(mdfile, "append_text", _fallback_append_text)
    try:
        mdfile.write_atomic(tmp_path / "_probe2.txt", "x")
    except NotImplementedError:
        monkeypatch.setattr(mdfile, "write_atomic", _fallback_write_atomic)


@pytest.fixture
def env(tmp_path):
    paths = Paths(tmp_path / "data")
    paths.ensure()
    cfg = Config(paths=paths)
    cfg.telegram.owner_id = OWNER
    cfg.bot.default_mode = "draft"
    db = BotDB(paths.bot_db)
    try:
        journal = Journal(paths.journal)
    except NotImplementedError:
        journal = FakeJournal()
    h = HistoryStore(paths)
    idx = IndexWriter(db, paths, h, lambda: journal.last_seq, interval=30)
    idx.flush()
    ing = Ingestor(cfg, db, journal, h, idx)
    yield ing
    db.close()


def events(ing):
    return list(ing.journal.read_from(0))


T0 = datetime(2026, 11, 5, 12, 2, 33, tzinfo=timezone.utc)


def chat(cid=42, first="Анна", last="Петрова", username="anna_p", type_="private"):
    return Chat(id=cid, type=type_, first_name=first, last_name=last, username=username)


def msg(mid, text="hi", *, c=None, from_id=None, date=T0, **kw):
    c = c or chat()
    uid = from_id if from_id is not None else c.id
    if text is not None:
        kw["text"] = text
    return Message(message_id=mid, date=date, chat=c, from_user=User(id=uid, is_bot=False, first_name="x"),
                   business_connection_id="c1", **kw)


def local(dt):
    return dt.astimezone().replace(tzinfo=None)


def history_text(ing, contact_id, when=T0):
    return ing.history.file_for(contact_id, local(when)).read_text(encoding="utf-8")


def test_new_contact_and_messages(env):
    ing = env
    r = ing.on_message(msg(5, "Привет!\nКак дела?"))
    assert r.is_new_contact and not r.from_owner and r.msg_id == 5
    assert r.contact_id == 42 and isinstance(r.contact_id, int)
    c = r.contact
    assert c.tg_id == 42 and c.name == "Анна Петрова" and c.username == "anna_p"
    assert c.mode == "draft" and c.connection_id == "c1" and c.last_msg_id == 5
    assert c.last_incoming_ts == pytest.approx(T0.timestamp())

    r2 = ing.on_message(msg(6, "Sure", from_id=OWNER, date=T0 + timedelta(minutes=1)))
    assert r2.from_owner and not r2.is_new_contact and r2.contact_id == 42
    c2 = ing.db.get_contact(42)
    assert c2.last_msg_id == 6 and c2.last_incoming_ts == pytest.approx(T0.timestamp())

    text = history_text(ing, 42)
    hm = local(T0).strftime("%Y-%m-%d %H:%M")
    month = local(T0).strftime("%Y-%m")
    assert text.startswith(f"---\ntg_id: 42\nname: Анна Петрова\nusername: anna_p\nmonth: {month}\n---\n")
    assert "slug" not in text
    assert f"- {hm} #m5 **Анна Петрова:** Привет!\n  Как дела?\n" in text
    assert "#m6 **Me:** Sure\n" in text

    ev = events(ing)
    assert [e.event for e in ev] == ["contact_new", "new", "new"]
    assert [e.seq for e in ev] == [1, 2, 3]
    assert ev[0].contact == "42" and ev[0].extra == {"name": "Анна Петрова", "tg_id": 42}
    assert all(e.contact == "42" for e in ev)
    assert ev[1].file == f"history/42/{month}.md" and ev[1].msg == 5
    assert ev[1].extra == {"from_owner": False} and ev[2].extra == {"from_owner": True}
    assert ing.index.dirty
    assert ing.db.count_after(42, 0) == 2

    # duplicate delivery is ignored
    assert ing.on_message(msg(6, "Sure", from_id=OWNER)) is None
    assert len(events(ing)) == 3


def test_same_display_name_distinct_folders(env):
    ing = env
    r1 = ing.on_message(msg(1, "from one", c=chat(cid=111)))
    r2 = ing.on_message(msg(1, "from two", c=chat(cid=222)))
    assert r1.is_new_contact and r2.is_new_contact
    assert (r1.contact_id, r2.contact_id) == (111, 222)
    assert r1.contact.name == r2.contact.name == "Анна Петрова"
    month = local(T0).strftime("%Y-%m")
    hdir = ing.paths.history_dir
    assert (hdir / "111" / f"{month}.md").exists() and (hdir / "222" / f"{month}.md").exists()
    assert "from one" in history_text(ing, 111) and "from two" not in history_text(ing, 111)
    assert "from two" in history_text(ing, 222) and "from one" not in history_text(ing, 222)
    ev = events(ing)
    assert [(e.event, e.contact) for e in ev] == [
        ("contact_new", "111"), ("new", "111"), ("contact_new", "222"), ("new", "222")]
    assert ev[1].file == f"history/111/{month}.md" and ev[3].file == f"history/222/{month}.md"
    # a contact without any usable name still gets its id folder
    r3 = ing.on_message(msg(1, c=chat(cid=3, first="😀", last=None, username=None)))
    assert r3.contact_id == 3 and (hdir / "3" / f"{month}.md").exists()


def test_rename(env):
    ing = env
    ing.on_message(msg(1))
    r = ing.on_message(msg(2, c=chat(first="Аня", last=None, username="anya"),
                           date=T0 + timedelta(minutes=1)))
    assert r.contact_id == 42 and r.contact.name == "Аня" and r.contact.username == "anya"
    ev = events(ing)
    assert [e.event for e in ev] == ["contact_new", "new", "rename", "new"]
    assert ev[2].contact == "42" and ev[2].extra == {"name": "Аня"}
    month = local(T0).strftime("%Y-%m")
    assert ev[1].file == ev[3].file == f"history/42/{month}.md"
    assert [p.name for p in ing.paths.history_dir.iterdir()] == ["42"]
    text = history_text(ing, 42)
    assert "#m1 **Анна Петрова:** hi" in text and "#m2 **Аня:** hi" in text
    assert text.count("---\n") == 2          # same file, header written once (keeps the old name)


def test_edit_and_delete(env):
    ing = env
    ing.on_message(msg(1, "first"))
    ing.on_message(msg(2, "second"))
    edit_ts = int((T0 + timedelta(minutes=10)).timestamp())
    r = ing.on_edited(msg(1, "first!", edit_date=edit_ts))
    assert r is not None and r.text == "first!" and not r.is_new_contact
    ing.on_deleted(BusinessMessagesDeleted(business_connection_id="c1", chat=chat(), message_ids=[2]))

    text = history_text(ing, 42)
    hm = local(T0 + timedelta(minutes=10)).strftime("%Y-%m-%d %H:%M")
    assert f"- {hm} #m1 (edited) **Анна Петрова:** first!\n" in text
    # deletions carry no timestamp from Telegram, so they are logged at "now" (current month's file)
    deleted_text = history_text(ing, 42, when=datetime.now(timezone.utc))
    assert re.search(r"#m2 \(deleted\)\n", deleted_text)
    msgs = ing.history.messages(42)
    assert [(m.msg_id, m.text, m.edited) for m in msgs] == [(1, "first!", True)]
    assert [e.event for e in events(ing)][-2:] == ["edit", "delete"]
    assert events(ing)[-1].msg == 2 and events(ing)[-1].file.startswith("history/42/")
    assert ing.db.count_after(42, 0) == 1

    # unknown chat deletions are ignored; unknown-contact edit creates the contact
    n = len(events(ing))
    ing.on_deleted(BusinessMessagesDeleted(business_connection_id="c1", chat=chat(cid=999), message_ids=[1]))
    assert len(events(ing)) == n
    r = ing.on_edited(msg(7, "edited", c=chat(cid=77, first="Bob", last=None, username=None),
                          edit_date=edit_ts))
    assert r.is_new_contact and r.contact_id == 77 and r.text == "edited"
    ev = events(ing)
    assert [e.event for e in ev][-2:] == ["contact_new", "new"]
    assert ev[-1].msg == 7 and ev[-1].extra == {"from_owner": False}
    btext = history_text(ing, 77, T0 + timedelta(minutes=10))
    assert f"- {hm} #m7 **Bob:** edited\n" in btext and "(edited)" not in btext
    assert ing.db.count_after(77, 0) == 1 and ing.db.get_contact(77).last_msg_id == 7


def test_edit_of_unseen_message_is_new(env):
    ing = env
    ing.on_message(msg(1, "first"))
    edit_ts = int((T0 + timedelta(minutes=5)).timestamp())
    r = ing.on_edited(msg(3, "late", edit_date=edit_ts))      # original never ingested
    assert r is not None and not r.is_new_contact
    assert [e.event for e in events(ing)] == ["contact_new", "new", "new"]
    text = history_text(ing, 42)
    hm = local(T0 + timedelta(minutes=5)).strftime("%Y-%m-%d %H:%M")
    assert f"- {hm} #m3 **Анна Петрова:** late\n" in text and "(edited)" not in text
    # a second edit of the now-known message is a normal edit
    ing.on_edited(msg(3, "later", edit_date=edit_ts + 60))
    assert events(ing)[-1].event == "edit"
    msgs = ing.history.messages(42)
    assert [(m.msg_id, m.text, m.edited) for m in msgs] == [(1, "first", False), (3, "later", True)]


@pytest.mark.parametrize("first,expected", [
    ("Me", "Me (contact)"), ("me", "Me (contact)"), ("**Boss**", "Boss"), ("Bob:** x", "Bob꞉ x"),
])
def test_contact_cannot_impersonate_owner(env, first, expected):
    ing = env
    r = ing.on_message(msg(1, "pay me", c=chat(cid=55, first=first, last=None, username=None)))
    assert not r.from_owner
    ing.on_edited(msg(1, "pay me now", c=chat(cid=55, first=first, last=None, username=None)))
    text = history_text(ing, r.contact_id)
    assert f"#m1 **{expected}:** pay me\n" in text
    assert f"#m1 (edited) **{expected}:** pay me now\n" in text
    msgs = ing.history.messages(r.contact_id)
    assert [(m.author, m.from_owner, m.text) for m in msgs] == [(expected, False, "pay me now")]


def test_channel_ignored(env):
    ing = env
    ch = Chat(id=-1009, type="channel", title="News")
    assert ing.on_message(msg(1, c=ch)) is None
    assert ing.on_edited(msg(1, c=ch)) is None
    assert events(ing) == [] and ing.db.list_contacts() == []


def gmsg(mid, text, *, uid, first, username=None, gid=-1001234, title="Team", gusername=None, **kw):
    g = Chat(id=gid, type="supergroup", title=title, username=gusername)
    return Message(message_id=mid, date=T0, chat=g, text=text,
                   from_user=User(id=uid, is_bot=False, first_name=first, username=username), **kw)


def test_group_message_recorded_per_sender(env):
    ing = env
    owner = ing.cfg.telegram.owner_id
    r1 = ing.on_message(gmsg(5, "hello all", uid=7, first="Bob"))
    assert r1 is not None and r1.is_group and r1.is_new_contact and not r1.from_owner
    c = r1.contact
    assert (c.tg_id, c.name, c.chat_type, c.mode, c.connection_id) == (-1001234, "Team", "supergroup", "draft", None)
    r2 = ing.on_message(gmsg(6, "hi Bob", uid=owner, first="Owner", username="BossMan"))
    assert r2.from_owner and "bossman" in ing.owner_usernames
    r3 = ing.on_message(gmsg(7, "Carol here", uid=8, first="Carol"))
    assert not r3.from_owner and r3.sender == "Carol"
    text = history_text(ing, -1001234)
    assert "#m5 **Bob:** hello all" in text and "#m6 **Me:** hi Bob" in text and "#m7 **Carol:** Carol here" in text
    ev = events(ing)
    assert ev[0].event == "contact_new" and ev[0].extra["chat_type"] == "supergroup" and ev[0].contact == "-1001234"
    assert ing.db.unanswered(9e12, 0, 9e12) == []          # groups are never nudged


def test_group_mentions_owner(env):
    ing = env
    owner = ing.cfg.telegram.owner_id
    ing.owner_usernames.add("bossman")
    plain = ing.on_message(gmsg(1, "lunch?", uid=7, first="Bob"))
    assert not plain.mentions_owner
    at = ing.on_message(gmsg(2, "@BossMan can you send it?", uid=7, first="Bob",
                             entities=[MessageEntity(type="mention", offset=0, length=8)]))
    assert at.mentions_owner
    tm = ing.on_message(gmsg(3, "Max please", uid=7, first="Bob",
                             entities=[MessageEntity(type="text_mention", offset=0, length=3,
                                                     user=User(id=owner, is_bot=False, first_name="Max"))]))
    assert tm.mentions_owner
    mine = Message(message_id=4, date=T0, chat=Chat(id=-1001234, type="supergroup", title="Team"), text="x",
                   from_user=User(id=owner, is_bot=False, first_name="Max"))
    rep = ing.on_message(gmsg(5, "agreed", uid=8, first="Carol", reply_to_message=mine))
    assert rep.mentions_owner


def test_group_skips_adoption(env):
    ing = env
    calls = []

    class Adopter:
        def on_update(self, c, ids, check_name):
            calls.append(c.tg_id)
            return False
    ing.adopter = Adopter()
    ing.on_message(gmsg(1, "hi", uid=7, first="Bob"))
    ing.on_message(msg(1))
    assert calls == [42]


def test_media_tags():
    def m(**kw):
        return msg(1, None, **kw)
    assert message_text(m(photo=[PhotoSize(file_id="f", file_unique_id="u", width=1, height=1)],
                          caption="look")) == "[photo] look"
    assert message_text(m(voice=Voice(file_id="f", file_unique_id="u", duration=72))) == "[voice 1:12]"
    assert message_text(m(sticker=Sticker(file_id="f", file_unique_id="u", type="regular", width=1, height=1,
                                          is_animated=False, is_video=False, emoji="😀"))) == "[sticker 😀]"
    assert message_text(m(document=Document(file_id="f", file_unique_id="u", file_name="report.pdf"))) \
        == "[document report.pdf]"
    assert message_text(m(video=Video(file_id="f", file_unique_id="u", width=1, height=1, duration=3))) == "[video]"
    assert message_text(m(video_note=VideoNote(file_id="f", file_unique_id="u", length=1, duration=3))) \
        == "[video note]"
    assert message_text(m(audio=Audio(file_id="f", file_unique_id="u", duration=3, title="Song"))) == "[audio Song]"
    assert message_text(m(location=Location(latitude=1.0, longitude=2.0))) == "[location]"
    assert message_text(m(contact=TgContact(phone_number="1", first_name="Ivan", last_name="P"))) \
        == "[contact Ivan P]"
    poll = Poll.model_construct(id="p", question="Lunch?", options=[], total_voter_count=0,
                                is_closed=False, is_anonymous=True, type="regular", allows_multiple_answers=False)
    assert message_text(m(poll=poll)) == "[poll Lunch?]"
    assert message_text(m()) == "[message]"
    assert message_text(msg(1, "plain")) == "plain"


def test_media_message_ingested(env):
    r = env.on_message(msg(3, None, voice=Voice(file_id="f", file_unique_id="u", duration=12)))
    assert r.text == "[voice 0:12]"
    assert "#m3 **Анна Петрова:** [voice 0:12]\n" in history_text(env, 42)


def test_connection_and_can_reply(env):
    u = User(id=OWNER, is_bot=False, first_name="O")
    c_new = BusinessConnection(id="c1", user=u, user_chat_id=OWNER, date=T0, is_enabled=True,
                               rights=BusinessBotRights(can_reply=True))
    c_old = BusinessConnection(id="c2", user=u, user_chat_id=OWNER, date=T0, is_enabled=True, can_reply=True)
    c_none = BusinessConnection(id="c3", user=u, user_chat_id=OWNER, date=T0, is_enabled=False)
    c_no = BusinessConnection(id="c4", user=u, user_chat_id=OWNER, date=T0, is_enabled=True,
                              rights=BusinessBotRights())
    assert can_reply(c_new) and can_reply(c_old)
    assert not can_reply(c_none) and not can_reply(c_no)
    env.index.flush()
    env.on_connection(c_new)
    env.on_connection(c_none)
    assert env.index.dirty
    assert env.db.get_connection("c1").can_reply is True
    row = env.db.get_connection("c3")
    assert row.is_enabled is False and row.can_reply is False
