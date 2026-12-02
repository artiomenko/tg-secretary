"""Parser for a Telegram Desktop **HTML** data export (Settings → Advanced → Export Telegram data).

Pure parsing, no side effects. Layout of an export folder:

    lists/chats.html                       one entry per chat: type label, name, message count
    chats/chat_NNNN/messages.html          first page (oldest messages), then messages2.html, ...

The HTML carries no Telegram user ids. Message ids (`<div class="message ..." id="message123">`)
are the account's private-chat message ids, the same ids the bot sees in Business updates.
See agent/CONTRACT.md §11.
"""
from __future__ import annotations

import html
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from pathlib import Path
from typing import Iterator

_VOID = frozenset({"br", "img", "meta", "link", "hr", "input", "source", "wbr", "area", "base", "col"})
_TITLE_TS = re.compile(r"(\d{2})\.(\d{2})\.(\d{4}) (\d{2}):(\d{2}):(\d{2})(?: UTC([+-])(\d{2}):(\d{2}))?")
_DURATION = re.compile(r"^(?:(\d+):)?(\d{1,2}):(\d{2})\b")
_PAGE = re.compile(r"^messages(\d*)\.html$")


# ---- tiny DOM ---------------------------------------------------------------------------------

@dataclass
class Node:
    tag: str
    attrs: dict[str, str] = field(default_factory=dict)
    children: list["Node | str"] = field(default_factory=list)

    @property
    def classes(self) -> set[str]:
        return set((self.attrs.get("class") or "").split())

    def has(self, *names: str) -> bool:
        cls = self.classes
        return all(n in cls for n in names)

    def elements(self) -> Iterator["Node"]:
        for c in self.children:
            if isinstance(c, Node):
                yield c

    def child(self, *names: str) -> "Node | None":
        """First direct child element having all the given classes."""
        for c in self.elements():
            if c.has(*names):
                return c
        return None

    def find(self, *names: str) -> "Node | None":
        """First descendant element (depth-first) having all the given classes."""
        for c in self.elements():
            if c.has(*names):
                return c
            hit = c.find(*names)
            if hit is not None:
                return hit
        return None

    def text(self) -> str:
        """Visible text: <br> becomes a newline, tags are dropped."""
        out: list[str] = []
        for c in self.children:
            if isinstance(c, str):
                out.append(c)
            elif c.tag == "br":
                out.append("\n")
            else:
                out.append(c.text())
        return "".join(out)

    def own_text(self) -> str:
        """Only the direct text children (e.g. a from_name without its nested date span)."""
        return "".join(c for c in self.children if isinstance(c, str))


class _TreeBuilder(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.root = Node("#root")
        self._stack = [self.root]

    def handle_starttag(self, tag, attrs):
        node = Node(tag, {k: (v or "") for k, v in attrs})
        self._stack[-1].children.append(node)
        if tag not in _VOID:
            self._stack.append(node)

    def handle_startendtag(self, tag, attrs):
        self._stack[-1].children.append(Node(tag, {k: (v or "") for k, v in attrs}))

    def handle_endtag(self, tag):
        if tag in _VOID:
            return
        for i in range(len(self._stack) - 1, 0, -1):     # tolerate unclosed inner tags
            if self._stack[i].tag == tag:
                del self._stack[i:]
                return

    def handle_data(self, data):
        self._stack[-1].children.append(data)


def parse_html(text: str) -> Node:
    b = _TreeBuilder()
    b.feed(text)
    b.close()
    return b.root


# ---- data ---------------------------------------------------------------------------------------

@dataclass
class ChatEntry:
    folder: str          # e.g. "chat_0003"
    name: str            # chat display name (as saved in the owner's contacts)
    type: str            # "private", "group", "channel", ... (label shown by Telegram Desktop)
    count: int           # message count from the list (informational)


@dataclass
class ExportMessage:
    msg_id: int
    ts: datetime         # timezone-aware
    author: str          # display name of the sender as exported ("" if unknown)
    text: str            # rendered per CONTRACT §3 (media tags, forwards)
    forwarded_from: str | None = None
    reply_to: int | None = None


def _clean(text: str) -> str:
    lines = [ln.strip() for ln in html.unescape(text).replace("\r", "").split("\n")]
    while lines and not lines[0]:
        lines.pop(0)
    while lines and not lines[-1]:
        lines.pop()
    return "\n".join(lines)


def _one_line(text: str) -> str:
    return " ".join(html.unescape(text).split())


def parse_title_ts(title: str) -> datetime | None:
    """'25.12.2024 15:21:45 UTC+01:00' -> aware datetime (no offset -> local time)."""
    m = _TITLE_TS.search(title or "")
    if not m:
        return None
    d, mo, y, h, mi, s = (int(x) for x in m.group(1, 2, 3, 4, 5, 6))
    try:
        if m.group(7):
            off = timedelta(hours=int(m.group(8)), minutes=int(m.group(9)))
            tz = timezone(off if m.group(7) == "+" else -off)
            return datetime(y, mo, d, h, mi, s, tzinfo=tz)
        return datetime(y, mo, d, h, mi, s).astimezone()
    except ValueError:
        return None


def _duration(status: str) -> str | None:
    """'00:59, 1.1 MB' -> '0:59' (same format as ingest._duration)."""
    m = _DURATION.match((status or "").strip())
    if not m:
        return None
    secs = int(m.group(1) or 0) * 3600 + int(m.group(2)) * 60 + int(m.group(3))
    return f"{secs // 60}:{secs % 60:02d}"


def _media_tag(wrap: Node) -> str:
    """Media block -> CONTRACT §3 tag (same vocabulary as secretary/ingest.message_text)."""
    poll = wrap.find("media_poll")
    if poll is not None:
        q = poll.find("question")
        return f"[poll {_one_line(q.text())}]" if q is not None else "[poll]"
    media = wrap.find("media")
    if media is None:
        if wrap.find("sticker") is not None:
            return "[sticker]"
        if wrap.find("video_file_wrap") is not None:
            return "[video]"
        if wrap.find("animated_wrap") is not None:
            return "[animation]"
        if wrap.find("photo_wrap") is not None:
            return "[photo]"
        return "[message]"
    title_node, status_node = media.find("title"), media.find("status")
    title = _one_line(title_node.text()) if title_node is not None else ""
    status = _one_line(status_node.text()) if status_node is not None else ""
    cls = media.classes
    if "media_photo" in cls:
        return "[sticker]" if title.casefold() == "sticker" else "[photo]"
    if "media_voice_message" in cls:
        dur = _duration(status)
        return f"[voice {dur}]" if dur else "[voice]"
    if "media_video" in cls:
        low = title.casefold()
        if low == "video message":
            return "[video note]"
        if low == "animation":
            return "[animation]"
        return "[video]"
    if "media_audio_file" in cls:
        return f"[audio {title}]" if title else "[audio]"
    if "media_file" in cls:
        return f"[document {title}]" if title else "[document]"
    if "media_location" in cls or "media_live_location" in cls or "media_venue" in cls:
        return "[location]"
    if "media_contact" in cls:                     # never the phone number (status line)
        return f"[contact {title}]" if title else "[contact]"
    if "media_call" in cls:
        return f"[call {status}]" if status else "[call]"
    return "[message]"


def _content(body: Node) -> str:
    """Text and/or media tag of a message body (or of a forwarded body)."""
    text_node = body.child("text")
    text = _clean(text_node.text()) if text_node is not None else ""
    wrap = body.child("media_wrap")
    if wrap is None:
        return text
    tag = _media_tag(wrap)
    return f"{tag} {text}" if text else tag


def parse_messages(page: Node, last_author: str = "") -> tuple[list[ExportMessage], str]:
    """Messages of one page in page order. `last_author` carries the sender into 'joined'
    messages (Telegram omits from_name for consecutive messages of the same sender), also across
    pages. Returns (messages, author of the last message)."""
    out: list[ExportMessage] = []
    history = page.find("history")
    if history is None:
        return out, last_author
    for node in history.elements():
        if not node.has("message") or node.has("service"):
            continue
        raw_id = (node.attrs.get("id") or "").removeprefix("message")
        if not raw_id.isdigit():
            continue
        body = node.child("body")
        if body is None:
            continue
        date = body.child("date")
        ts = parse_title_ts(date.attrs.get("title", "")) if date is not None else None
        if ts is None:
            continue
        name_node = body.child("from_name")
        if name_node is not None:
            last_author = _one_line(name_node.own_text())
        reply_to = None
        reply = body.child("reply_to")
        if reply is not None:
            m = re.search(r"go_to_message(\d+)", " ".join(
                c.attrs.get("href", "") for c in reply.elements()))
            reply_to = int(m.group(1)) if m else None
        fwd = body.child("forwarded", "body")
        forwarded_from = None
        if fwd is not None:
            src = fwd.child("from_name")
            forwarded_from = _one_line(src.own_text()) if src is not None else ""
            text = _content(fwd)
            prefix = f"[forwarded from {forwarded_from}]" if forwarded_from else "[forwarded]"
            text = f"{prefix} {text}" if text else prefix
        else:
            text = _content(body) or "[message]"
        out.append(ExportMessage(int(raw_id), ts, last_author, text, forwarded_from, reply_to))
    return out, last_author


# ---- export folder ---------------------------------------------------------------------------

def read_text(path: Path) -> str:
    return path.read_text(encoding="utf-8", errors="replace")


def list_chats(export_dir: Path) -> list[ChatEntry]:
    """Entries of lists/chats.html (in list order)."""
    root = parse_html(read_text(Path(export_dir) / "lists" / "chats.html"))
    out: list[ChatEntry] = []

    def walk(n: Node) -> None:
        for c in n.elements():
            if c.tag == "a" and c.has("entry"):
                m = re.search(r"chats/(chat_[^/]+)/messages", c.attrs.get("href", ""))
                if not m:
                    continue
                info, name, details = c.find("info"), c.find("name"), c.find("details_entry")
                count_m = re.search(r"\d+", details.text() if details is not None else "")
                out.append(ChatEntry(
                    folder=m.group(1),
                    name=_one_line(name.text()) if name is not None else "",
                    type=_one_line(info.text()).casefold() if info is not None else "",
                    count=int(count_m.group(0)) if count_m else 0))
            else:
                walk(c)

    walk(root)
    return out


def chat_pages(chat_dir: Path) -> list[Path]:
    """messages.html, messages2.html, ... in page order."""
    pages = []
    for p in Path(chat_dir).iterdir():
        m = _PAGE.match(p.name)
        if m:
            pages.append((int(m.group(1) or 1), p))
    return [p for _, p in sorted(pages)]


def chat_messages(chat_dir: Path) -> list[ExportMessage]:
    """All messages of a chat, sorted by id, duplicates dropped."""
    seen: dict[int, ExportMessage] = {}
    last_author = ""
    for page in chat_pages(chat_dir):
        msgs, last_author = parse_messages(parse_html(read_text(page)), last_author)
        for m in msgs:
            seen[m.msg_id] = m
    return [seen[k] for k in sorted(seen)]


def is_export_dir(path: Path) -> bool:
    return (Path(path) / "lists" / "chats.html").is_file() and (Path(path) / "chats").is_dir()
