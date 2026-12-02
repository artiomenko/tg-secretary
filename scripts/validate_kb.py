#!/usr/bin/env python3
"""Validate the agent-owned knowledge base in a secretary data folder.

Usage:
    python scripts/validate_kb.py <data_dir> [--before <data_dir_snapshot>]

Checks the rules of agent/CONTRACT.md (contact cards, topic files, TOPICS.md,
state/agent.json). With --before, also checks that owner-written `## Profile`
sections are preserved byte-for-byte and that bot/owner-owned files were not touched.

Exit code 0 when valid; 1 with one `path: message` line per error otherwise.
Stdlib + PyYAML only; deliberately independent of the `secretary` package.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import sys
from pathlib import Path

import yaml

# contact id = decimal Telegram user id (no sign, no leading zeros)
CONTACT_ID_RE = re.compile(r"^-?[1-9][0-9]*$")      # groups (CONTRACT §12) are negative
# topic slugs: [a-z0-9-] words; Windows reserved device names (con, prn, aux, nul, com1-9, lpt1-9) are invalid
SLUG_RE = re.compile(r"^(?!(?:con|prn|aux|nul|com[1-9]|lpt[1-9])$)[a-z0-9]+(?:-[a-z0-9]+)*$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
HIST_LINE_RE = re.compile(r"^- \d{4}-\d{2}-\d{2} \d{2}:\d{2} #m(\d+)\b")
OPEN_ITEM_RE = re.compile(r"^- \[( |x)\] \S")
RECENT_RE = re.compile(r"^- (\d{4}-\d{2}-\d{2})\b")

CARD_SECTIONS = ["Profile", "Key facts", "Open items", "Summary", "Recent"]
TOPIC_SECTIONS = ["Summary", "Decisions", "Open items", "Timeline"]
TOPIC_STATUSES = {"active", "waiting", "done"}
TOPICS_HEADER = ["Topic", "Slug", "Status", "Contacts", "Updated"]
CONTRACT_VERSION = 2

MAX_KEY_FACTS = 30
MAX_SUMMARY_WORDS = 150
MAX_RECENT = 5

COMMENT_RE = re.compile(r"<!--.*?-->", re.S)


class Doc:
    """A markdown file split into YAML frontmatter and `## ` sections."""

    def __init__(self, meta: dict, preamble: str, sections: list[tuple[str, str]]):
        self.meta = meta
        self.preamble = preamble
        self.sections = sections  # [(heading, raw body)] in file order

    def body(self, name: str) -> str | None:
        for heading, text in self.sections:
            if heading == name:
                return text
        return None


class ParseError(Exception):
    pass


def read_text(path: Path) -> str:
    data = path.read_bytes()
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as e:
        raise ParseError(f"not valid UTF-8 ({e})") from None


def parse_doc(text: str) -> Doc:
    if not text.startswith("---\n"):
        raise ParseError("missing YAML frontmatter (file must start with '---')")
    end = text.find("\n---\n", 3)
    if end == -1:
        raise ParseError("unterminated YAML frontmatter")
    try:
        meta = yaml.safe_load(text[4:end + 1])
    except yaml.YAMLError as e:
        raise ParseError(f"invalid YAML frontmatter: {e}".replace("\n", " ")) from None
    if not isinstance(meta, dict):
        raise ParseError("frontmatter is not a mapping")
    rest = text[end + 5:]
    preamble: list[str] = []
    headings: list[str] = []
    bodies: list[list[str]] = []
    for line in rest.splitlines(keepends=True):
        if line.startswith("## "):
            headings.append(line[3:].strip())
            bodies.append([])
        elif bodies:
            bodies[-1].append(line)
        else:
            preamble.append(line)
    return Doc(meta, "".join(preamble), [(h, "".join(b)) for h, b in zip(headings, bodies)])


def bullets(body: str) -> list[str]:
    """Top-level bullet lines (continuation lines indented by spaces are ignored)."""
    return [ln.rstrip() for ln in body.splitlines() if ln.startswith("- ")]


def is_date(value) -> bool:
    if isinstance(value, dt.datetime):
        return False
    if isinstance(value, dt.date):
        return True
    if isinstance(value, str) and DATE_RE.match(value):
        try:
            dt.date.fromisoformat(value)
            return True
        except ValueError:
            return False
    return False


def is_int(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def is_str_list(value) -> bool:
    return isinstance(value, list) and all(isinstance(x, str) for x in value)


def id_str(value) -> str | None:
    """A contact id from YAML/JSON (int or digit string) as its canonical string, else None."""
    if is_int(value):
        value = str(value)
    if isinstance(value, str) and CONTACT_ID_RE.match(value):
        return value
    return None


class Validator:
    def __init__(self, root: Path, before: Path | None = None, agent_state: dict | None = None):
        self.root = root
        self.before = before
        # validate this state instead of reading state/agent.json (kb_pass.py checks before writing)
        self.agent_state = agent_state
        self.errors: list[str] = []
        self.journal_names: dict[str, str] = {}   # contact id -> latest contact_new/rename name
        self.pending_names: dict[str, str] = {}   # imported chat key -> latest import_pending name

    # ------------------------------------------------------------ helpers
    def err(self, path: Path | str, msg: str) -> None:
        if isinstance(path, Path):
            try:
                path = path.relative_to(self.root).as_posix()
            except ValueError:
                path = path.as_posix()
        self.errors.append(f"{path}: {msg}")

    def check_sections(self, path: Path, doc: Doc, required: list[str]) -> None:
        if doc.preamble.strip():
            self.err(path, "unexpected text between frontmatter and the first '## ' section")
        found = [h for h, _ in doc.sections]
        for name in required:
            if name not in found:
                self.err(path, f"missing section '{name}'")
        for name in found:
            if name not in required:
                self.err(path, f"unexpected section '{name}'")
        dupes = {h for h in found if found.count(h) > 1}
        for name in sorted(dupes):
            self.err(path, f"duplicate section '{name}'")
        present = [h for h in found if h in required]
        expected = [h for h in required if h in present]
        if not dupes and present != expected:
            self.err(path, f"sections out of order: expected {', '.join(required)}")

    def check_summary(self, path: Path, doc: Doc) -> None:
        body = doc.body("Summary")
        if body is None:
            return
        words = len(COMMENT_RE.sub(" ", body).split())
        if words > MAX_SUMMARY_WORDS:
            self.err(path, f"Summary has {words} words (max {MAX_SUMMARY_WORDS})")

    def check_open_items(self, path: Path, doc: Doc) -> None:
        body = doc.body("Open items")
        if body is None:
            return
        for line in bullets(body):
            if not OPEN_ITEM_RE.match(line):
                self.err(path, f"Open items bullet must start with '- [ ] ' or '- [x] ': {line[:60]!r}")

    # ------------------------------------------------------------ data
    def load_journal(self) -> int:
        path = self.root / "journal.jsonl"
        if not path.exists():
            return 0
        max_seq = 0
        prev = 0
        try:
            text = read_text(path)
        except ParseError as e:
            self.err(path, str(e))
            return 0
        for n, line in enumerate(text.splitlines(), 1):
            if not line.strip():
                continue
            try:
                obj = json.loads(line)
                seq = obj["seq"]
            except (ValueError, KeyError, TypeError):
                self.err(path, f"line {n}: not a JSON object with 'seq'")
                continue
            if not is_int(seq):
                self.err(path, f"line {n}: seq is not an integer")
                continue
            if seq != prev + 1:
                self.err(path, f"line {n}: seq {seq} does not follow {prev}")
            if isinstance(obj, dict) and obj.get("event") in ("contact_new", "rename")                     and isinstance(obj.get("contact"), str) and isinstance(obj.get("name"), str):
                self.journal_names[obj["contact"]] = obj["name"]
            if isinstance(obj, dict) and obj.get("event") == "import_pending"                     and isinstance(obj.get("chat"), str) and isinstance(obj.get("name"), str):
                self.pending_names[obj["chat"]] = obj["name"]
            if isinstance(obj, dict) and obj.get("event") == "import_pending":
                if obj.get("contact") != "" or not isinstance(obj.get("chat"), str)                         or not SLUG_RE.match(obj.get("chat") or ""):
                    self.err(path, f"line {n}: import_pending needs contact \"\" and a chat key")
                if not isinstance(obj.get("file"), str) or not is_int(obj.get("msg"))                         or not is_int(obj.get("first_msg")) or not is_date(obj.get("recent_from")):
                    self.err(path, f"line {n}: import_pending needs 'file', 'msg', 'first_msg', 'recent_from'")
            if isinstance(obj, dict) and obj.get("event") == "import_topics":
                c = obj.get("contact")
                if not (c == "" or (isinstance(c, str) and c.isdigit())) or not isinstance(obj.get("chat"), str)                         or not SLUG_RE.match(obj.get("chat") or ""):
                    self.err(path, f"line {n}: import_topics needs contact \"\" or a numeric id, and a chat key")
                if not isinstance(obj.get("file"), str) or not is_int(obj.get("msg"))                         or not is_int(obj.get("first_msg")) or not is_date(obj.get("period_from"))                         or not is_date(obj.get("period_to")) or not isinstance(obj.get("files"), list):
                    self.err(path, f"line {n}: import_topics needs 'file', 'msg', 'first_msg', 'period_from', "
                                   f"'period_to', 'files'")
                if c == "" and isinstance(obj.get("chat"), str) and isinstance(obj.get("name"), str):
                    self.pending_names[obj["chat"]] = obj["name"]
            if isinstance(obj, dict) and obj.get("event") == "import":
                if not (isinstance(obj.get("contact"), str) and obj["contact"].isdigit()):
                    self.err(path, f"line {n}: import event needs a numeric 'contact' string")
                if not isinstance(obj.get("file"), str) or not is_int(obj.get("msg")) \
                        or not is_int(obj.get("first_msg")):
                    self.err(path, f"line {n}: import event needs 'file', 'msg' and 'first_msg'")
                rf = obj.get("recent_from")
                if rf is not None and not is_date(rf):
                    self.err(path, f"line {n}: import event 'recent_from' must be YYYY-MM-DD or null")
            prev = seq
            max_seq = max(max_seq, seq)
        return max_seq

    def history_info(self, cid: str) -> tuple[int, set[int]]:
        """(max message id, set of tg_ids) over history/<id>/*.md."""
        max_id = 0
        tg_ids: set[int] = set()
        folder = self.root / "history" / cid
        if not folder.is_dir():
            return 0, tg_ids
        for f in sorted(folder.glob("*.md")):
            try:
                text = read_text(f)
            except ParseError:
                continue
            if text.startswith("---\n"):
                end = text.find("\n---\n", 3)
                if end != -1:
                    try:
                        meta = yaml.safe_load(text[4:end + 1]) or {}
                        if isinstance(meta, dict) and is_int(meta.get("tg_id")):
                            tg_ids.add(meta["tg_id"])
                    except yaml.YAMLError:
                        pass
            for line in text.splitlines():
                m = HIST_LINE_RE.match(line)
                if m:
                    max_id = max(max_id, int(m.group(1)))
        return max_id, tg_ids

    # ------------------------------------------------------------ checks
    def check_card(self, path: Path, topic_slugs: set[str]) -> tuple[int | None, Doc | None]:
        try:
            doc = parse_doc(read_text(path))
        except ParseError as e:
            self.err(path, str(e))
            return None, None
        m = doc.meta
        cid = path.stem
        if not CONTACT_ID_RE.match(cid):
            self.err(path, f"invalid contact id '{cid}' (card file name must be <telegram user id>.md)")
        if not is_int(m.get("tg_id")):
            self.err(path, "frontmatter 'tg_id' missing or not an integer")
        elif CONTACT_ID_RE.match(cid) and str(m["tg_id"]) != cid:
            self.err(path, f"frontmatter tg_id {m['tg_id']} does not match the file name '{cid}'")
        if not isinstance(m.get("name"), str) or not m.get("name", "").strip():
            self.err(path, "frontmatter 'name' missing or not a non-empty string")
        elif cid in self.journal_names and m["name"] != self.journal_names[cid]:
            self.err(path, f"name {m['name']!r} differs from the name in the journal "
                           f"{self.journal_names[cid]!r} (keep names as written; put other "
                           f"spellings in aliases)")
        st = m.get("summarized_through")
        if not is_int(st) or st < 0:
            self.err(path, "frontmatter 'summarized_through' missing or not a non-negative integer")
            st = None
        if not is_date(m.get("updated")):
            self.err(path, "frontmatter 'updated' missing or not a YYYY-MM-DD date")
        for key in ("aliases", "tags", "topics"):
            if key in m and m[key] is not None and not is_str_list(m[key]):
                self.err(path, f"frontmatter '{key}' must be a list of strings")
        topics = m.get("topics") or []
        if is_str_list(topics):
            for t in topics:
                if not SLUG_RE.match(t):
                    self.err(path, f"invalid topic slug '{t}' in topics")
                elif t not in topic_slugs:
                    self.err(path, f"unknown topic slug '{t}' (no kb/topics/{t}.md)")

        self.check_sections(path, doc, CARD_SECTIONS)

        facts = doc.body("Key facts")
        if facts is not None:
            items = bullets(facts)
            if len(items) > MAX_KEY_FACTS:
                self.err(path, f"Key facts has {len(items)} bullets (max {MAX_KEY_FACTS})")
            seen: set[str] = set()
            for line in items:
                key = " ".join(COMMENT_RE.sub("", line).lower().split())
                if key in seen:
                    self.err(path, f"duplicate Key facts bullet: {line[:60]!r}")
                seen.add(key)
        self.check_open_items(path, doc)
        self.check_summary(path, doc)

        recent = doc.body("Recent")
        if recent is not None:
            items = bullets(recent)
            if len(items) > MAX_RECENT:
                self.err(path, f"Recent has {len(items)} entries (max {MAX_RECENT})")
            dates = []
            for line in items:
                rm = RECENT_RE.match(line)
                if not rm:
                    self.err(path, f"Recent entry must start with a date '- YYYY-MM-DD': {line[:60]!r}")
                else:
                    dates.append(rm.group(1))
            if dates != sorted(dates):
                self.err(path, "Recent entries must be in date order, newest last")

        if st is not None:
            max_id, tg_ids = self.history_info(cid)
            if st > max_id:
                self.err(path, f"summarized_through {st} is beyond the last history message id {max_id}")
            if tg_ids and is_int(m.get("tg_id")) and m["tg_id"] not in tg_ids:
                self.err(path, f"tg_id {m['tg_id']} does not match history tg_id {sorted(tg_ids)}")
        return st, doc

    def check_topic(self, path: Path, card_ids: set[str]) -> dict | None:
        try:
            doc = parse_doc(read_text(path))
        except ParseError as e:
            self.err(path, str(e))
            return None
        m = doc.meta
        slug = path.stem
        if not SLUG_RE.match(slug):
            self.err(path, f"invalid topic slug '{slug}'")
        if not isinstance(m.get("title"), str) or not m.get("title", "").strip():
            self.err(path, "frontmatter 'title' missing or not a non-empty string")
        if m.get("status") not in TOPIC_STATUSES:
            self.err(path, f"frontmatter 'status' must be one of {sorted(TOPIC_STATUSES)}")
        contacts = m.get("contacts")
        if not isinstance(contacts, list):
            self.err(path, "frontmatter 'contacts' missing or not a list of contact ids")
        else:
            for c in contacts:
                cid = id_str(c)
                if cid is None:
                    self.err(path, f"invalid contact id '{c}' in contacts")
                elif cid not in card_ids:
                    self.err(path, f"unknown contact id '{cid}' (no kb/contacts/{cid}.md)")
        pending = m.get("pending_chats")
        if pending is not None:
            if not isinstance(pending, list):
                self.err(path, "frontmatter 'pending_chats' must be a list of imported chat keys")
            else:
                known = self.import_chat_keys()
                for k in pending:
                    if not isinstance(k, str) or not SLUG_RE.match(k):
                        self.err(path, f"invalid imported chat key '{k}' in pending_chats")
                    elif known is not None and k not in known:
                        self.err(path, f"pending_chats key '{k}' is not in state/import.json")
        if not is_date(m.get("updated")):
            self.err(path, "frontmatter 'updated' missing or not a YYYY-MM-DD date")
        self.check_sections(path, doc, TOPIC_SECTIONS)
        self.check_summary(path, doc)
        self.check_open_items(path, doc)
        return m

    def check_topics_index(self, topics: dict[str, dict]) -> None:
        path = self.root / "kb" / "TOPICS.md"
        if not path.exists():
            if topics:
                self.err(path, "missing (topic files exist)")
            return
        try:
            text = read_text(path)
        except ParseError as e:
            self.err(path, str(e))
            return
        rows = [ln.strip() for ln in text.splitlines() if ln.strip().startswith("|")]
        if not rows:
            self.err(path, "no table found")
            return
        header = [c.strip() for c in rows[0].strip("|").split("|")]
        if header != TOPICS_HEADER:
            self.err(path, f"table header must be | {' | '.join(TOPICS_HEADER)} |")
            return
        listed: list[tuple[str, str]] = []
        for row in rows[2:]:
            cells = [c.strip() for c in row.strip("|").split("|")]
            if len(cells) != len(TOPICS_HEADER):
                self.err(path, f"malformed row: {row[:60]!r}")
                continue
            listed.append((cells[1], cells[4]))
        slugs = [s for s, _ in listed]
        for s in sorted(set(topics) - set(slugs)):
            self.err(path, f"topic '{s}' is not listed")
        for s in sorted(set(slugs) - set(topics)):
            self.err(path, f"lists '{s}' but kb/topics/{s}.md does not exist")
        for s in sorted({s for s in slugs if slugs.count(s) > 1}):
            self.err(path, f"topic '{s}' listed more than once")
        dates = [d for _, d in listed]
        if dates != sorted(dates, reverse=True):
            self.err(path, "rows must be sorted by Updated, newest first")
        for s, d in listed:
            meta = topics.get(s)
            if meta and is_date(meta.get("updated")) and str(meta["updated"]) != d:
                self.err(path, f"row '{s}' Updated {d} != topic file updated {meta['updated']}")

    def load_agent_state(self, max_seq: int) -> dict | None:
        path = self.root / "state" / "agent.json"
        if self.agent_state is not None:
            state = json.loads(json.dumps(self.agent_state))   # a copy: checks below may prune it
        elif not path.exists():
            return None
        else:
            try:
                state = json.loads(read_text(path))
            except (ValueError, ParseError) as e:
                self.err(path, f"invalid JSON: {e}")
                return None
        if not isinstance(state, dict):
            self.err(path, "must be a JSON object")
            return None
        if state.get("version") != CONTRACT_VERSION or not is_int(state.get("version")):
            self.err(path, f"'version' must be {CONTRACT_VERSION}")
        seq = state.get("journal_seq")
        if not is_int(seq) or seq < 0:
            self.err(path, "'journal_seq' missing or not a non-negative integer")
        elif seq > max_seq:
            self.err(path, f"journal_seq {seq} is beyond the last journal seq {max_seq}")
        contacts = state.get("contacts")
        if not isinstance(contacts, dict):
            self.err(path, "'contacts' missing or not an object")
            state["contacts"] = {}
        else:
            for cid, v in list(contacts.items()):
                if not CONTACT_ID_RE.match(cid):
                    self.err(path, f"invalid contact id '{cid}' (keys must be telegram user ids)")
                if not isinstance(v, dict) or not is_int(v.get("summarized_through")) or v["summarized_through"] < 0:
                    self.err(path, f"contacts.{cid}.summarized_through missing or not a non-negative integer")
                    contacts.pop(cid)
        upd = state.get("updated")
        try:
            if not isinstance(upd, str):
                raise ValueError
            dt.datetime.fromisoformat(upd.replace("Z", "+00:00"))
        except ValueError:
            self.err(path, "'updated' missing or not an ISO-8601 timestamp")
        return state

    def check_tmp_leftovers(self) -> None:
        for sub in ("kb", "state"):
            base = self.root / sub
            if base.is_dir():
                for f in base.rglob("*.tmp"):
                    self.err(f, "leftover temporary file (interrupted atomic write?)")

    # ------------------------------------------------------------ --before
    def snapshot_files(self, root: Path, rel_paths: list[str]) -> dict[str, bytes]:
        out: dict[str, bytes] = {}
        for rel in rel_paths:
            p = root / rel
            if p.is_file():
                out[rel] = p.read_bytes()
            elif p.is_dir():
                for f in sorted(p.rglob("*")):
                    if f.is_file():
                        out[f.relative_to(root).as_posix()] = f.read_bytes()
        return out

    def check_against_before(self, cards: dict[str, Doc | None], state: dict | None) -> None:
        assert self.before is not None
        before, after = self.before, self.root
        owned = {"history": "bot-owned", "journal.jsonl": "bot-owned", "INDEX.md": "bot-owned",
                 "kb/_owner.md": "owner-owned"}
        for rel, owner in owned.items():
            a = self.snapshot_files(before, [rel])
            b = self.snapshot_files(after, [rel])
            for k in sorted(set(a) | set(b)):
                if k not in b:
                    self.err(k, f"{owner} file removed")
                elif k not in a:
                    self.err(k, f"{owner} file added by the agent")
                elif a[k] != b[k]:
                    self.err(k, f"{owner} file changed")

        bdir = before / "kb" / "contacts"
        if bdir.is_dir():
            for f in sorted(bdir.glob("*.md")):
                rel = f"kb/contacts/{f.name}"
                if f.stem not in cards:
                    self.err(rel, "contact card removed")
                    continue
                new = cards[f.stem]
                try:
                    old = parse_doc(read_text(f))
                except ParseError:
                    continue
                if new is None:
                    continue
                if old.body("Profile") is not None and old.body("Profile") != new.body("Profile"):
                    self.err(rel, "Profile section changed (must be preserved byte-for-byte)")
                ost, nst = old.meta.get("summarized_through"), new.meta.get("summarized_through")
                if is_int(ost) and is_int(nst) and nst < ost:
                    self.err(rel, f"summarized_through went backwards ({ost} -> {nst})")

        bstate_path = before / "state" / "agent.json"
        if state and bstate_path.exists():
            try:
                bstate = json.loads(bstate_path.read_text(encoding="utf-8"))
                bseq, aseq = bstate.get("journal_seq"), state.get("journal_seq")
                if is_int(bseq) and is_int(aseq) and aseq < bseq:
                    self.err("state/agent.json", f"journal_seq went backwards ({bseq} -> {aseq})")
            except (ValueError, AttributeError):
                pass

    # ------------------------------------------------------------ main
    def import_chat_keys(self) -> set[str] | None:
        """Chat keys of state/import.json, or None if there is none (or it is unreadable)."""
        try:
            data = json.loads(read_text(self.root / "state" / "import.json"))
            return set(data["chats"])
        except (OSError, ParseError, ValueError, KeyError, TypeError):
            return None

    def check_import_state(self) -> None:
        """state/import.json (CONTRACT §11): parses; adopted chats have a contact history folder,
        parked chats a history/_import/<key>/ folder."""
        path = self.root / "state" / "import.json"
        if not path.exists():
            return
        try:
            data = json.loads(read_text(path))
        except (ParseError, ValueError) as e:
            self.err(path, f"not valid JSON: {e}")
            return
        if not isinstance(data, dict) or data.get("version") != 1 or not isinstance(data.get("chats"), dict):
            self.err(path, "expected {'version': 1, 'chats': {...}}")
            return
        for key, chat in data["chats"].items():
            if not isinstance(chat, dict):
                self.err(path, f"chats.{key} is not an object")
                continue
            adopted = chat.get("adopted_by")
            if adopted:
                if not (self.root / "history" / str(adopted)).is_dir():
                    self.err(path, f"chats.{key} adopted by {adopted} but history/{adopted}/ is missing")
            elif not (self.root / "history" / "_import" / key).is_dir():
                self.err(path, f"chats.{key} is not adopted but history/_import/{key}/ is missing")

    def run(self) -> list[str]:
        root = self.root
        if not root.is_dir():
            self.err(str(root), "data_dir does not exist")
            return self.errors
        contacts_dir = root / "kb" / "contacts"
        topics_dir = root / "kb" / "topics"
        card_files = sorted(contacts_dir.glob("*.md")) if contacts_dir.is_dir() else []
        topic_files = sorted(topics_dir.glob("*.md")) if topics_dir.is_dir() else []
        card_ids = {f.stem for f in card_files}
        topic_slugs = {f.stem for f in topic_files}

        max_seq = self.load_journal()

        cards: dict[str, Doc | None] = {}
        card_st: dict[str, int | None] = {}
        for f in card_files:
            st, doc = self.check_card(f, topic_slugs)
            cards[f.stem] = doc
            card_st[f.stem] = st

        topics: dict[str, dict] = {}
        for f in topic_files:
            meta = self.check_topic(f, card_ids)
            if meta is not None:
                topics[f.stem] = meta
        self.check_topics_index(topics)

        state = self.load_agent_state(max_seq)
        state_contacts = (state or {}).get("contacts") or {}
        for cid, st in card_st.items():
            path = f"kb/contacts/{cid}.md"
            if cid not in state_contacts:
                if state is not None or (st or 0) > 0:
                    self.err(path, "contact missing from state/agent.json contacts")
            elif st is not None and state_contacts[cid]["summarized_through"] != st:
                self.err(path, f"summarized_through {st} != state/agent.json value "
                               f"{state_contacts[cid]['summarized_through']}")
        for cid in sorted(set(state_contacts) - set(card_st)):
            self.err("state/agent.json", f"contacts.{cid} has no card kb/contacts/{cid}.md")

        self.check_import_state()
        self.check_tmp_leftovers()
        if self.before is not None:
            self.check_against_before(cards, state)
        return self.errors


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Validate the secretary knowledge base (agent/CONTRACT.md).")
    ap.add_argument("data_dir", type=Path)
    ap.add_argument("--before", type=Path, default=None,
                    help="snapshot of the data folder taken before the agent pass")
    args = ap.parse_args(argv)
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # Cyrillic paths on Windows consoles
    except (AttributeError, ValueError):
        pass
    if args.before is not None and not args.before.is_dir():
        print(f"{args.before}: --before snapshot does not exist", file=sys.stderr)
        return 1
    errors = Validator(args.data_dir, args.before).run()
    if errors:
        for e in errors:
            print(e)
        return 1
    print("OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
