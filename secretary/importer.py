"""Import a Telegram Desktop HTML export into the data folder (CONTRACT §11).

    python -m secretary.importer "<export folder>" -c config.toml [--dry-run]
        [--owner-name NAME ...] [--recent-days 30] [--as-of YYYY-MM-DD]
        [--topics-from YYYY-MM-DD [--topics-to YYYY-MM-DD]]

Runs while the bot is stopped (holds state/bot.lock). For every private chat of the export:
  - matched to a contact (a message id already recorded live for that contact, or a unique
    exact name match with a known contact) -> merged into history/<id>/, indexed in bot.db, and
    journaled as one `import` event (the KB agent then summarizes the last `recent_days`);
  - otherwise parked in history/_import/<key>/ until the bot adopts it (secretary/adoption.py).
Re-running is safe: message ids already present are skipped.

--topics-from/--topics-to: additionally journal one `import_topics` event per chat of the export
that has messages in that period (also chats imported earlier), so the KB agent builds topics
from exactly those dates (CONTRACT §11, AGENTS.md §3c). Cards are not touched by it.
"""
from __future__ import annotations

import argparse
import shutil
import sqlite3
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Callable

from . import kb, tgexport
from .adoption import (
    GENERIC_NAMES, Block, ImportState, announce_pending, import_event_fields, pending_event_fields, import_root, month_header, merge_blocks,
    name_forms, record_import, split_file,
)
from .common import mdfile
from .common.config import Config, load_config
from .common.journal import Journal
from .common.slug import slugify
from .history import HistoryLine
from .store import SCHEMA, BotDB

EXIT_OK, EXIT_USAGE, EXIT_LOCKED = 0, 2, 3
OWNER_SHARE = 0.10          # any author present in >= 10% of the chats is (also) the owner


@dataclass
class ChatPlan:
    entry: tgexport.ChatEntry
    msgs: list[tgexport.ExportMessage]
    key: str = ""
    contact_id: int | None = None
    match: str | None = None            # "id" | "name" | "previous" | None (parked)
    note: str = ""


@dataclass
class Report:
    chats_total: int = 0
    chats_skipped_type: int = 0
    chats_empty: int = 0
    matched: Counter = field(default_factory=Counter)
    parked: int = 0
    recent_parked: int = 0
    messages_written: int = 0
    import_events: int = 0
    pending_events: int = 0
    topics_events: int = 0
    topics_period: str = ""
    owner_names: list[str] = field(default_factory=list)
    as_of: str = ""
    recent_from: str = ""
    conflicts: list[str] = field(default_factory=list)

    def lines(self, dry_run: bool) -> list[str]:
        out = [("DRY RUN — nothing was written." if dry_run else "Import finished."),
               f"Owner name(s): {', '.join(self.owner_names) or '?'}",
               f"Recent window: {self.recent_from} .. {self.as_of} (the KB agent summarizes only this)",
               f"Chats in export: {self.chats_total} (skipped non-private: {self.chats_skipped_type}, "
               f"without messages: {self.chats_empty})",
               f"Matched to contacts: {sum(self.matched.values())} "
               f"({', '.join(f'{k}: {v}' for k, v in sorted(self.matched.items())) or '-'})",
               f"Parked for adoption: {self.parked} (active in the recent window: {self.recent_parked})",
               f"Messages {'to write' if dry_run else 'written'}: {self.messages_written}",
               f"Journal `import` events: {self.import_events}",
               f"Journal `import_pending` events (recent parked chats, for topics): {self.pending_events}"]
        if self.topics_period:
            out.append(f"Journal `import_topics` events (topics for {self.topics_period}): {self.topics_events}")
        out += [f"! {c}" for c in self.conflicts[:20]]
        if len(self.conflicts) > 20:
            out.append(f"! … {len(self.conflicts) - 20} more")
        return out


def detect_owner_names(chats: list[ChatPlan]) -> list[str]:
    """The owner writes in (nearly) every private chat; nobody else does."""
    per_chat: Counter = Counter()
    for p in chats:
        for a in {m.author for m in p.msgs if m.author}:
            if a.casefold() not in GENERIC_NAMES:
                per_chat[a] += 1
    if not per_chat:
        return []
    top, _ = per_chat.most_common(1)[0]
    threshold = max(3, OWNER_SHARE * len(chats))
    return [top] + [a for a, n in per_chat.most_common() if a != top and n >= threshold]


def _open_db(cfg: Config, dry_run: bool) -> BotDB:
    if not dry_run:
        return BotDB(cfg.paths.bot_db)
    db = BotDB(":memory:")             # dry run: work on an in-memory copy of bot.db
    if cfg.paths.bot_db.exists():
        src = sqlite3.connect(f"file:{cfg.paths.bot_db.as_posix()}?mode=ro", uri=True)
        try:
            src.backup(db.conn)
        finally:
            src.close()
        db.conn.executescript(SCHEMA)
    return db


def _name_index(cfg: Config, db: BotDB) -> tuple[dict[str, set[int]], dict[int, tuple[str, str | None]]]:
    """name form -> contact ids; contact id -> (name, username) for db contacts and cards."""
    index: dict[str, set[int]] = defaultdict(set)
    known: dict[int, tuple[str, str | None]] = {}
    for c in db.list_contacts():
        known[c.tg_id] = (c.name, c.username)
        for n in (c.name, c.username or ""):
            for f in name_forms(n):
                index[f].add(c.tg_id)
    for cid in kb.list_cards(cfg.paths):
        doc = kb.load_card(cfg.paths, cid)
        if doc is None:
            continue
        names = [str(doc.meta.get("name") or "")] + [str(a) for a in (doc.meta.get("aliases") or [])]
        known.setdefault(cid, (names[0] or str(cid), None))
        for n in names:
            for f in name_forms(n):
                index[f].add(cid)
    return index, known


def _known_keys(plans: list[ChatPlan], state: ImportState, db: BotDB,
                rep: Report) -> tuple[dict[int, str], set[int]]:
    """Keys of chats already imported before: ({id(plan): key}, {id(plan) to skip}).

    Folder numbers (chat_0042) are assigned anew by every export, so they never identify a chat.
    A chat is known by message ids already stored for a key; if it shares none, by a name that
    only it and one still parked key have, provided it continues that chat (an export of newer
    messages only). A chat whose ids belong to several keys, or a key claimed by several chats,
    is skipped and reported: writing it would mix conversations."""
    keys: dict[int, str] = {}
    skipped: set[int] = set()
    claims: dict[str, list[ChatPlan]] = defaultdict(list)
    for p in plans:
        hits = [k for k in db.import_keys_with_messages(m.msg_id for m in p.msgs) if k in state.chats]
        if len(hits) > 1:
            skipped.add(id(p))
            rep.conflicts.append(f"{p.entry.name} [{p.entry.folder}] has messages of several imported chats "
                                 f"({', '.join(sorted(hits))}); skipped")
        for k in hits:
            claims[k].append(p)
    for k, ps in claims.items():
        if len(ps) > 1:
            rep.conflicts.append(f"imported chat [{k}] matches several chats of this export "
                                 f"({', '.join(p.entry.folder for p in ps)}); skipped")
            skipped |= {id(p) for p in ps}
    for k, ps in claims.items():
        if id(ps[0]) not in skipped:
            keys[id(ps[0])] = k

    by_form: dict[str, set[str]] = defaultdict(set)
    for k, c in state.chats.items():
        for f in name_forms(c.get("name") or ""):
            by_form[f].add(k)
    export_forms: Counter = Counter(f for p in plans for f in name_forms(p.entry.name))
    for p in plans:
        if id(p) in keys or id(p) in skipped:
            continue
        forms = name_forms(p.entry.name)
        cands = {k for f in forms for k in by_form.get(f, ())}
        if len(cands) != 1 or any(export_forms[f] > 1 for f in forms):
            continue
        k = next(iter(cands))
        old = state.chats[k]
        if k not in claims and not old.get("adopted_by") and p.msgs[0].msg_id > int(old.get("last_msg") or 0):
            keys[id(p)] = k
    return keys, skipped


def _local_minute(ts: datetime) -> datetime:
    return ts.astimezone().replace(tzinfo=None, second=0, microsecond=0)


def _blocks(msgs: list[tgexport.ExportMessage], owners: set[str], fallback_author: str) -> dict[str, list[Block]]:
    by_month: dict[str, list[Block]] = defaultdict(list)
    for m in msgs:
        when = _local_minute(m.ts)
        owner = m.author in owners
        line = HistoryLine(when, m.msg_id, "new", m.author or fallback_author, m.text, owner)
        by_month[when.strftime("%Y-%m")].append(Block(m.msg_id, "new", line.render()))
    return by_month


def _topics_event(paths, p: ChatPlan, folder: Path, contact: str, chat_name: str, aliases: list[str],
                  period: tuple[date, date]) -> dict | None:
    """Fields of an `import_topics` event for the chat's messages dated within `period` (local
    dates, inclusive), or None if it has none. `folder` holds the chat's month files."""
    start, end = period
    sel = [(m.msg_id, _local_minute(m.ts)) for m in p.msgs if start <= _local_minute(m.ts).date() <= end]
    if not sel:
        return None
    ids = [i for i, _ in sel]
    files = [paths.rel(folder / f"{mo}.md") for mo in sorted({w.strftime("%Y-%m") for _, w in sel})]
    return {"contact": contact, "file": files[-1], "msg": max(ids), "chat": p.key, "name": chat_name,
            "aliases": aliases, "first_msg": min(ids), "messages": len(ids),
            "period_from": start.isoformat(), "period_to": end.isoformat(), "files": files,
            "source": "telegram-export"}


def _announce_topics(journal: Journal, rep: Report, fields: dict | None, dry_run: bool) -> None:
    if fields is None:
        return
    rep.topics_events += 1
    if not dry_run:
        f = dict(fields)
        journal.append("import_topics", f.pop("contact"), file=f.pop("file"), msg=f.pop("msg"), **f)


def run(export_dir: Path, cfg: Config, *, dry_run: bool = False, owner_names: list[str] | None = None,
        recent_days: int = 30, as_of: date | None = None, topics_period: tuple[date, date] | None = None,
        out: Callable[[str], None] = print) -> int:
    export_dir = Path(export_dir)
    if topics_period is not None and topics_period[0] > topics_period[1]:
        out(f"--topics-from {topics_period[0]} is after --topics-to {topics_period[1]}.")
        return EXIT_USAGE
    if not tgexport.is_export_dir(export_dir):
        out(f"{export_dir} is not a Telegram Desktop HTML export (expected lists/chats.html and chats/).")
        return EXIT_USAGE
    paths = cfg.paths
    lock = None
    if not dry_run:
        from .bot_app import acquire_lock
        paths.ensure()
        lock = acquire_lock(paths.state_dir / "bot.lock")
        if lock is None:
            out("The bot is running (state/bot.lock is held). Stop it first, then re-run the import.")
            return EXIT_LOCKED
    try:
        return _run(export_dir, cfg, dry_run, owner_names or [], recent_days, as_of, topics_period, out)
    finally:
        if lock is not None:
            from .bot_app import release_lock
            release_lock(lock)


def _run(export_dir: Path, cfg: Config, dry_run: bool, owner_args: list[str], recent_days: int,
         as_of: date | None, topics_period: tuple[date, date] | None, out: Callable[[str], None]) -> int:
    paths = cfg.paths
    rep = Report()
    entries = tgexport.list_chats(export_dir)
    rep.chats_total = len(entries)
    out(f"Reading {len(entries)} chats from {export_dir} …")
    plans: list[ChatPlan] = []
    for e in entries:
        if e.type != "private":
            rep.chats_skipped_type += 1
            continue
        msgs = tgexport.chat_messages(export_dir / "chats" / e.folder)
        if not msgs:
            rep.chats_empty += 1
            continue
        plans.append(ChatPlan(e, msgs))

    owners = list(dict.fromkeys(owner_args)) or detect_owner_names(plans)
    rep.owner_names = owners
    owner_set = set(owners)
    if as_of is None:
        newest = max((m.ts for p in plans for m in p.msgs), default=None)
        as_of = newest.astimezone().date() if newest else date.today()
    rep.as_of = as_of.isoformat()
    if topics_period is not None:
        rep.topics_period = f"{topics_period[0]} .. {topics_period[1]}"

    db = _open_db(cfg, dry_run)
    journal = Journal(paths.journal)
    state = ImportState.load(paths)
    state.data.update(source=str(export_dir), as_of=as_of.isoformat(), recent_days=int(recent_days),
                      owner_names=owners, imported_at=datetime.now().astimezone().isoformat(timespec="seconds"))
    rep.recent_from = str(state.recent_from())
    names, known = _name_index(cfg, db)

    # ---- decide keys and matches -------------------------------------------------------------
    known_keys, skipped = _known_keys(plans, state, db, rep)
    plans = [p for p in plans if id(p) not in skipped]
    used = set(state.chats)
    if import_root(paths).is_dir():
        used |= {d.name for d in import_root(paths).iterdir()}
    name_claims: dict[int, list[ChatPlan]] = defaultdict(list)
    for p in plans:
        key = known_keys.get(id(p))
        if key is None:
            base = slugify(p.entry.name, p.entry.folder.replace("_", "-"))
            key, n = base, 2
            while key in used:
                key, n = f"{base}-{n}", n + 1
            used.add(key)
        p.key = key
        prev = state.chats.get(key, {})
        if prev.get("adopted_by"):
            p.contact_id, p.match = int(prev["adopted_by"]), "previous"
            continue
        hits = db.contacts_with_messages(m.msg_id for m in p.msgs)
        if len(hits) == 1:
            p.contact_id, p.match = next(iter(hits)), "id"
            continue
        if len(hits) > 1:
            p.note = f"message ids of {p.entry.name} [{key}] belong to several contacts {sorted(hits)}; parked"
            rep.conflicts.append(p.note)
            continue
        cands: set[int] = set()
        for n in {p.entry.name, *(m.author for m in p.msgs if m.author not in owner_set)}:
            for f in name_forms(n):
                cands |= names.get(f, set())
        if len(cands) == 1:
            name_claims[next(iter(cands))].append(p)
        elif len(cands) > 1:
            rep.conflicts.append(f"{p.entry.name} [{key}] matches several contacts by name {sorted(cands)}; parked")
    taken = {p.contact_id for p in plans if p.contact_id is not None}
    for cid, ps in name_claims.items():
        if cid in taken:                    # already matched exactly by message id
            continue
        if len(ps) == 1:
            ps[0].contact_id, ps[0].match = cid, "name"
        else:
            rep.conflicts.append(f"contact {cid} matches several chats by name "
                                 f"({', '.join(p.key for p in ps)}); all parked")

    # ---- write --------------------------------------------------------------------------------
    for p in plans:
        chat_name = p.entry.name or p.key
        aliases = sorted({m.author for m in p.msgs if m.author and m.author not in owner_set} - {chat_name})
        prev = state.chats.get(p.key, {})
        info = {"folder": p.entry.folder, "name": chat_name, "aliases": aliases,
                "first_msg": p.msgs[0].msg_id, "last_msg": p.msgs[-1].msg_id,
                "first_ts": p.msgs[0].ts.timestamp(), "last_ts": p.msgs[-1].ts.timestamp(),
                "messages": len(p.msgs),
                "adopted_by": prev.get("adopted_by"), "adopted_at": prev.get("adopted_at"),
                "match": prev.get("match"), "seq": prev.get("seq"),
                "pending_seq": prev.get("pending_seq"), "pending_msg": prev.get("pending_msg")}
        info["recent"] = state.is_recent(info)
        by_month = _blocks(p.msgs, owner_set, chat_name)
        rows = [(m.msg_id, m.ts.timestamp(), m.author in owner_set) for m in p.msgs]
        if not dry_run:
            db.conn.execute("BEGIN")
            db.add_import_msgs(p.key, rows)
            db.conn.execute("COMMIT")

        if p.contact_id is None:
            rep.parked += 1
            rep.recent_parked += int(info["recent"])
            for month, blocks in by_month.items():
                added = merge_blocks(import_root(paths) / p.key / f"{month}.md", blocks,
                                     month_header(None, chat_name, None, month), dry_run=dry_run)
                rep.messages_written += len(added)
            state.chats[p.key] = info
            window = [(m.msg_id, _local_minute(m.ts).strftime("%Y-%m")) for m in p.msgs]
            if dry_run:
                f = pending_event_fields(state, paths, p.key, info, window)
                rep.pending_events += int(f is not None and int(info.get("pending_msg") or 0) < f["msg"])
            elif announce_pending(journal, state, paths, p.key, window) is not None:
                rep.pending_events += 1
            if topics_period is not None:
                _announce_topics(journal, rep, _topics_event(paths, p, import_root(paths) / p.key, "", chat_name,
                                                             aliases, topics_period), dry_run)
            continue

        rep.matched[p.match] += 1
        cid = p.contact_id
        contact = db.get_contact(cid)
        if contact is None:
            name, username = known.get(cid, (chat_name, None))
            contact = db.insert_contact(cid, name, username, cfg.bot.default_mode, None)
            if not dry_run:
                journal.append("contact_new", str(cid), name=name, tg_id=cid)
        # parked by an earlier import: move its lines along, or they would stay behind as a duplicate
        parked = import_root(paths) / p.key
        if parked.is_dir():
            exported = {m.msg_id for m in p.msgs}
            for f in sorted(parked.glob("[0-9][0-9][0-9][0-9]-[0-9][0-9].md")):
                _, blocks = split_file(mdfile.read_text(f) or "")
                by_month.setdefault(f.stem, []).extend(
                    b for b in blocks if b.msg_id is not None and b.msg_id not in exported)
            for blocks in by_month.values():
                blocks.sort(key=lambda b: b.msg_id)
            rows += [r for r in db.import_msgs(p.key) if r[0] not in exported]
        live = db.message_ids(cid)
        files: list[str] = []
        ids: list[int] = []
        for month in sorted(by_month):
            blocks = [b for b in by_month[month] if b.msg_id not in live]
            target = paths.history_file(cid, month)
            added = merge_blocks(target, blocks, month_header(cid, contact.name, contact.username, month),
                                 dry_run=dry_run)
            if added:
                files.append(paths.rel(target))
                ids += [b.msg_id for b in added]
        if parked.is_dir() and not dry_run:
            shutil.rmtree(parked)
        rep.messages_written += len(ids)
        idset = set(ids)
        record_import(db, contact, [r for r in rows if r[0] in idset])
        if ids:
            rep.import_events += 1
            if not dry_run:
                ev = journal.append("import", str(cid), file=files[-1], msg=max(ids),
                                    **import_event_fields(state, p.key, info, ids, files))
                info["seq"] = ev.seq
        if not info["adopted_by"]:
            info.update(adopted_by=str(cid), adopted_at=state.data["imported_at"], match=p.match)
        state.chats[p.key] = info
        if topics_period is not None:
            _announce_topics(journal, rep, _topics_event(paths, p, paths.history_dir / str(cid), str(cid),
                                                         contact.name, aliases, topics_period), dry_run)

    if not dry_run:
        state.save()
        from .history import HistoryStore
        from .index_md import IndexWriter
        IndexWriter(db, paths, HistoryStore(paths), lambda: journal.last_seq, 1).flush()
    db.close()
    for line in rep.lines(dry_run):
        out(line)
    return EXIT_OK


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m secretary.importer",
                                 description="Import a Telegram Desktop HTML export (see agent/IMPORT.md).")
    ap.add_argument("export_dir", type=Path, help="export folder (contains lists/chats.html and chats/)")
    ap.add_argument("-c", "--config", default="config.toml", help="path to config.toml")
    ap.add_argument("--dry-run", action="store_true", help="show what would happen, write nothing")
    ap.add_argument("--owner-name", action="append", default=[],
                    help="your display name as it appears in the export (repeatable; default: detected)")
    ap.add_argument("--recent-days", type=int, default=30,
                    help="window the KB agent summarizes into cards/topics (default 30)")
    ap.add_argument("--as-of", type=date.fromisoformat, default=None,
                    help="end of the recent window, YYYY-MM-DD (default: date of the newest message)")
    ap.add_argument("--topics-from", type=date.fromisoformat, default=None,
                    help="also ask the KB agent to build topics from messages dated on or after YYYY-MM-DD "
                         "(any chat of the export, also ones imported before)")
    ap.add_argument("--topics-to", type=date.fromisoformat, default=None,
                    help="last day of that period, YYYY-MM-DD (default: today)")
    args = ap.parse_args(argv)
    if args.topics_to is not None and args.topics_from is None:
        ap.error("--topics-to needs --topics-from")
    period = (args.topics_from, args.topics_to or date.today()) if args.topics_from else None
    try:
        cfg = load_config(args.config)
    except Exception as e:  # noqa: BLE001
        print(f"Invalid config {args.config}: {e}", file=sys.stderr)
        return EXIT_USAGE
    return run(args.export_dir, cfg, dry_run=args.dry_run, owner_names=args.owner_name,
               recent_days=args.recent_days, as_of=args.as_of, topics_period=period)


if __name__ == "__main__":
    sys.exit(main())
