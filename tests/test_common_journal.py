import json

import pytest

from secretary.common.journal import Journal, JournalEvent


def test_append_and_reopen(tmp_path):
    p = tmp_path / "journal.jsonl"
    j = Journal(p)
    assert j.last_seq == 0
    e1 = j.append("contact_new", "anna", name="Анна", tg_id=1)
    e2 = j.append("new", "anna", file="history/anna/2026-11.md", msg=5, from_owner=False)
    assert (e1.seq, e2.seq) == (1, 2)
    line = p.read_text(encoding="utf-8").splitlines()[1]
    assert list(json.loads(line)) == ["seq", "ts", "event", "contact", "file", "msg", "from_owner"]
    assert "Анна" in p.read_text(encoding="utf-8")

    j2 = Journal(p)
    assert j2.last_seq == 2
    assert j2.append("edit", "anna", file="f", msg=5).seq == 3


def test_invalid_event(tmp_path):
    with pytest.raises(ValueError):
        Journal(tmp_path / "j.jsonl").append("bogus", "x")


def test_partial_trailing_line(tmp_path):
    p = tmp_path / "j.jsonl"
    j = Journal(p)
    j.append("new", "a", msg=1)
    j.append("new", "a", msg=2)
    with open(p, "ab") as f:
        f.write(b'{"seq":3,"ts":"x","ev')      # crash mid-write
    j2 = Journal(p)
    assert j2.last_seq == 2
    assert j2.append("new", "a", msg=3).seq == 3
    assert [e.seq for e in j2.read_from()] == [1, 2, 3]


def test_large_file_tail(tmp_path):
    p = tmp_path / "j.jsonl"
    lines = [JournalEvent(i, "2026-11-05T14:02:11+02:00", "new", f"contact-{i % 7}",
                          "history/x/2026-11.md", i, {"from_owner": True}).to_json()
             for i in range(1, 2001)]
    p.write_text("\n".join(lines) + "\n", encoding="utf-8")
    assert p.stat().st_size > 64 * 1024
    j = Journal(p)
    assert j.last_seq == 2000
    assert j.append("new", "a", msg=1).seq == 2001


def test_read_from(tmp_path):
    p = tmp_path / "j.jsonl"
    j = Journal(p)
    for i in range(5):
        j.append("new", "a", msg=i)
    with open(p, "a", encoding="utf-8") as f:
        f.write("garbage\n\n")
    j.append("rename", "a", name="B")
    evs = list(j.read_from(3))
    assert [e.seq for e in evs] == [4, 5, 6]
    assert evs[-1].extra == {"name": "B"} and evs[-1].file is None
    assert list(Journal(tmp_path / "missing.jsonl").read_from()) == []


def test_from_json_extra():
    ev = JournalEvent.from_json('{"seq":1,"ts":"t","event":"mode_change","contact":"a","mode":"auto"}')
    assert ev.extra == {"mode": "auto"} and ev.msg is None
    assert JournalEvent.from_json(ev.to_json()) == ev
