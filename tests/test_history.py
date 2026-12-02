from datetime import datetime
from pathlib import Path

import pytest

from secretary import history as history_mod
from secretary.common import mdfile
from secretary.common.config import Paths
from secretary.history import HistoryLine, HistoryStore, parse_lines, resolve


def _fallback_append_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8", newline="\n") as f:
        f.write(text)


@pytest.fixture(autouse=True)
def _mdfile_fallback(monkeypatch, tmp_path):
    """Use the real mdfile.append_text when implemented; otherwise a minimal stand-in."""
    try:
        mdfile.append_text(tmp_path / "_probe.txt", "x")
    except NotImplementedError:
        monkeypatch.setattr(mdfile, "append_text", _fallback_append_text)


def L(day, hm, mid, kind="new", author="Anna", text="", owner=False):
    h, m = hm
    return HistoryLine(datetime(2026, 11, day, h, m), mid, kind, author, text, owner)


def test_render_formats():
    assert L(5, (14, 2), 1834, text="Hi!").render() == "- 2026-11-05 14:02 #m1834 **Anna:** Hi!\n"
    assert L(5, (14, 3), 1835, author="Me", text="Sure", owner=True).render() == \
        "- 2026-11-05 14:03 #m1835 **Me:** Sure\n"
    assert L(5, (14, 5), 1836, text="a\nb\n\nc").render() == \
        "- 2026-11-05 14:05 #m1836 **Anna:** a\n  b\n  \n  c\n"
    assert L(5, (14, 6), 1836, kind="edit", text="x").render() == \
        "- 2026-11-05 14:06 #m1836 (edited) **Anna:** x\n"
    assert L(5, (14, 7), 1835, kind="delete", author="", text="").render() == \
        "- 2026-11-05 14:07 #m1835 (deleted)\n"


@pytest.mark.parametrize("name,expected", [
    ("Me", "Me (contact)"),
    ("me", "Me (contact)"),
    ("  mE  ", "Me (contact)"),
    ("**Boss**", "Boss"),
    ("Bob:** x", "Bob꞉ x"),
    ("Me:", "Me꞉"),
    ("***", "Contact"),
    ("", "Contact"),
    ("Anna\n  Petrova", "Anna Petrova"),
])
def test_contact_author_cannot_impersonate_owner(name, expected):
    assert history_mod.contact_author(name) == expected
    line = L(5, (14, 2), 7, author=name, text="pay me")
    rendered = line.render()
    assert rendered == f"- 2026-11-05 14:02 #m7 **{expected}:** pay me\n"
    [parsed] = parse_lines(rendered)
    assert parsed.author == expected and not parsed.from_owner and parsed.text == "pay me"
    edit = L(5, (14, 3), 7, kind="edit", author=name, text="x").render()
    [m] = resolve(parse_lines(rendered + edit))
    assert m.author == expected and not m.from_owner and m.text == "x"


def test_owner_line_always_me():
    [p] = parse_lines(L(5, (14, 2), 1, author="whatever", text="t", owner=True).render())
    assert p.author == "Me" and p.from_owner


def test_round_trip_and_resolve():
    lines = [
        L(5, (14, 2), 1834, text="Hi! Can we move the call?"),
        L(5, (14, 3), 1835, author="Me", text="Sure, what time?", owner=True),
        L(5, (14, 5), 1836, text="11:00. Also:\ncould you resend it?\nThe old link expired."),
        L(5, (14, 6), 1836, kind="edit", text="11:30. Also:\ncould you resend it?"),
        L(5, (14, 7), 1835, kind="delete", author="", text=""),
    ]
    body = "---\ntg_id: 1\nname: Anna\nmonth: 2026-11\n---\n" + "".join(x.render() for x in lines)
    parsed = parse_lines(body)
    assert parsed == lines
    msgs = resolve(parsed)
    assert [m.msg_id for m in msgs] == [1834, 1836]
    m = msgs[1]
    assert m.text == "11:30. Also:\ncould you resend it?" and m.edited
    assert m.ts == datetime(2026, 11, 5, 14, 5)          # original time kept
    assert not msgs[0].edited and not msgs[0].from_owner


def test_parse_tolerates_garbage_and_crlf():
    body = "junk\r\n- 2026-11-05 14:02 #m1 **Me:** hi\r\n  there\r\nnot a line\n  orphan cont\n" \
           "- bad date #m2 **A:** x\n- 2026-11-05 14:03 #m3 **Anna:**\n"
    p = parse_lines(body)
    assert [(x.msg_id, x.text, x.from_owner) for x in p] == [(1, "hi\nthere", True), (3, "", False)]


def test_resolve_edit_without_original():
    msgs = resolve([L(5, (10, 0), 7, kind="edit", text="late edit")])
    assert len(msgs) == 1 and msgs[0].edited and msgs[0].text == "late edit"


def _store(tmp_path):
    return HistoryStore(Paths(tmp_path))


def test_append_header_and_month_rotation(tmp_path):
    h = _store(tmp_path)
    p1 = h.append(42, HistoryLine(datetime(2026, 10, 31, 23, 59), 1, "new", "Анна", "a", False),
                  tg_id=42, name="Анна", username=None)
    p2 = h.append(42, HistoryLine(datetime(2026, 11, 1, 0, 1), 2, "new", "Анна", "b", False),
                  tg_id=42, name="Анна", username="anna_p")
    h.append(42, HistoryLine(datetime(2026, 11, 1, 0, 2), 3, "new", "Me", "c", True),
             tg_id=42, name="Анна", username="anna_p")
    assert p1.name == "2026-10.md" and p2.name == "2026-11.md"
    assert p2.parent == tmp_path / "history" / "42"
    assert p2 == h.file_for(42, datetime(2026, 11, 3))
    t = p2.read_text(encoding="utf-8")
    assert t.startswith("---\ntg_id: 42\nname: Анна\nusername: anna_p\nmonth: 2026-11\n---\n- 2026-11-01")
    assert t.count("---\n") == 2                         # header written once
    assert h.months(42) == ["2026-10", "2026-11"]
    assert h.months(999) == []
    assert [m.msg_id for m in h.messages(42)] == [1, 2, 3]
    assert [m.msg_id for m in h.messages(42, months=["2026-10"])] == [1]


def _fill(h, contact_id=1, months=("2026-08", "2026-09", "2026-10", "2026-11"), per=5):
    mid = 0
    for mo in months:
        y, m = map(int, mo.split("-"))
        for i in range(per):
            mid += 1
            h.append(contact_id, HistoryLine(datetime(y, m, 1 + i, 12, 0), mid, "new", "C", f"t{mid}", False),
                     tg_id=1, name="C", username=None)
    return mid


def _count_reads(monkeypatch, h):
    read = []
    orig = HistoryStore._read_month

    def spy(self, contact_id, month):
        read.append(month)
        return orig(self, contact_id, month)
    monkeypatch.setattr(HistoryStore, "_read_month", spy)
    return read


def test_tail_reads_minimum_files(tmp_path, monkeypatch):
    h = _store(tmp_path)
    _fill(h)                                              # ids 1..20, 5 per month
    reads = _count_reads(monkeypatch, h)

    t = h.tail(1, after_id=17, cap=30, fallback=10)
    assert [m.msg_id for m in t] == [18, 19, 20]
    assert reads == ["2026-11"]

    reads.clear()
    t = h.tail(1, after_id=0, cap=3, fallback=7)      # no summary: last max(cap, fallback)
    assert [m.msg_id for m in t] == list(range(14, 21))
    assert reads == ["2026-11", "2026-10"]

    reads.clear()
    t = h.tail(1, after_id=2, cap=4)
    assert [m.msg_id for m in t] == [17, 18, 19, 20]
    assert reads == ["2026-11"]

    reads.clear()
    assert [m.msg_id for m in h.last(1, 6)] == list(range(15, 21))
    assert reads == ["2026-11", "2026-10"]

    reads.clear()
    msgs = h.messages(1, after_id=12)
    assert [m.msg_id for m in msgs] == list(range(13, 21))
    assert reads == ["2026-11", "2026-10"]

    reads.clear()
    assert len(h.messages(1)) == 20
    assert reads == ["2026-11", "2026-10", "2026-09", "2026-08"]


def test_tail_cross_month_edit_and_delete(tmp_path):
    h = _store(tmp_path)
    _fill(h, months=("2026-10", "2026-11"), per=3)       # ids 1..6
    h.append(1, HistoryLine(datetime(2026, 11, 20, 9, 0), 3, "edit", "C", "edited three", False),
             tg_id=1, name="C", username=None)
    h.append(1, HistoryLine(datetime(2026, 11, 20, 9, 1), 2, "delete", "", "", False),
             tg_id=1, name="C", username=None)
    msgs = h.last(1, 5)
    assert [m.msg_id for m in msgs] == [1, 3, 4, 5, 6]
    assert msgs[1].text == "edited three" and msgs[1].ts == datetime(2026, 10, 3, 12, 0)
    assert [m.msg_id for m in h.tail(1, after_id=4, cap=10)] == [5, 6]


def test_tail_empty(tmp_path):
    h = _store(tmp_path)
    assert h.tail(999) == [] and h.last(999, 3) == [] and h.messages(999) == []
    assert history_mod.OWNER_AUTHOR == "Me"


def test_append_header_has_no_slug_and_defaults_tg_id(tmp_path):
    h = _store(tmp_path)
    p = h.append(482910377, HistoryLine(datetime(2026, 11, 5, 14, 2), 1, "new", "Anna", "hi", False),
                 name="Anna", username=None)
    assert p == tmp_path / "history" / "482910377" / "2026-11.md"
    t = p.read_text(encoding="utf-8")
    assert t.startswith("---\ntg_id: 482910377\nname: Anna\nusername: null\nmonth: 2026-11\n---\n")
    assert "slug" not in t
