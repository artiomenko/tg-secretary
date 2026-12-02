"""Group chats (CONTRACT §12): recording, the 'addressed to the owner?' decision, copy-only drafts
with Copy / Open buttons, and the bot joining / leaving groups."""
from datetime import datetime, timezone
from types import SimpleNamespace
from urllib.parse import unquote

from aiogram.types import (Chat, ChatMemberLeft, ChatMemberMember, ChatMemberUpdated, Message, MessageEntity,
                           User)

from secretary import groups
from secretary.drafts import COPY_TEXT_MAX, group_keyboard, group_link
from secretary.store import Contact, Draft
from test_drafts import OWNER, env, settle, until  # noqa: F401

GID = -1001234567

class GroupPacker:
    def __init__(self):
        self.replies, self.classify = [], []

    def build_reply(self, contact_id, contact_name, *, instruction=None, group=False, target=None):
        self.replies.append((contact_id, group, target))
        return SimpleNamespace(messages=[{"role": "user", "content": "x"}], tokens=1, debug={})

    def build_group_classify(self, contact_id, name, after, handles):
        self.classify.append((contact_id, after, list(handles)))
        return SimpleNamespace(messages=[{"role": "user", "content": "x"}], tokens=1, debug={})


class GroupLLM:
    """chat_json answers `ids` (a list) or, with ids="all", every message after the classifier's cursor."""

    def __init__(self, packer, ids="all"):
        self.packer, self.ids = packer, ids
        self.chat_calls = self.json_calls = 0

    async def chat(self, messages, **kw):
        self.chat_calls += 1
        return f"Reply number {self.chat_calls}, I will check it tonight."

    async def chat_json(self, messages, **kw):
        self.json_calls += 1
        if self.ids == "all":
            after = self.packer.classify[-1][1]
            return {"addressed_ids": list(range(after + 1, after + 50)), "reason": "test"}
        return {"addressed_ids": list(self.ids), "reason": "test"}


def setup(e, ids="all"):
    e.app.packer = GroupPacker()
    e.app.llm = GroupLLM(e.app.packer, ids)
    return e


_mid = [100]


def gmsg(text, *, uid=7, first="Bob", username=None, gusername=None, **kw):
    _mid[0] += 1
    g = Chat(id=GID, type="supergroup", title="Team", username=gusername)
    return Message(message_id=_mid[0], date=datetime.now(timezone.utc), chat=g, text=text,
                   from_user=User(id=uid, is_bot=False, first_name=first, username=username), **kw)


async def say(e, text, **kw):
    m = gmsg(text, **kw)
    await groups.handle_group_message(e.app, m)
    return m


def buttons(sent):
    return [b for row in sent["reply_markup"].inline_keyboard for b in row]


def mention(text="@boss"):
    return [MessageEntity(type="mention", offset=0, length=len(text))]


def dms(e):
    return [s for s in e.bot.to_owner() if s.get("reply_markup") is not None]


async def test_mention_drafts_without_classifier_and_never_posts(env):
    e = setup(env)
    e.app.ingestor.owner_usernames.add("boss")
    m = await say(e, "@boss can you send the file?", entities=mention())
    await settle(e)
    assert e.app.llm.json_calls == 0                           # the mention covers the whole batch
    assert e.app.packer.replies == [(GID, True, "Bob: @boss can you send the file?")]
    [d] = e.db.open_drafts(GID)
    assert d.status == "pending" and d.copy_only and d.connection_id == "" and d.source_msg_id == m.message_id
    [dm] = e.bot.to_owner()
    assert dm["text"].startswith("👥 Team — Bob: @boss can you send the file?")
    assert "Copy this and send it in the group yourself" in dm["text"]
    assert [b.text for b in buttons(dm)] == ["📋 Copy", "↗ Open", "🔄 Regen", "✔ Done"]
    assert buttons(dm)[0].copy_text.text == "Reply number 1, I will check it tonight."
    assert buttons(dm)[1].url == f"https://t.me/c/1234567/{m.message_id}"
    assert [s for s in e.bot.sent if s["chat_id"] == GID] == []
    assert await e.dm._send_to_contact(d, "x") == "group drafts are copy-only"


async def test_classifier_decides(env):
    e = setup(env, ids=[])
    await say(e, "anyone up for lunch?")
    await settle(e)
    assert e.app.llm.json_calls == 1 and e.app.llm.chat_calls == 0 and e.db.open_drafts(GID) == []
    m = await say(e, "Max, did you book the room?")
    e.app.llm.ids = [m.message_id, 1]                          # ids outside the batch are ignored
    await settle(e)
    assert e.app.packer.classify[-1][1] == m.message_id - 1      # only the new message is NEW
    [d] = e.db.open_drafts(GID)
    assert d.source_msg_id == m.message_id


async def test_one_draft_per_person_in_a_batch(env):
    """The reported case: Viktoria @mentions the owner, then Maria and Vika reply in one batch."""
    e = setup(env)
    e.app.cfg.bot.debounce_seconds = 0.05
    e.app.ingestor.owner_usernames.add("boss")
    mine = await say(e, "who got the parcels?", uid=OWNER, first="Max")
    v = await say(e, "@boss did you pay the invoice?", uid=11, first="Viktoria", entities=mention())
    await settle(e)
    [dv] = e.db.open_drafts(GID)
    assert dv.source_msg_id == v.message_id
    m1 = await say(e, "the neighbour says a courier came", uid=12, first="Maria", reply_to_message=mine)
    k = await say(e, "and check your work account", uid=13, first="Vika", reply_to_message=mine)
    m2 = await say(e, "on my way home, will write", uid=12, first="Maria")
    await settle(e)
    open_ = {d.source_msg_id: d for d in e.db.open_drafts(GID)}
    assert set(open_) == {v.message_id, m2.message_id, k.message_id}     # Viktoria's draft survives
    assert e.db.get_draft(dv.id).status == "pending"
    targets = [t for _, _, t in e.app.packer.replies]
    assert targets == ["Viktoria: @boss did you pay the invoice?", "Vika: and check your work account",
                       "Maria: on my way home, will write"]
    heads = sorted(s["text"].split("\n")[0] for s in dms(e))
    assert heads == ["👥 Team — Maria: on my way home, will write",
                     "👥 Team — Vika: and check your work account",
                     "👥 Team — Viktoria: @boss did you pay the invoice?"]
    assert m1.message_id not in open_


async def test_same_person_again_supersedes_only_theirs(env):
    e = setup(env)
    await say(e, "Max, are you coming?", uid=11, first="Ann")
    await settle(e)
    b = await say(e, "Max, the room is 4B", uid=12, first="Ben")
    await settle(e)
    a2 = await say(e, "Max??", uid=11, first="Ann")
    await settle(e)
    assert {d.source_msg_id for d in e.db.open_drafts(GID)} == {b.message_id, a2.message_id}
    closed = [x for x in e.bot.edits if "superseded" in x["text"]]
    assert len(closed) == 1 and closed[0]["text"].startswith("👥 Team — Ann: Max, are you coming?")


async def test_classify_off_drafts_only_on_mentions(env):
    e = setup(env)
    e.app.cfg.bot.group_classify = False
    await say(e, "Max, did you book the room?")
    await settle(e)
    assert e.app.llm.json_calls == 0 and e.db.open_drafts(GID) == []


async def test_owner_answer_closes_only_the_matching_draft(env):
    e = setup(env)
    e.app.cfg.bot.debounce_seconds = 0.05
    a = await say(e, "Max, are you coming?", uid=11, first="Ann")
    b = await say(e, "Max, which room?", uid=12, first="Ben")
    await settle(e)
    drafts = {d.source_msg_id: d for d in e.db.open_drafts(GID)}
    da, db_ = drafts[a.message_id], drafts[b.message_id]
    await say(e, "unrelated news for everyone", uid=OWNER, first="Max")
    assert len(e.db.open_drafts(GID)) == 2                     # neither answered
    await say(e, "yes, on my way", uid=OWNER, first="Max", reply_to_message=a)
    assert e.db.get_draft(da.id).status == "cancelled" and e.db.get_draft(db_.id).status == "pending"
    await say(e, db_.text.lower() + " ", uid=OWNER, first="Max")       # pasted the draft
    assert e.db.open_drafts(GID) == []
    assert any("answered in the group" in x["text"] for x in e.bot.edits)


async def test_ignore_mode_records_but_never_drafts(env):
    e = setup(env, ids=[])
    await say(e, "first")
    await settle(e)
    e.db.update_contact(GID, mode="ignore")
    calls = e.app.llm.json_calls
    await say(e, "Max?")
    await settle(e)
    assert e.app.llm.json_calls == calls and e.db.open_drafts(GID) == []
    assert "Max?" in "".join(m.text for m in e.app.history.last(GID, 5))


def _contact(tg_id=GID, username=None):
    return Contact(tg_id=tg_id, name="Team", username=username, mode="draft", connection_id=None, last_msg_id=0,
                   last_msg_ts=0, last_incoming_ts=0, created=0, chat_type="supergroup")


def _draft(src=55):
    return Draft(id=3, contact_id=GID, chat_id=GID, connection_id="", source_msg_id=src, text="", status="pending",
                 owner_msg_id=None, created=0, updated=0, copy_only=True)


def test_group_links():
    assert group_link(_contact(), 55) == "https://t.me/c/1234567/55"
    url = group_link(_contact(username="team_chat"), 55, "Привет, ок 👍 & да?")
    assert url.startswith("https://t.me/team_chat?text=") and unquote(url.split("=", 1)[1]) == "Привет, ок 👍 & да?"
    assert group_link(_contact(username="team_chat"), 55, "x" * 3000) == "https://t.me/team_chat/55"
    assert group_link(_contact(tg_id=-4242), 55) is None             # basic group: no link


def test_long_draft_has_no_copy_button():
    kb = group_keyboard(_draft(), _contact(tg_id=-4242), "x" * (COPY_TEXT_MAX + 1))
    assert [b.text for row in kb.inline_keyboard for b in row] == ["🔄 Regen", "✔ Done"]


class MemberBot:
    def __init__(self, can_read=True):
        self.left, self.sent = [], []
        self._me = SimpleNamespace(id=777, username="secbot", can_read_all_group_messages=can_read)

    async def me(self):
        return self._me

    async def leave_chat(self, chat_id):
        self.left.append(chat_id)

    async def send_message(self, chat_id, text, **kw):
        self.sent.append(text)


def _member_update(from_id, joined=True):
    me = User(id=777, is_bot=True, first_name="secbot")
    left, member = ChatMemberLeft(user=me), ChatMemberMember(user=me)
    return ChatMemberUpdated(chat=Chat(id=GID, type="supergroup", title="Team"),
                             from_user=User(id=from_id, is_bot=False, first_name="Someone"),
                             date=datetime.now(timezone.utc),
                             old_chat_member=left if joined else member, new_chat_member=member if joined else left)


async def test_added_by_stranger_leaves(env):
    bot = MemberBot()
    env.app.owner_chat.bot = bot           # owner DMs go through OwnerChat
    await groups.on_my_chat_member(env.app, bot, _member_update(5555))
    assert bot.left == [GID] and env.db.get_contact(GID) is None
    assert "Only you can add me" in bot.sent[0]


async def test_added_by_owner_and_removed(env):
    bot = MemberBot(can_read=False)
    env.app.owner_chat.bot = bot           # owner DMs go through OwnerChat
    await groups.on_my_chat_member(env.app, bot, _member_update(OWNER))
    c = env.db.get_contact(GID)
    assert c is not None and c.is_group and c.mode == "draft" and bot.left == []
    assert "Watching the group" in bot.sent[0] and "privacy mode" in bot.sent[0]
    await groups.on_my_chat_member(env.app, bot, _member_update(OWNER, joined=False))
    assert env.db.get_contact(GID).mode == "ignore"
    assert "groups: 1" in __import__("secretary.owner", fromlist=["format_status"]).format_status(env.app)


def test_group_cards_and_ids_accepted(tmp_path):
    import sys
    from secretary import kb
    from secretary.common.config import Paths
    sys.path.insert(0, "scripts")
    import kb_pass
    import validate_kb
    paths = Paths(tmp_path)
    paths.ensure()
    for stem in ("42", "-1001234567", "-0", "007", "x"):
        (paths.contacts_dir / f"{stem}.md").write_text("---\n---\n", encoding="utf-8")
    assert kb.list_cards(paths) == [-1001234567, 42]
    assert validate_kb.CONTACT_ID_RE.match("-1001234567") and not validate_kb.CONTACT_ID_RE.match("-0")
    assert kb_pass.ID_PREFIX_RE.match("-1001234567 (Team)").group(1) == "-1001234567"


async def test_real_prompts_name_the_target(env):
    from secretary.context import ContextPacker
    e = setup(env, ids=[])
    a = await say(e, "Max, did you pay the invoice?", uid=11, first="Viktoria")
    await say(e, "lunch anyone?", uid=12, first="Maria")
    await settle(e)
    packer = ContextPacker(e.app.cfg.bot, e.app.cfg.paths, e.app.history, None)
    reply = packer.build_reply(GID, "Team", group=True, target="Viktoria: Max, did you pay the invoice?")
    final = reply.messages[-1]["content"]
    assert "Viktoria: Max, did you pay the invoice?" in final and "answer only it" in final
    assert any("Maria: lunch anyone?" in m["content"] for m in reply.messages[2:-1])
    cls = packer.build_group_classify(GID, "Team", a.message_id - 1, ["boss"])
    assert "addressed_ids" in cls.messages[0]["content"] and "@boss" in cls.messages[0]["content"]
    assert f"NEW #{a.message_id}" in cls.messages[1]["content"]
