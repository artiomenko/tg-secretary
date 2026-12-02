"""History files: history/<id>/<YYYY-MM>.md.  [INTERFACE — implemented by agent B]

Format: agent/CONTRACT.md §3. Bot-owned, append-only (header written once per file).
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import yaml

from .common import mdfile
from .common.config import Paths

log = logging.getLogger(__name__)

OWNER_AUTHOR = "Me"
CONTACT_FALLBACK_AUTHOR = "Contact"
_COLON_SUBSTITUTE = "꞉"     # MODIFIER LETTER COLON, looks like ':' but never ends the author
_KIND_TAG = {"new": "", "edit": " (edited)", "delete": " (deleted)"}
_TAG_KIND = {None: "new", "edited": "edit", "deleted": "delete"}
_LINE_RE = re.compile(
    r"^- (\d{4}-\d{2}-\d{2} \d{2}:\d{2}) #m(\d+)(?: \((edited|deleted)\))?"
    r"(?: \*\*(.*?):\*\*(?: (.*))?)?\s*$"
)
_MONTH_RE = re.compile(r"^\d{4}-\d{2}$")


def _clean_author(author: str) -> str:
    return " ".join(author.split())


def contact_author(name: str | None) -> str:
    """Author label for a contact's line (CONTRACT §3): whitespace collapsed, '*' removed, ':'
    replaced by U+A789; a name equal to 'Me' (case-insensitive) becomes 'Me (contact)', an empty
    one 'Contact'. Only real owner lines are rendered as exactly 'Me'."""
    text = _clean_author((name or "").replace("*", " ").replace(":", _COLON_SUBSTITUTE))
    if not text:
        return CONTACT_FALLBACK_AUTHOR
    if text.casefold() == OWNER_AUTHOR.casefold():
        return f"{OWNER_AUTHOR} (contact)"
    return text


@dataclass
class HistoryLine:
    ts: datetime            # naive local time, minute precision
    msg_id: int
    kind: str               # "new" | "edit" | "delete"
    author: str             # "" for delete
    text: str               # "" for delete; multi-line text uses '\n'
    from_owner: bool        # author == "Me"

    def render(self) -> str:
        """`- YYYY-MM-DD HH:MM #m<id> [(edited)|(deleted)] **author:** text` + continuation lines
        indented by two spaces; ends with '\\n'."""
        head = f"- {self.ts:%Y-%m-%d %H:%M} #m{int(self.msg_id)}{_KIND_TAG[self.kind]}"
        if self.kind == "delete":
            return head + "\n"
        author = OWNER_AUTHOR if self.from_owner else contact_author(self.author)
        text = (self.text or "").replace("\r\n", "\n").replace("\r", "\n")
        first, *rest = text.split("\n")
        out = f"{head} **{author}:**"
        if first:
            out += " " + first
        out += "\n"
        for line in rest:
            out += "  " + line + "\n"
        return out


@dataclass
class Message:
    """Effective message after applying edits/deletes."""
    msg_id: int
    ts: datetime            # time of the original message
    author: str
    text: str               # latest edited text
    from_owner: bool
    edited: bool


def _strip_frontmatter(lines: list[str]) -> list[str]:
    if lines and lines[0].strip() == "---":
        for i in range(1, len(lines)):
            if lines[i].strip() == "---":
                return lines[i + 1:]
    return lines


def parse_lines(text: str) -> list[HistoryLine]:
    """Parse a history file body (frontmatter allowed and ignored); tolerant of garbage lines."""
    raw = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    out: list[HistoryLine] = []
    cur: HistoryLine | None = None
    pending_blank = 0
    for line in _strip_frontmatter(raw):
        m = _LINE_RE.match(line)
        if m:
            pending_blank = 0
            try:
                ts = datetime.strptime(m.group(1), "%Y-%m-%d %H:%M")
            except ValueError:
                cur = None
                continue
            kind = _TAG_KIND[m.group(3)]
            if kind == "delete":
                cur = HistoryLine(ts, int(m.group(2)), "delete", "", "", False)
            else:
                author = m.group(4) or ""
                cur = HistoryLine(ts, int(m.group(2)), kind, author, m.group(5) or "", author == OWNER_AUTHOR)
            out.append(cur)
            continue
        if cur is not None and cur.kind != "delete":
            if line.startswith("  "):
                cur.text += "\n" * (pending_blank + 1) + line[2:]
                pending_blank = 0
                continue
            if line == "":
                pending_blank += 1          # blank line whose indentation was stripped by an editor
                continue
        cur = None                           # garbage line ends the current message
        pending_blank = 0
    return out


def _resolve(lines: list[HistoryLine]) -> tuple[list[Message], set[int]]:
    """Resolved messages + ids that have an original ('new') line among `lines`."""
    msgs: dict[int, Message] = {}
    has_new: set[int] = set()
    for ln in lines:
        if ln.kind == "delete":
            msgs.pop(ln.msg_id, None)
            continue
        old = msgs.get(ln.msg_id)
        if ln.kind == "new":
            has_new.add(ln.msg_id)
            if old is None:
                msgs[ln.msg_id] = Message(ln.msg_id, ln.ts, ln.author, ln.text, ln.from_owner, False)
            else:                            # duplicate 'new' line: keep original time, latest text
                old.text, old.author, old.from_owner = ln.text, ln.author, ln.from_owner
        else:  # edit
            if old is None:                  # original is in an older (unread) file or predates history
                msgs[ln.msg_id] = Message(ln.msg_id, ln.ts, ln.author, ln.text, ln.from_owner, True)
            else:
                old.text, old.edited = ln.text, True
                if ln.author:
                    old.author, old.from_owner = ln.author, ln.from_owner
    return sorted(msgs.values(), key=lambda m: m.msg_id), has_new


def resolve(lines: list[HistoryLine]) -> list[Message]:
    """Apply edits/deletes (latest line per id wins; delete removes); ordered by msg_id."""
    return _resolve(lines)[0]


class HistoryStore:
    def __init__(self, paths: Paths):
        self.paths = paths
        self._known_files: set[Path] = set()

    def file_for(self, contact_id: int, when: datetime) -> Path:
        """paths.history_file(contact_id, when.strftime('%Y-%m'))."""
        return self.paths.history_file(contact_id, when.strftime("%Y-%m"))

    def append(self, contact_id: int, line: HistoryLine, *, name: str, username: str | None,
               tg_id: int | None = None) -> Path:
        """Append a line to the month file of line.ts; create the file with frontmatter
        (tg_id, name, username, month) if new; tg_id defaults to contact_id. Returns the file path."""
        path = self.file_for(contact_id, line.ts)
        text = line.render()
        if path not in self._known_files:
            if not path.exists() or path.stat().st_size == 0:
                meta = {"tg_id": int(contact_id if tg_id is None else tg_id), "name": name, "username": username, "month": line.ts.strftime("%Y-%m")}
                header = yaml.safe_dump(meta, sort_keys=False, allow_unicode=True, default_flow_style=False)
                text = f"---\n{header}---\n" + text
            self._known_files.add(path)
        mdfile.append_text(path, text)
        return path

    def months(self, contact_id: int) -> list[str]:
        """Existing month keys 'YYYY-MM' for a contact, ascending."""
        d = self.paths.history_dir / str(contact_id)
        try:
            return sorted(p.stem for p in d.iterdir() if p.suffix == ".md" and _MONTH_RE.match(p.stem))
        except (FileNotFoundError, NotADirectoryError):
            return []

    def _read_month(self, contact_id: int, month: str) -> list[HistoryLine]:
        path = self.paths.history_file(contact_id, month)
        try:
            return parse_lines(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return []
        except (OSError, UnicodeDecodeError) as e:
            log.warning("cannot read %s: %s", path, e)
            return []

    def _collect(self, contact_id: int, *, after_id: int, need: int | None,
                 months: list[str] | None = None) -> list[Message]:
        """Read month files newest-first until either `need` messages with id > after_id are
        certain to be known, or older files cannot contain ids > after_id."""
        keys = sorted(months) if months is not None else self.months(contact_id)
        lines: list[HistoryLine] = []
        result: list[Message] = []
        for month in reversed(keys):
            chunk = self._read_month(contact_id, month)
            new_ids = [ln.msg_id for ln in chunk if ln.kind == "new"]
            if chunk and all(ln.msg_id <= after_id for ln in chunk):
                break                        # nothing newer here, and older files are older still
            lines = chunk + lines
            msgs, has_new = _resolve(lines)
            result = [m for m in msgs if m.msg_id > after_id]
            # message ids grow over time: older files hold only originals with smaller ids
            if after_id and new_ids and min(new_ids) <= after_id:
                break
            if need is not None and sum(1 for m in result if m.msg_id in has_new) >= need:
                break
        return result

    def messages(self, contact_id: int, *, after_id: int = 0, months: list[str] | None = None) -> list[Message]:
        """Resolved messages with msg_id > after_id. Reads month files newest-first and stops
        once a whole file contains only ids <= after_id (so it never reads full history when
        after_id is recent). `months` restricts which files are read."""
        return self._collect(contact_id, after_id=after_id, need=None, months=months)

    def tail(self, contact_id: int, *, after_id: int = 0, cap: int = 30, fallback: int = 10) -> list[Message]:
        """Messages for reply context: if after_id > 0 -> the last `cap` messages with id > after_id;
        if after_id == 0 (no summary yet) -> the last `max(cap, fallback)` messages.
        Reads the minimum number of month files (newest first)."""
        n = cap if after_id > 0 else max(cap, fallback)
        if n <= 0:
            return []
        return self._collect(contact_id, after_id=after_id, need=n)[-n:]

    def last(self, contact_id: int, n: int) -> list[Message]:
        """Last n resolved messages (reads newest month files first, stops when enough)."""
        if n <= 0:
            return []
        return self._collect(contact_id, after_id=0, need=n)[-n:]
