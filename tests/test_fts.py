import os
import shutil
from pathlib import Path

import pytest

from secretary.common.config import Paths
from secretary.fts import FtsIndex, build_match
from secretary.store import BotDB

EXAMPLE = Path(__file__).resolve().parents[1] / "agent" / "examples" / "after"
JAMES, MARINA = 482910377, 731004582


@pytest.fixture
def data(tmp_path):
    d = tmp_path / "data"
    shutil.copytree(EXAMPLE, d)
    return Paths(d)


@pytest.fixture
def db():
    b = BotDB(":memory:")
    yield b
    b.close()


def _bump(path: Path, text: str):
    with open(path, "a", encoding="utf-8", newline="\n") as f:
        f.write(text)
    st = path.stat()
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 2_000_000_000))


def test_refresh_incremental(data, db):
    idx = FtsIndex(db.conn, data)
    n = idx.refresh()
    assert n == 8   # 2 cards + 2 topics + 4 history files
    assert idx.refresh() == 0
    _bump(data.card(MARINA), "- extra fact about zebrafish\n")
    assert idx.refresh() == 1
    assert idx.search("zebrafish")[0].path == f"kb/contacts/{MARINA}.md"
    data.topic("tax-return-2025").unlink()
    assert idx.refresh() == 0
    assert not idx.search("3-NDFL", kinds=["topic"]) or all(
        h.path != "kb/topics/tax-return-2025.md" for h in idx.search("NDFL", kinds=["topic"]))
    rows = db.conn.execute("SELECT count(*) FROM fts_files WHERE path LIKE 'kb/topics/tax%'").fetchone()[0]
    assert rows == 0
    rows = db.conn.execute("SELECT count(*) FROM fts_chunks WHERE path LIKE 'kb/topics/tax%'").fetchone()[0]
    assert rows == 0


def test_kb_only(data, db):
    idx = FtsIndex(db.conn, data, include_history=False)
    assert idx.refresh() == 4
    assert all(h.kind != "history" for h in idx.search("invoice contract справка"))


def test_search_cyrillic_and_scope(data, db):
    idx = FtsIndex(db.conn, data)
    idx.refresh()
    hits = idx.search("справку клиники")
    assert hits and any(h.key == str(MARINA) for h in hits)
    assert all(h.kind == "history" for h in idx.search("справку", kinds=["history"]))
    assert idx.search("справку", keys=[JAMES], kinds=["history"]) == []
    h = idx.search("Медлайн", keys=[str(MARINA)], kinds=["contact"])[0]
    assert h.path == f"kb/contacts/{MARINA}.md" and h.section in ("Key facts", "Open items", "Summary")
    assert "[" in h.snippet and "]" in h.snippet
    hist = idx.search("ИНН", kinds=["history"])
    assert hist and hist[0].section.startswith("2026-") and "#m" in hist[0].section
    assert hist[0].text.startswith("[20")
    assert hits == sorted(hits, key=lambda x: x.score)


@pytest.mark.parametrize("q", ['"', '"unterminated', "contract*", "-contract", "NOT contract",
                               "contract OR", "NEAR(contract", "a AND (b", "col:val ^x", "''", "{}[]()",
                               "net-45 \"payment\" terms*", "*"])
def test_search_special_chars_safe(data, db, q):
    idx = FtsIndex(db.conn, data)
    idx.refresh()
    idx.search(q)   # must not raise


def test_special_chars_still_match(data, db):
    idx = FtsIndex(db.conn, data)
    idx.refresh()
    assert idx.search('"contract*" -NEAR(') != []


def test_empty_and_stopwords(data, db):
    idx = FtsIndex(db.conn, data)
    idx.refresh()
    assert idx.search("") == []
    assert idx.search("the and и в a") == []
    assert build_match("the a") == ""
    assert build_match("Contract") == '"contract"*'
    assert build_match("NDA") == '"nda"'


def test_scopes_exact_kind_key(data, db):
    idx = FtsIndex(db.conn, data)
    data.topic(str(JAMES)).write_text(
        "---\ntitle: Carter archive\nupdated: 2026-11-05\n---\n## Summary\nNorthwind contract archive.\n",
        encoding="utf-8", newline="\n")
    idx.refresh()
    by_key = idx.search("Northwind contract", keys=[str(JAMES)], limit=50)
    assert {h.kind for h in by_key} >= {"contact", "topic"}
    scoped = idx.search("Northwind contract", scopes=[("topic", str(JAMES))], limit=50)
    assert scoped and all(h.kind == "topic" and h.key == str(JAMES) for h in scoped)
    both = idx.search("Northwind contract", scopes=[("topic", str(JAMES)), ("history", JAMES)],
                      limit=50)
    assert {h.kind for h in both} == {"topic", "history"}
    assert idx.search("Northwind", scopes=[]) == []
    # a contact scope never matches a topic of the same key and vice versa
    assert all(h.kind == "contact" for h in idx.search("Northwind contract", scopes=[("contact", JAMES)], limit=50))
    assert idx.search("Northwind", scopes=[("topic", str(JAMES))], kinds=["contact"]) == []


def test_open_own_connection_and_rebuild(data, tmp_path):
    db_path = tmp_path / "bot.db"
    idx = FtsIndex.open(db_path, data)
    try:
        assert idx.refresh() == 8
        assert idx.refresh() == 0
        assert idx.conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        assert idx.rebuild() == 8
        assert idx.conn.execute("SELECT count(*) FROM fts_files").fetchone()[0] == 8
        n_chunks = idx.conn.execute("SELECT count(*) FROM fts_chunks").fetchone()[0]
        assert idx.conn.execute("SELECT count(*) FROM fts_text").fetchone()[0] == n_chunks
        assert idx.search("справку")
    finally:
        idx.close()
    # BotDB on the same file keeps working alongside
    b = BotDB(db_path)
    try:
        assert FtsIndex(b.conn, data).search("справку")
    finally:
        b.close()


def test_refresh_in_thread_while_searching(data, tmp_path):
    import threading
    hist = data.history_dir / str(JAMES)
    src = (hist / "2026-11.md").read_text(encoding="utf-8")
    for i in range(30):   # more files so refresh takes a while
        (hist / f"2025-{i % 12 + 1:02d}-{i}.md").write_text(src, encoding="utf-8", newline="\n")
    idx = FtsIndex.open(tmp_path / "bot.db", data)
    errors: list = []
    results: list = []

    def worker():
        try:
            results.append(idx.refresh())
            results.append(idx.rebuild())
        except Exception as e:  # pragma: no cover
            errors.append(e)

    t = threading.Thread(target=worker)
    t.start()
    searches = 0
    while t.is_alive() or searches < 20:
        try:
            idx.search("Northwind contract справку")
        except Exception as e:  # pragma: no cover
            errors.append(e)
        searches += 1
    t.join()
    idx.close()
    assert not errors, errors
    assert results == [38, 38]


async def test_refresh_via_to_thread(data, tmp_path):
    import asyncio
    idx = FtsIndex.open(tmp_path / "bot.db", data)
    try:
        task = asyncio.create_task(asyncio.to_thread(idx.refresh))
        for _ in range(10):
            idx.search("Northwind")
            await asyncio.sleep(0)
        assert await task == 8
        assert idx.search("Northwind")
    finally:
        idx.close()


def test_old_slug_cache_is_dropped(data, db):
    db.conn.executescript("CREATE TABLE fts_chunks (id INTEGER PRIMARY KEY, path TEXT, kind TEXT, slug TEXT, "
                          "section TEXT); CREATE TABLE fts_files (path TEXT PRIMARY KEY, mtime INTEGER, size INTEGER);"
                          "INSERT INTO fts_files VALUES ('kb/contacts/old.md', 1, 1);")
    idx = FtsIndex(db.conn, data)
    assert idx.refresh() == 8
    assert {h.key for h in idx.search("справку", kinds=["history"])} == {str(MARINA)}
