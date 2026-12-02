import json

import pytest

from secretary.feedback import FeedbackLog, same_text


def test_add_and_recent(tmp_path):
    fb = FeedbackLog(tmp_path / "state" / "feedback.jsonl")
    assert fb.recent(1) == [] and fb.all() == []
    assert fb.add(1, 10, "edited", "Hello! Sure, Friday works for me.", "ок, пт")
    assert fb.add(2, 11, "manual", "I will check and get back to you", "сек")
    assert fb.add(1, 12, "manual", "Thanks a lot!", "спс")
    assert [c.draft_id for c in fb.recent(1)] == [12, 10]
    assert [c.draft_id for c in fb.recent(None, 2)] == [12, 11]
    assert fb.recent(1, 0) == []
    line = json.loads((tmp_path / "state" / "feedback.jsonl").read_text(encoding="utf-8").splitlines()[0])
    assert line["contact_id"] == 1 and line["kind"] == "edited" and line["actual"] == "ок, пт"


def test_near_identical_and_empty_not_recorded(tmp_path):
    fb = FeedbackLog(tmp_path / "f.jsonl")
    assert not fb.add(1, 1, "edited", "Sure, Friday works.", "Sure, Friday works")
    assert not fb.add(1, 1, "edited", "x", "  ")
    assert not fb.add(1, 1, "manual", "", "hi")
    assert fb.all() == []
    assert same_text("a  b\nc", "a b c")


def test_bad_lines_skipped_and_kind_checked(tmp_path):
    p = tmp_path / "f.jsonl"
    p.write_text('not json\n{"ts": 1, "contact_id": 5, "kind": "manual", "suggested": "a b c", "actual": "x"}\n',
                 encoding="utf-8")
    fb = FeedbackLog(p)
    [c] = fb.all()
    assert c.contact_id == 5 and c.draft_id == 0
    with pytest.raises(ValueError):
        fb.add(1, 1, "weird", "a", "b")
