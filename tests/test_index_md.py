import asyncio
import json
import os
import time
from datetime import datetime
from pathlib import Path

import pytest

from secretary import index_md
from secretary.common import mdfile
from secretary.common.config import Paths
from secretary.history import HistoryLine, HistoryStore
from secretary.index_md import IndexWriter, render_index
from secretary.store import BotDB


def _fallback_append_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8", newline="\n") as f:
        f.write(text)


def _fallback_write_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8", newline="\n")
    os.replace(tmp, path)


@pytest.fixture(autouse=True)
def _mdfile_fallback(monkeypatch, tmp_path):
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
    paths = Paths(tmp_path)
    paths.ensure()
    db = BotDB(paths.bot_db)
    h = HistoryStore(paths)
    yield paths, db, h
    db.close()


def _add(db, h, tg, name, username, ids, ts):
    db.insert_contact(tg, name, username, "draft", "c1")
    for i in ids:
        db.record_message(tg, i, ts, False)
        h.append(tg, HistoryLine(datetime.fromtimestamp(ts), i, "new", name, "x", False),
                 name=name, username=username)
    db.update_contact(tg, last_msg_id=max(ids), last_msg_ts=ts)


ANNA, BOB, NEW = 123456789, 2002, 3003


@pytest.mark.parametrize("version", [1, 2, 7])
def test_render_index(env, version):
    paths, db, h = env
    t_anna = datetime(2026, 11, 5, 14, 6).timestamp()
    t_bob = datetime(2026, 10, 1, 9, 0).timestamp()
    _add(db, h, ANNA, "Anna Petrova", "anna_p", [1834, 1835, 1836, 1837], t_anna)
    _add(db, h, BOB, "Bob | Builder", None, [10, 11], t_bob)
    db.insert_contact(NEW, "New Guy", None, "auto", None)
    db.mark_deleted(ANNA, [1837])
    paths.agent_state.write_text(json.dumps(
        {"version": version, "journal_seq": 398, "contacts": {str(ANNA): {"summarized_through": 1834}},
         "updated": "2026-11-05T14:10:00+02:00"}), encoding="utf-8")
    paths.card(ANNA).write_text("---\nname: Anna\n---\n", encoding="utf-8")

    text = render_index(db, paths, h, 412)
    lines = text.split("\n")
    assert lines[0] == "# Contacts index"
    assert lines[1].startswith("_Updated ") and lines[1].endswith(" · journal seq 412 · agent seq 398_")
    assert lines[2] == ""
    assert lines[3] == "| Contact | ID | Mode | Last message | Unsummarized | History | Card |"
    assert lines[4] == "|---|---|---|---|---|---|---|"
    assert lines[5] == ("| Anna Petrova (@anna_p) | 123456789 | draft | 2026-11-05 14:06 | 2 | "
                        "[2026-11](history/123456789/2026-11.md) | [card](kb/contacts/123456789.md) |")
    assert lines[6] == ("| Bob \\| Builder | 2002 | draft | 2026-10-01 09:00 | 2 | "
                        "[2026-10](history/2002/2026-10.md) | — |")
    assert lines[7] == "| New Guy | 3003 | auto | — | 0 | — | — |"
    assert text.endswith("|\n")


def test_render_index_without_agent_state(env):
    paths, db, h = env
    assert "agent seq 0_" in render_index(db, paths, h, 0)


async def test_index_writer_debounce(env, monkeypatch):
    paths, db, h = env
    calls = []
    orig = index_md.render_index

    def spy(*a, **kw):
        calls.append(time.monotonic())
        return orig(*a, **kw)
    monkeypatch.setattr(index_md, "render_index", spy)

    w = IndexWriter(db, paths, h, lambda: 7, interval=0.05)
    w.flush()                                  # initially dirty -> writes once
    assert len(calls) == 1 and paths.index_md.exists()
    w.flush()                                  # clean -> no-op
    assert len(calls) == 1

    stop = asyncio.Event()
    task = asyncio.create_task(w.run(stop))
    marks = 0
    end = time.monotonic() + 0.1
    while time.monotonic() < end:              # many marks within ~2 intervals
        w.mark_dirty()
        marks += 1
        await asyncio.sleep(0)
    await asyncio.sleep(0.12)
    n = len(calls)
    assert marks > 20 and 2 <= n <= 5          # debounced: far fewer writes than marks
    await asyncio.sleep(0.12)
    assert len(calls) == n                     # not dirty -> no rewrites
    w.mark_dirty()
    stop.set()
    await asyncio.wait_for(task, 1)
    assert len(calls) == n + 1                 # final flush on stop
    assert "journal seq 7" in paths.index_md.read_text(encoding="utf-8")
    assert not paths.index_md.with_name("INDEX.md.tmp").exists()
