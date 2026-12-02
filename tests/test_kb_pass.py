"""Tests for scripts/kb_pass.py (lock / finish / abort around an agent pass)."""
from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
BEFORE = ROOT / "agent" / "examples" / "before"
AFTER = ROOT / "agent" / "examples" / "after"
SCRIPT = ROOT / "scripts" / "kb_pass.py"
NOW = "2026-11-05T15:00:00+02:00"

_spec = importlib.util.spec_from_file_location("kb_pass", SCRIPT)
kb_pass = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(kb_pass)


def run(*args: str, now: str = NOW) -> tuple[int, str]:
    r = subprocess.run([sys.executable, str(SCRIPT), *args, "--now", now],
                       capture_output=True, text=True, encoding="utf-8")
    return r.returncode, r.stdout + r.stderr


def edit(path: Path, old: str, new: str) -> None:
    text = path.read_text(encoding="utf-8")
    assert old in text, f"{old!r} not in {path}"
    path.write_text(text.replace(old, new, 1), encoding="utf-8", newline="\n")


@pytest.fixture
def data(tmp_path: Path) -> Path:
    """The `before` folder after begin + the agent's card/topic writes (no TOPICS.md/cursor yet)."""
    d = tmp_path / "data"
    shutil.copytree(BEFORE, d)
    code, text = run("begin", str(d))
    assert code == 0 and "LOCKED" in text and "journal_seq=11" in text
    for rel in ("kb/contacts", "kb/topics"):
        shutil.copytree(AFTER / rel, d / rel, dirs_exist_ok=True)
    return d


def test_finish_writes_expected_cursor_and_index(data: Path):
    code, text = run("finish", str(data), "--journal-seq", "43", "--before", str(BEFORE))
    assert code == 0, text
    assert "OK: pass finished" in text
    assert (data / "state" / "agent.json").read_text(encoding="utf-8") == \
        (AFTER / "state" / "agent.json").read_text(encoding="utf-8")
    assert (data / "kb" / "TOPICS.md").read_bytes() == (AFTER / "kb" / "TOPICS.md").read_bytes()
    assert not (data / "state" / "agent.lock").exists()


def test_hermes_mistakes_fixed_or_blocking(data: Path):
    """The first real test pass: id: name contacts, a TOPICS.md without a table, a
    transliterated name. Mechanical things are fixed; the name blocks the cursor."""
    edit(data / "kb/topics/northwind-dashboard.md", "contacts: [482910377]",
         "contacts: [482910377: James Carter]")
    edit(data / "kb/topics/tax-return-2025.md", "contacts: [731004582]",
         "contacts:\n  - 731004582 (Marina)")
    (data / "kb/TOPICS.md").write_text("# Topics\n\n## northwind-dashboard\n", encoding="utf-8")
    card = data / "kb/contacts/731004582.md"
    edit(card, "name: Марина Белова", "name: Marina Belova")
    old_state = (data / "state/agent.json").read_text(encoding="utf-8")

    code, text = run("finish", str(data), "--journal-seq", "43")
    assert code == 1
    assert "NOT FINISHED: 1 problem(s)" in text and "differs from the name in the journal" in text
    assert "contacts normalized to [482910377]" in text and "contacts normalized to [731004582]" in text
    assert "contacts: [482910377]\n" in (data / "kb/topics/northwind-dashboard.md").read_text(encoding="utf-8")
    assert "contacts: [731004582]\nupdated:" in (data / "kb/topics/tax-return-2025.md").read_text(encoding="utf-8")
    assert (data / "state/agent.json").read_text(encoding="utf-8") == old_state   # cursor not moved
    assert (data / "state/agent.lock").exists()                                    # lock still held

    edit(card, "name: Marina Belova", "name: Марина Белова")
    code, text = run("finish", str(data), "--journal-seq", "43")
    assert code == 0, text
    assert json.loads((data / "state/agent.json").read_text(encoding="utf-8"))["journal_seq"] == 43
    assert (data / "kb/TOPICS.md").read_bytes() == (AFTER / "kb/TOPICS.md").read_bytes()
    assert not (data / "state/agent.lock").exists()


def test_missing_card_topic_link_is_added(data: Path):
    edit(data / "kb/contacts/731004582.md", "topics: [tax-return-2025]\n", "")
    code, text = run("finish", str(data), "--journal-seq", "43")
    assert code == 0, text
    assert "kb/contacts/731004582.md: added topic tax-return-2025" in text
    card = (data / "kb/contacts/731004582.md").read_text(encoding="utf-8")
    assert "topics: [tax-return-2025]\nsummarized_through: 5129\n" in card
    assert "## Profile\n<!-- Owner notes." in card


def test_finish_rejects_bad_cursor_and_missing_lock(data: Path):
    code, text = run("finish", str(data), "--journal-seq", "99")
    assert code == 1 and "beyond the last journal seq 43" in text
    code, text = run("finish", str(data), "--journal-seq", "5")
    assert code == 1 and "below the current cursor 11" in text
    code, text = run("abort", str(data))
    assert code == 0 and "Lock released" in text
    code, text = run("finish", str(data), "--journal-seq", "43")
    assert code == 1 and "state/agent.lock is missing" in text
    assert json.loads((data / "state/agent.json").read_text(encoding="utf-8"))["journal_seq"] == 11


def test_begin_busy_stale_and_nothing_to_do(tmp_path: Path):
    d = tmp_path / "d"
    shutil.copytree(AFTER, d)
    lock = d / "state/agent.lock"
    lock.write_text("{}", encoding="utf-8")                  # what hermes left: no timestamp
    code, text = run("begin", str(d), now=time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime()))
    assert code == 3 and "BUSY" in text                      # fresh mtime -> another pass
    old = time.time() - 3600
    os.utime(lock, (old, old))
    code, text = run("begin", str(d), now=time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime()))
    assert code == 4 and "stale lock" in text and "NOTHING TO DO" in text
    assert not lock.exists()
    lock.write_text("2026-11-05T14:50:00+02:00\n", encoding="utf-8")
    assert run("begin", str(d))[0] == 3                      # content time 10 min before NOW
    lock.write_text("2026-11-05T14:00:00+02:00\n", encoding="utf-8")
    assert run("begin", str(d))[0] == 4                      # 60 min -> stale


def test_compaction_keeps_cursor(tmp_path: Path):
    d = tmp_path / "d"
    shutil.copytree(AFTER, d)
    state = (d / "state/agent.json").read_text(encoding="utf-8")
    code, text = run("begin", str(d), "--compaction")
    assert code == 0 and "compaction" in text
    code, text = run("finish", str(d), "--compaction")
    assert code == 0, text
    assert (d / "state/agent.json").read_text(encoding="utf-8") == state
    assert not (d / "state/agent.lock").exists()


def test_version_mismatch_releases_lock(tmp_path: Path):
    d = tmp_path / "d"
    shutil.copytree(BEFORE, d)
    edit(d / "state/agent.json", '"version": 2', '"version": 1')
    code, text = run("begin", str(d))
    assert code == 1 and "version 1 is not 2" in text
    assert not (d / "state/agent.lock").exists()


def test_index_header_matches_template():
    assert kb_pass.TOPICS_HEAD == (ROOT / "agent/templates/TOPICS.md").read_text(encoding="utf-8")


@pytest.mark.parametrize("value,ids", [
    ([482910377, "731004582"], ["482910377", "731004582"]),
    ([{482910377: "James Carter"}], ["482910377"]),
    (["482910377 (James)", 482910377], ["482910377"]),
    (["James Carter"], None),
    ("482910377", None),
])
def test_contact_ids(value, ids):
    assert kb_pass.Pass.contact_ids(value) == ids
