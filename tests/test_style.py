from datetime import datetime, timedelta

import pytest

from secretary.common.config import BotCfg, Paths
from secretary.context import ContextPacker
from secretary.feedback import FeedbackLog
from secretary.history import HistoryLine, HistoryStore
from secretary.store import BotDB
from secretary.style import StyleExamples, is_private, main, script_of, strip_media

ANNA, BOB, CAROL = 42, 43, 44
T0 = datetime(2026, 11, 20, 10, 0)


@pytest.fixture
def env(tmp_path):
    paths = Paths(tmp_path / "data")
    paths.ensure()
    db = BotDB(paths.bot_db)
    hist = HistoryStore(paths)
    fb = FeedbackLog(paths.feedback)
    for cid, name in ((ANNA, "Anna"), (BOB, "Bob"), (CAROL, "Carol")):
        db.insert_contact(cid, name, None, "draft", "c1")
    yield paths, db, hist, fb
    db.close()


def put(env, cid, msgs, name="X"):
    """msgs: (msg_id, from_owner, text); one minute apart."""
    _, db, hist, _ = env
    for i, (mid, owner, text) in enumerate(msgs):
        ts = T0 + timedelta(minutes=mid)
        hist.append(cid, HistoryLine(ts, mid, "new", "Me" if owner else name, text, owner),
                    name=name, username=None)
        db.record_message(cid, mid, ts.timestamp(), owner)


def style(env, **kw):
    _, db, hist, fb = env
    return StyleExamples(BotCfg(**kw), hist, db, fb)


def test_helpers():
    assert script_of("Привет, как дела?") == "cyr" and script_of("Hi there") == "lat" and script_of("ок") is None
    assert strip_media("[photo] look") == "look" and strip_media("[sticker 😀]") == "" and strip_media("hey") == "hey"
    assert is_private("call me at 5") and is_private("see https://x.y") and is_private("ask @bob")
    assert is_private("mail a@b.c") and not is_private("sure, sounds good")


def test_contact_examples_skip_tail_bot_and_sent_drafts(env):
    _, db, hist, _ = env
    put(env, ANNA, [(1, True, "ага, давай"), (2, False, "ok?"), (3, True, "Bot wording here"),
                    (4, True, "Sent draft text"), (5, True, "[sticker 😀]"), (6, True, "[photo] глянь"),
                    (7, True, "в tail уже")])
    db.mark_by_bot(ANNA, 3)
    d = db.create_draft(ANNA, ANNA, "c1", 2, status="pending", text="Sent draft text")
    db.update_draft(d.id, status="sent")
    tail = hist.messages(ANNA)[-1:]
    block = style(env, style_global=False).for_reply(ANNA, tail, "")
    assert block.examples == ["глянь", "ага, давай"]
    assert block.global_examples == [] and block.global_corrections == []


def test_global_examples_privacy_script_and_groups(env):
    _, db, _, fb = env
    put(env, BOB, [(1, True, "норм, го"), (2, True, "встреча в 15:00"), (3, True, "see https://x"),
                   (4, True, "ну такое"), (5, True, "давай завтра обсудим"), (6, True, "Sounds good!")])
    put(env, CAROL, [(7, True, "x" * 200), (8, True, "ахах ок")])
    db.insert_contact(-100, "Group", None, "draft", "c1")
    put(env, -100, [(9, True, "в группе пишу")])
    block = style(env, style_examples_global=10).for_reply(ANNA, [], "Привет! Как дела?")
    # newest first, at most 2 per chat, no digits/links, Cyrillic only, no groups, no long text
    assert block.global_examples == ["ахах ок", "давай завтра обсудим", "ну такое"]
    assert style(env, style_global=False).for_reply(ANNA, [], "Привет").global_examples == []
    # corrections: this chat first, then other chats' shareable ones
    fb.add(BOB, 1, "edited", "Конечно, буду рад обсудить это завтра!", "ок, давай")
    fb.add(BOB, 2, "edited", "Встречаемся в 15:00 у офиса.", "ок в 15")
    fb.add(ANNA, 3, "manual", "Спасибо большое за информацию!", "спс")
    b = style(env, style_corrections=3).for_reply(ANNA, [], "Привет")
    assert [c.draft_id for c in b.corrections] == [3]
    assert [c.draft_id for c in b.global_corrections] == [1]


def test_drop_order(env):
    put(env, ANNA, [(1, True, "мой стиль")])
    put(env, BOB, [(2, True, "чужой стиль")])
    env[3].add(ANNA, 1, "manual", "Добрый день, конечно", "ок")
    b = style(env).for_reply(ANNA, [], "Привет")
    assert b.drop_one() == "global_examples" and b.drop_one() == "examples"
    assert b.drop_one() == "corrections" and b.empty() and b.drop_one() is None


def test_reply_prompt_includes_style_and_budget_drops_it(env):
    paths, db, hist, fb = env
    put(env, ANNA, [(1, True, "ага, давай"), (2, False, "Привет! Встретимся завтра?")], name="Anna")
    put(env, BOB, [(3, True, "норм, го")])
    fb.add(ANNA, 1, "edited", "Здравствуйте! Да, конечно, давайте встретимся.", "да, го")
    cfg = BotCfg(tail_cap=1, tail_fallback=1)
    p = ContextPacker(cfg, paths, hist, None, StyleExamples(cfg, hist, db, fb)).build_reply(ANNA, "Anna")
    system = p.messages[0]["content"]
    assert "How I actually write in this chat" in system and "- ага, давай" in system
    assert "How I write in other chats" in system and "- норм, го" in system
    assert "Draft: Здравствуйте!" in system and "I sent: да, го" in system
    assert "example messages" in p.messages[-1]["content"]
    assert p.debug["style"] == {"examples": 1, "corrections": 1, "global_examples": 1, "global_corrections": 0}
    # a tight budget drops style items before the tail
    tight = BotCfg(tail_cap=1, tail_fallback=1, context_budget_tokens=200)
    p2 = ContextPacker(tight, paths, hist, None, StyleExamples(tight, hist, db, fb)).build_reply(ANNA, "Anna")
    assert sum(p2.debug["style"].values()) < 3          # capped up front and/or dropped when over budget
    assert "Встретимся завтра" in "".join(m["content"] for m in p2.messages)
    # no style object / nothing learned -> prompt unchanged
    plain = ContextPacker(cfg, paths, hist, None).build_reply(ANNA, "Anna")
    assert "How I actually write" not in plain.messages[0]["content"] and plain.debug["style"] == {}


def test_style_failure_never_breaks_reply(env):
    paths, db, hist, fb = env
    put(env, ANNA, [(1, False, "hi")], name="Anna")

    class Boom:
        def for_reply(self, *a):
            raise RuntimeError("x")

    p = ContextPacker(BotCfg(), paths, hist, None, Boom()).build_reply(ANNA, "Anna")
    assert p.messages[-1]["role"] == "user"


def test_cli(env, tmp_path, capsys):
    paths, *_ = env
    put(env, ANNA, [(1, True, "ага, давай"), (2, False, "Привет")], name="Anna")
    cfg = tmp_path / "config.toml"
    cfg.write_text(f'[bot]\ntail_cap = 1\ntail_fallback = 1\n[paths]\ndata_dir = "{paths.data_dir.as_posix()}"\n', encoding="utf-8")
    env[1].close()
    assert main(["-c", str(cfg), "--contact", str(ANNA)]) == 0
    assert "ага, давай" in capsys.readouterr().out
