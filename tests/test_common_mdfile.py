from secretary.common import mdfile
from secretary.common.mdfile import MdDoc

CARD = """---
tg_id: 123456789
name: Anna Petrova
aliases: [Anya, Анна]
summarized_through: 1836
updated: 2026-11-05
---
## Profile
(owner notes)

### Sub
keeps inside

## Key facts
- Prefers calls after 11:00 <!-- 2026-11-05 -->
- Long fact
  continued here
- [ ] open thing

## Custom
whatever
"""


def test_parse_basic():
    doc = mdfile.parse(CARD)
    assert doc.meta["tg_id"] == 123456789
    assert doc.meta["aliases"] == ["Anya", "Анна"]
    assert doc.meta["updated"] == "2026-11-05"
    assert list(doc.sections) == ["Profile", "Key facts", "Custom"]
    assert "### Sub\nkeeps inside" in doc.get("Profile")
    assert doc.get("Missing", "x") == "x"


def test_round_trip_stable():
    once = mdfile.render(mdfile.parse(CARD))
    assert mdfile.render(mdfile.parse(once)) == once
    assert "updated: 2026-11-05\n" in once            # date stays unquoted
    assert "aliases: [Anya, Анна]\n" in once
    assert once.endswith("whatever\n")


def test_render_format():
    doc = MdDoc(meta={"a": 1}, preamble="\n\nintro\n", sections={"A": "x", "B": ""})
    assert mdfile.render(doc) == "---\na: 1\n---\nintro\n\n## A\n\nx\n\n## B\n"
    assert mdfile.render(MdDoc(sections={"A": "x"})) == "## A\n\nx\n"
    nested = MdDoc(meta={"t": ["a", "b"], "d": {"k": [1]}, "e": []})
    assert mdfile.render(nested) == "---\nt: [a, b]\nd:\n  k: [1]\ne: []\n---\n"
    assert mdfile.render(mdfile.parse(mdfile.render(nested))) == mdfile.render(nested)


def test_set_order():
    doc = mdfile.parse(CARD)
    doc.set("Key facts", "\n- new\n\n")
    doc.set("Recent", "- r")
    assert list(doc.sections) == ["Profile", "Key facts", "Custom", "Recent"]
    assert doc.get("Key facts") == "- new"


def test_bullets_continuation():
    doc = mdfile.parse(CARD)
    assert doc.bullets("Key facts") == [
        "Prefers calls after 11:00 <!-- 2026-11-05 -->",
        "Long fact\ncontinued here",
        "[ ] open thing",
    ]
    assert doc.bullets("Nope") == []


def test_crlf_and_no_frontmatter():
    doc = mdfile.parse(CARD.replace("\n", "\r\n"))
    assert doc.meta["name"] == "Anna Petrova"
    assert doc.bullets("Key facts")[1] == "Long fact\ncontinued here"
    plain = mdfile.parse("hello\n## A\nbody\n")
    assert plain.meta == {} and plain.preamble == "hello" and plain.get("A") == "body"


def test_heading_in_code_fence_not_split():
    doc = mdfile.parse("## A\n```\n## not a heading\n```\n")
    assert list(doc.sections) == ["A"]


def test_files(tmp_path):
    p = tmp_path / "sub" / "card.md"
    assert mdfile.read(p) is None
    assert mdfile.read_text(p) is None
    mdfile.write_doc(p, mdfile.parse(CARD))
    assert not p.with_name("card.md.tmp").exists()
    assert b"\r\n" not in p.read_bytes()
    assert mdfile.read(p).meta["tg_id"] == 123456789
    mdfile.write_atomic(p, "x\n")
    assert p.read_text(encoding="utf-8") == "x\n"

    crlf = tmp_path / "crlf.md"
    crlf.write_bytes(CARD.replace("\n", "\r\n").encode("utf-8"))
    assert mdfile.read(crlf).get("Custom") == "whatever"

    log = tmp_path / "h" / "log.md"
    mdfile.append_text(log, "a\n")
    mdfile.append_text(log, "б\n")
    assert log.read_bytes() == "a\nб\n".encode("utf-8")
