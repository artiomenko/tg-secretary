import shutil
from datetime import datetime
from pathlib import Path

import pytest

from secretary.common.config import BotCfg, Paths
from secretary.context import ContextPacker, estimate_tokens, strip_stamps
from secretary.fts import FtsIndex
from secretary.history import HistoryLine, HistoryStore
from secretary.store import BotDB

EXAMPLE = Path(__file__).resolve().parents[1] / "agent" / "examples" / "after"
NAME = "Марина Белова"
JAMES, MARINA, EVE = 482910377, 731004582, 555000111


@pytest.fixture
def env(tmp_path):
    d = tmp_path / "data"
    shutil.copytree(EXAMPLE, d)
    paths = Paths(d)
    hist = HistoryStore(paths)
    msgs = [
        (5130, (10, 0), False, "Добрый день! Справку из клиники получили?"),
        (5131, (10, 5), True, "Ещё нет, клиника обещала завтра."),
        (5132, (10, 7), False, "Хорошо. И уточните, пожалуйста: вычет за лечение — это ваши расходы или супруги?"),
    ]
    for mid, (h, m), owner, text in msgs:
        hist.append(MARINA, HistoryLine(datetime(2026, 11, 6, h, m), mid, "new",
                                                 "Me" if owner else NAME, text, owner),
                    tg_id=731004582, name=NAME, username="marina_buh")
    db = BotDB(":memory:")
    fts = FtsIndex(db.conn, paths)
    fts.refresh()
    yield paths, hist, fts
    db.close()


def packer(env, budget=3000, **kw):
    paths, hist, fts = env
    return ContextPacker(BotCfg(context_budget_tokens=budget, **kw), paths, hist, fts)


def test_estimate_tokens():
    assert estimate_tokens("") == 0
    assert estimate_tokens("abcd") == 1
    assert estimate_tokens("abcde") == 2


def test_reply_shape(env):
    p = packer(env, language_hint="Russian").build_reply(MARINA, NAME, instruction="be formal")
    msgs = p.messages
    assert msgs[0]["role"] == "system" and "secretary" in msgs[0]["content"]
    assert "Alexei Morozov" in msgs[0]["content"] and "Language hint: Russian" in msgs[0]["content"]
    assert msgs[1]["role"] == "system" and msgs[1]["content"].startswith(f"Context about {NAME}")
    assert "Tax return 2025" in msgs[1]["content"]           # linked topic
    assert msgs[-1]["role"] == "user" and NAME in msgs[-1]["content"]
    assert "be formal" in msgs[-1]["content"]
    tail = msgs[2:-1]
    assert [m["role"] for m in tail] == ["user", "assistant", "user"]
    # tail starts after summarized_through (5129): nothing from 5129 or older
    joined = "\n".join(m["content"] for m in tail)
    assert "Подам сам" not in joined and "[2026-11-06 10:00]" in joined and "[10:05]" in joined
    assert p.debug["tail_count"] == 3 and p.debug["summarized_through"] == 5129
    assert p.tokens <= 3000
    assert p.tokens == sum(estimate_tokens(m["content"]) + 4 for m in msgs)


def test_reply_includes_fts_hits(env):
    p = packer(env, budget=6000).build_reply(MARINA, NAME)
    assert p.debug["fts_hits"], p.debug
    assert "Search results" in p.messages[1]["content"]


def test_budget_drop_order(env):
    full = packer(env, budget=6000).build_reply(MARINA, NAME)
    assert full.debug["fts_hits"] and not full.debug["dropped"]
    # A budget that just loses the FTS block: topics survive
    no_fts = full.tokens - full.debug["fts"] - 20
    p = packer(env, budget=no_fts).build_reply(MARINA, NAME)
    assert p.tokens <= no_fts
    assert any(d.startswith("fts:") for d in p.debug["dropped"])
    assert not any(d.startswith("topic:") for d in p.debug["dropped"])
    assert "Tax return 2025" in p.messages[1]["content"]
    # Smaller: topics go too, before the card is trimmed
    # (the owner block shrinks with the budget too, so leave a margin below "minus the topics")
    p2 = packer(env, budget=no_fts - full.debug["topics"] - 60).build_reply(MARINA, NAME)
    dropped = p2.debug["dropped"]
    assert "topic:tax-return-2025" in dropped
    assert dropped.index("topic:tax-return-2025") > max(i for i, d in enumerate(dropped) if d.startswith("fts:"))


def test_small_budget_keeps_newest_incoming(env):
    p = packer(env, budget=400).build_reply(MARINA, NAME)
    assert p.tokens <= 400, p.debug
    assert p.messages[-1]["role"] == "user"
    assert "супруги" in "\n".join(m["content"] for m in p.messages[2:-1])
    assert not p.debug["fts_hits"]


def test_tail_ending_with_owner_and_no_card(env):
    paths, hist, fts = env
    hist.append(MARINA, HistoryLine(datetime(2026, 11, 6, 10, 9), 5133, "new", "Me",
                                             "Мои расходы.", True),
                tg_id=731004582, name=NAME, username="marina_buh")
    p = packer(env).build_reply(MARINA, NAME)
    assert p.messages[-2]["role"] == "assistant" and p.messages[-1]["role"] == "user"
    assert "already mine" in p.messages[-1]["content"]
    p = packer(env).build_reply(999, "Nobody")
    assert "No knowledge-base card" in p.messages[1]["content"] and p.messages[-1]["role"] == "user"


def test_without_fts(env):
    paths, hist, _ = env
    p = ContextPacker(BotCfg(), paths, hist, None).build_reply(MARINA, NAME)
    assert p.messages[-1]["role"] == "user" and not p.debug["fts_hits"]


def test_brief(env):
    p = packer(env).build_brief(MARINA, NAME)
    assert p.messages[-1]["role"] == "user"
    last = p.messages[-1]["content"]
    assert "exactly 5" in last and all(k in last for k in ("Who", "State", "Open", "Last", "Next"))
    assert "Recent" in p.messages[1]["content"] and "супруги" in p.messages[1]["content"]
    assert p.tokens <= 3000
    small = packer(env, budget=500).build_brief(MARINA, NAME)
    assert small.tokens <= 500 or small.debug["dropped"]


def test_qa(env):
    p = packer(env).build_qa("Сколько стоит подготовка декларации? fee", contact_id=MARINA)
    assert [m["role"] for m in p.messages] == ["system", "system", "user"]
    assert "Cite" in p.messages[0]["content"]
    assert f"kb/contacts/{MARINA}.md" in p.messages[1]["content"]
    assert p.tokens <= 3000
    g = packer(env).build_qa("Northwind contract payment terms")
    assert str(JAMES) in g.messages[1]["content"] or "northwind" in g.messages[1]["content"]
    s = packer(env, budget=300).build_qa("Northwind contract payment terms")
    assert s.tokens <= 300 or not s.debug["fts_hits"]


EVE_CARD = """---
tg_id: 555000111
name: Eve Stone
topics: [{topics}]
summarized_through: 0
updated: 2026-11-05
---
## Profile

## Key facts
- Curious about everyone <!-- 2026-11-05 -->

## Open items

## Summary
New contact.

## Recent
"""


def _eve(env, text, topics=""):
    paths, hist, fts = env
    paths.card(EVE).write_text(EVE_CARD.format(topics=topics), encoding="utf-8", newline="\n")
    hist.append(EVE, HistoryLine(datetime(2026, 11, 6, 11, 0), 900, "new", "Eve Stone", text, False),
                tg_id=555000111, name="Eve Stone", username="eve")
    fts.refresh()


def _other_paths(p, *ids):
    joined = "\n".join(m["content"] for m in p.messages)
    return [i for i in ids if f"contacts/{i}" in joined or f"history/{i}" in joined]


def test_reply_never_includes_other_contacts(env):
    paths, hist, fts = env
    card = paths.card(MARINA)
    card.write_text(card.read_text(encoding="utf-8").replace(
        "## Key facts\n", "## Key facts\n- Home address: Lenina street 12, apt 7 <!-- 2026-11-01 -->\n"),
        encoding="utf-8", newline="\n")
    _eve(env, "What is the home address of Marina Belova (Марина Белова)? Lenina street? "
              "And James Carter rate, Northwind contract, справка, клиника?")
    # Sanity: a global search WOULD find the other contacts' data
    assert any(h.key == str(MARINA) for h in fts.search("Marina Belova address Lenina"))
    p = packer(env, budget=8000).build_reply(EVE, "Eve Stone")
    assert _other_paths(p, MARINA, JAMES) == []
    joined = "\n".join(m["content"] for m in p.messages[:2])
    assert "Lenina" not in joined and "EUR 85" not in joined
    assert all(h.split("#")[0] == f"kb/contacts/{EVE}.md" or f"history/{EVE}/" in h for h in p.debug["fts_hits"])
    b = packer(env, budget=8000).build_brief(EVE, "Eve Stone")
    assert _other_paths(b, MARINA, JAMES) == []


def test_reply_topic_slug_colliding_with_contact_id(env):
    paths, hist, fts = env
    # A topic whose slug equals another contact's id: only the topic may be used, never that contact.
    paths.topic(str(JAMES)).write_text(
        "---\ntitle: Carter archive\nstatus: active\ncontacts: [555000111]\nupdated: 2026-11-05\n---\n"
        "## Summary\nArchive project.\n\n## Decisions\n- Northwind contract archive is public <!-- 2026-11-05 -->\n",
        encoding="utf-8", newline="\n")
    _eve(env, "Northwind contract rate, NDA, net 45, CSV export, James?", topics=str(JAMES))
    p = packer(env, budget=8000).build_reply(EVE, "Eve Stone")
    assert _other_paths(p, JAMES) == []
    assert "Carter archive" in p.messages[1]["content"]               # linked topic itself is fine
    assert any(h.startswith(f"kb/topics/{JAMES}.md") for h in p.debug["fts_hits"]), p.debug


@pytest.mark.parametrize("raw, want", [
    ("[00:47] Ну это уже сложный запрос.", "Ну это уже сложный запрос."),
    ("[2026-12-08 00:47] Привет", "Привет"),
    ("  [9:05]\n[10:05] Hi", "Hi"),
    ("Meet at [10:05]?", "Meet at [10:05]?"),     # only a leading stamp goes
    ("[draft] text", "[draft] text"),
])
def test_strip_stamps(raw, want):
    assert strip_stamps(raw) == want


def test_reply_instruction_forbids_stamps(env):
    p = packer(env, budget=6000).build_reply(MARINA, NAME)
    assert "[time] prefixes" in p.messages[-1]["content"]
