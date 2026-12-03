"""Owner DM commands and Q&A.  [implemented by agent G]

Only messages in a private chat with from_user.id == cfg.telegram.owner_id are handled; others get no reply.
Commands (names resolved with NameResolver over db contacts + card aliases; ambiguous -> list choices):
  /start, /help       command list
  /status             connections (enabled, can_reply), paused flag, #contacts, open drafts,
                      journal seq vs agent seq + agent state age (warn if > 1h behind)
  /who <name>         card: name, mode, tags, topics, Summary, Key facts (≤10), Open items, Recent
                      (+ "no card yet — N unsummarized messages" if missing)
  /topic <name>       topic file summary/decisions/open items (resolve over topic slugs/titles)
  /topics             first 30 rows of kb/TOPICS.md
  /find <query>       top 8 FTS hits: "path › section" + snippet
  /open [name]        open items (all cards, or one)
  /brief <name>       LLM 5-line briefing (packer.build_brief)
  /mode <name> <draft|auto|ignore>   db update + journal mode_change + index dirty
  /pause, /resume     global pause of drafting/auto replies (ingestion continues)
  /sync [name]        journal sync_request for one or all contacts with unsummarized messages
  /digest             same as the daily digest: activity in last 24h, open drafts, unsummarized counts, open items
  /reindex            fts.rebuild() in a worker thread and report count
  /imports [name]     parked chats from a Telegram export (CONTRACT §11), recent first
  /link <key> <name>  adopt a parked chat into a contact (adoption.Adopter.adopt, match "manual")
  /unlink <name>      undo the contact's last adoption while the KB agent has not processed it
Free text (not a reply to a draft): Q&A. If cfg.llm.tools: llm.chat_tools with tools
  search_kb(query, contact?), get_contact(name, section?), get_topic(name, section?),
  list_open_items(contact?), recent_messages(name, n≤30)
  else packer.build_qa + llm.chat. Errors -> short message.
Messages are sent as plain text (no parse_mode) split into ≤ 4000-char chunks.
"""
from __future__ import annotations

import asyncio
import contextlib
import functools
import logging
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable

from aiogram import Bot, F, Router
from aiogram.filters import Command, CommandObject
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from . import __version__, kb, updates
from .app_context import AppContext
from .common import mdfile
from .common.config import MODES
from .common.llm import ToolsUnsupported
from .adoption import name_forms
from .common.slug import Match, NameResolver

log = logging.getLogger(__name__)

CHUNK = 4000
TOOL_MAX = 3000
WHO_FACTS = 10
DIGEST_ITEMS = 15
TOPICS_ROWS = 30
AGENT_STALE_SECONDS = 3600
AMBIGUOUS_DELTA = 5
IMPORTS_ROWS = 30

HELP = """Secretary commands:
/status — connection, pause flag, drafts, KB agent lag
/who <name> — contact card
/topic <name> — topic summary, decisions, open items
/topics — topic index
/find <query> — search the knowledge base
/open [name] — open items (all contacts or one)
/brief <name> — short briefing before a call
/mode <name> draft|auto|ignore — reply mode for a contact or group (groups: draft|ignore)
/groups — groups I watch, and a button to add me to one
/pause, /resume — stop / resume drafting and auto-replies
/sync [name] — ask the KB agent to refresh a contact now
/digest — last 24 h activity, open drafts and items
/reindex — rebuild the search index
/imports [name] — imported chats not yet linked to a contact
/link <key> <contact> — link an imported chat to a contact
/unlink <contact> — undo the last link (before the KB agent processed it)
Anything else is a question about your chats and KB."""

QA_SYSTEM = """You are the owner's personal secretary. You answer the owner's questions about their \
Telegram business chats and their knowledge base (contact cards in kb/contacts/, topic files in kb/topics/, \
raw chat history in history/). Use the tools to look things up before answering; do not guess.
Rules:
- Be concise: a few short lines or bullets, plain text (no Markdown tables or headings).
- Answer in the language the owner used for the question{lang}.
- Contacts are identified by their Telegram user id (files kb/contacts/<id>.md, history/<id>/); \
call people by name, not by id.
- Cite the file paths you used, e.g. (kb/contacts/123456789.md).
- If the information is not in the KB or history, say so plainly; never invent facts, dates or commitments.
- "Me" in history is the owner.
Today is {today}.
Known contacts: {contacts}"""


class UserError(Exception):
    """Message shown to the owner as-is (bad arguments, unknown name, ambiguity)."""


# ---- text helpers -------------------------------------------------------------------------------

def chunk_text(text: str, limit: int = CHUNK) -> list[str]:
    """Split into pieces ≤ limit, preferring newline (then space) boundaries."""
    text = text or ""
    out: list[str] = []
    while len(text) > limit:
        cut = text.rfind("\n", 0, limit + 1)
        if cut < limit // 2:
            cut = text.rfind(" ", 0, limit + 1)
        if cut < limit // 2:
            cut = limit
        out.append(text[:cut].rstrip())
        text = text[cut:].lstrip("\n")
    if text.strip() or not out:
        out.append(text)
    return [c for c in out if c.strip()] or ["(empty)"]


def _clip(text: str, limit: int = TOOL_MAX) -> str:
    return text if len(text) <= limit else text[:limit - 15].rstrip() + "\n…(truncated)"


def _age(seconds: float) -> str:
    seconds = max(0, int(seconds))
    if seconds < 60:
        return f"{seconds}s"
    m = seconds // 60
    if m < 60:
        return f"{m}m"
    h, m = divmod(m, 60)
    if h < 48:
        return f"{h}h {m}m" if m else f"{h}h"
    return f"{h // 24}d {h % 24}h"


def _parse_iso(value: str) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.astimezone()          # naive -> local time
    return dt


def _fmt_ts(ts: float) -> str:
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M") if ts else "—"


def _as_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        return [str(v) for v in value if v is not None and str(v).strip()]
    return [str(value)] if str(value).strip() else []


def _bullets_clean(doc: mdfile.MdDoc, section: str) -> list[str]:
    return [kb.strip_comment(b) for b in doc.bullets(section)]


def _find_section(doc: mdfile.MdDoc, name: str) -> str | None:
    want = name.strip().lstrip("#").strip().casefold()
    for k in doc.sections:
        if k.casefold() == want:
            return k
    for k in doc.sections:
        if want and want in k.casefold():
            return k
    return None


# ---- name resolution ----------------------------------------------------------------------------

@dataclass
class Resolved:
    key: int | str      # contact id (int) for contacts, topic slug (str) for topics
    label: str          # display name / topic title

    @property
    def contact_id(self) -> int:
        return int(self.key)

    @property
    def slug(self) -> str:
        """Topic slug (topics only)."""
        return str(self.key)


def _pick(matches: list[Match], query: str, what: str, labels: dict[Any, str]) -> Resolved:
    if not matches:
        raise UserError(f"No {what} matching “{query}”.")
    top = matches[0]
    if len(matches) > 1:
        second = matches[1]
        both_exact = top.score >= 100 and second.score >= 100
        close = top.score < 100 and top.score - second.score < AMBIGUOUS_DELTA
        if both_exact or close:
            cands = [m for m in matches if top.score - m.score < AMBIGUOUS_DELTA]
            names = ", ".join(f"{labels.get(m.key, m.key)} ({m.key})" for m in cands)
            raise UserError(f"Did you mean: {names}?")
    return Resolved(top.key, labels.get(top.key, str(top.key)))


def card_ids(app: AppContext) -> list[int]:
    """Contact ids that have a card (non-numeric card file names are ignored)."""
    out: list[int] = []
    for k in kb.list_cards(app.cfg.paths):
        try:
            out.append(int(k))
        except (TypeError, ValueError):
            log.warning("ignoring card with a non-numeric name: %s", k)
    return out


def contact_labels(app: AppContext) -> dict[int, str]:
    """contact id -> display name (db name first, else the card `name`, else the id)."""
    labels = {c.tg_id: c.name for c in app.db.list_contacts()}
    for cid in card_ids(app):
        if cid not in labels:
            try:
                doc = kb.load_card(app.cfg.paths, cid)
            except Exception:  # noqa: BLE001
                doc = None
            labels[cid] = str(doc.meta.get("name") or cid) if doc is not None else str(cid)
    return labels


def name_id(label: str, contact_id: int) -> str:
    """`Name (id)` as shown to the owner."""
    return f"{label} ({contact_id})"


class Names:
    """Resolvers built fresh per command (small data, always current)."""

    def __init__(self, app: AppContext):
        self.app = app
        paths = app.cfg.paths
        entries: dict[int | str, list[str]] = {}
        self.contact_labels: dict[int | str, str] = {}
        for c in app.db.list_contacts():
            entries.setdefault(c.tg_id, []).extend([c.name, *([c.username] if c.username else [])])
            self.contact_labels[c.tg_id] = c.name
        for cid in card_ids(app):
            try:
                doc = kb.load_card(paths, cid)
            except Exception as e:  # noqa: BLE001 - a broken card must not break resolution
                log.warning("cannot read card %s: %s", cid, e)
                doc = None
            names = entries.setdefault(cid, [])
            if doc is not None:
                if doc.meta.get("name"):
                    names.append(str(doc.meta["name"]))
                    self.contact_labels.setdefault(cid, str(doc.meta["name"]))
                names.extend(_as_list(doc.meta.get("aliases")))
            self.contact_labels.setdefault(cid, str(cid))
        self.contacts = NameResolver(entries)

        topic_entries: dict[int | str, list[str]] = {}
        self.topic_labels: dict[int | str, str] = {}
        for slug in kb.list_topics(paths):
            try:
                doc = kb.load_topic(paths, slug)
            except Exception as e:  # noqa: BLE001
                log.warning("cannot read topic %s: %s", slug, e)
                doc = None
            title = str(doc.meta.get("title")) if doc is not None and doc.meta.get("title") else slug
            topic_entries[slug] = [title]
            self.topic_labels[slug] = title
        self.topics = NameResolver(topic_entries)

    def contact(self, query: str) -> Resolved:
        query = (query or "").strip()
        if not query:
            raise UserError("Give a contact name.")
        return _pick(self.contacts.resolve(query, limit=5), query, "contact", self.contact_labels)

    def topic(self, query: str) -> Resolved:
        query = (query or "").strip()
        if not query:
            raise UserError("Give a topic name.")
        return _pick(self.topics.resolve(query, limit=5), query, "topic", self.topic_labels)


# ---- shared formatting --------------------------------------------------------------------------

def _contact_header(app: AppContext, contact_id: int, label: str) -> str:
    c = app.db.get_contact(contact_id)
    head = name_id(label, contact_id)
    if c is not None and c.username:
        head += f" · @{c.username}"
    return head


def _unsummarized(app: AppContext, contact_id: int, card: mdfile.MdDoc | None = None) -> int:
    return app.db.count_after(contact_id, kb.summarized_through(app.cfg.paths, contact_id, card))


def format_who(app: AppContext, contact_id: int, label: str) -> str:
    paths = app.cfg.paths
    c = app.db.get_contact(contact_id)
    card = kb.load_card(paths, contact_id)
    lines = [_contact_header(app, contact_id, label), f"Mode: {c.mode if c else '— (no chat recorded)'}"]
    if c is not None:
        lines.append(f"Last message: {_fmt_ts(c.last_msg_ts)}")
    if card is None:
        lines.append(f"No card yet — {app.db.count_after(contact_id, 0)} unsummarized messages.")
        return "\n".join(lines)
    tags, topics = _as_list(card.meta.get("tags")), _as_list(card.meta.get("topics"))
    if tags:
        lines.append("Tags: " + ", ".join(tags))
    if topics:
        lines.append("Topics: " + ", ".join(topics))
    n = _unsummarized(app, contact_id, card)
    if n:
        lines.append(f"Unsummarized messages: {n}")
    summary = card.get("Summary").strip()
    if summary:
        lines += ["", "Summary:", " ".join(summary.split())]
    facts = _bullets_clean(card, "Key facts")
    if facts:
        lines += ["", "Key facts:"] + [f"• {f}" for f in facts[:WHO_FACTS]]
        if len(facts) > WHO_FACTS:
            lines.append(f"  … +{len(facts) - WHO_FACTS} more")
    items = kb.open_items(card)
    lines += ["", "Open items:"] + ([f"☐ {i}" for i in items] or ["(none)"])
    recent = _bullets_clean(card, "Recent")
    if recent:
        lines += ["", "Recent:"] + [f"• {r}" for r in recent]
    lines += ["", f"({paths.rel(paths.card(contact_id))})"]
    return "\n".join(lines)


def format_topic(app: AppContext, slug: str, label: str, section: str | None = None) -> str:
    paths = app.cfg.paths
    doc = kb.load_topic(paths, slug)
    if doc is None:
        return f"Topic {slug}: file not found."
    meta = doc.meta
    lines = [f"{label} · {slug}",
             f"Status: {meta.get('status', '?')} · updated {meta.get('updated', '?')}"]
    contacts = _as_list(meta.get("contacts"))
    if contacts:
        labels = contact_labels(app)
        shown = []
        for raw in contacts:
            try:
                cid = int(raw)
            except ValueError:
                shown.append(raw)
                continue
            shown.append(name_id(labels.get(cid, str(cid)), cid))
        lines.append("Contacts: " + ", ".join(shown))
    pending = _as_list(meta.get("pending_chats"))
    if pending:
        st = app.adopter.state() if app.adopter is not None else None
        chats = st.chats if st is not None else {}
        lines.append("Imported chats not linked yet: " + ", ".join(
            f"{chats.get(k, {}).get('name') or k} [{k}]" for k in pending) + " (/link <key> <name>)")
    if section:
        key = _find_section(doc, section)
        if key is None:
            lines.append(f"No section “{section}”. Sections: {', '.join(doc.sections)}")
        else:
            lines += ["", f"{key}:", doc.get(key)]
    else:
        summary = doc.get("Summary").strip()
        if summary:
            lines += ["", "Summary:", " ".join(summary.split())]
        decisions = _bullets_clean(doc, "Decisions")
        if decisions:
            lines += ["", "Decisions:"] + [f"• {d}" for d in decisions]
        items = kb.open_items(doc)
        lines += ["", "Open items:"] + ([f"☐ {i}" for i in items] or ["(none)"])
    lines += ["", f"({paths.rel(paths.topic(slug))})"]
    return "\n".join(lines)


def collect_open_items(app: AppContext, contact_id: int | None = None) -> list[tuple[int, str, str]]:
    """(contact id, contact label, item) for one card or all cards (cards ordered by db activity first)."""
    paths = app.cfg.paths
    if contact_id is not None:
        ids = [int(contact_id)]
    else:
        order = [c.tg_id for c in app.db.list_contacts()]
        cards = card_ids(app)
        have, known = set(cards), set(order)
        ids = [i for i in order if i in have] + [i for i in cards if i not in known]
    names = {c.tg_id: c.name for c in app.db.list_contacts()}
    out = []
    for cid in ids:
        card = kb.load_card(paths, cid)
        if card is None:
            continue
        label = str(card.meta.get("name") or names.get(cid) or cid)
        out.extend((cid, label, item) for item in kb.open_items(card))
    return out


def format_open(app: AppContext, contact_id: int | None = None, label: str | None = None) -> str:
    items = collect_open_items(app, contact_id)
    if contact_id is not None:
        who = name_id(label or str(contact_id), contact_id)
        if kb.load_card(app.cfg.paths, contact_id) is None:
            return f"{who}: no card yet."
        if not items:
            return f"{who}: no open items."
        return f"Open items — {who}:\n" + "\n".join(f"☐ {i}" for _, _, i in items)
    if not items:
        return "No open items."
    lines: list[str] = []
    current = None
    for cid, lab, item in items:
        if cid != current:
            if lines:
                lines.append("")
            lines.append(f"{name_id(lab, cid)}:")
            current = cid
        lines.append(f"☐ {item}")
    return "\n".join(lines)


def format_messages(msgs: list) -> str:
    out = []
    for m in msgs:
        text = (m.text or "").replace("\n", " ")
        out.append(f"[{m.ts:%Y-%m-%d %H:%M}] {m.author}: {text}{' (edited)' if m.edited else ''}")
    return "\n".join(out)


def format_status(app: AppContext) -> str:
    db, paths = app.db, app.cfg.paths
    lines = [f"Paused: {'yes ⏸' if db.paused else 'no'}"]
    conns = db.list_connections()
    if conns:
        lines.append("Business connections:")
        for c in conns:
            state = "enabled" if c.is_enabled else "DISABLED"
            reply = "can reply" if c.can_reply else "NO reply rights"
            lines.append(f"• {c.id} (user {c.user_id}): {state}, {reply}")
    else:
        lines.append("Business connections: none — add the bot in Telegram Business → Chatbots.")
    contacts = db.list_contacts()
    groups = sum(1 for c in contacts if c.is_group)
    lines.append(f"Contacts: {len(contacts) - groups} · groups: {groups}")
    lines.append(f"Open drafts: {len(db.open_drafts())}")
    state = kb.read_agent_state(paths)
    jseq = app.journal.last_seq
    lag = max(0, jseq - state.journal_seq)
    lines.append(f"Journal seq {jseq} · agent seq {state.journal_seq} (lag {lag})")
    updated = _parse_iso(state.updated)
    age = None
    if updated is not None:
        age = (datetime.now(timezone.utc) - updated).total_seconds()
        lines.append(f"KB agent last update {_age(age)} ago ({state.updated})")
    else:
        lines.append("KB agent last update: never")
    if lag > 0 and (age is None or age > AGENT_STALE_SECONDS):
        lines.append(f"⚠️ KB agent is behind by {lag} journal events and has not updated for "
                     f"{_age(age) if age is not None else 'ever'} — is it running?")
    lines.append(f"Version: v{__version__}")
    upd = updates.status_line(app)
    if upd:
        lines.append(upd)
    return "\n".join(lines)


async def build_digest(app: AppContext) -> str:
    """Text for /digest and the daily digest."""
    db, paths = app.db, app.cfg.paths
    now = time.time()
    lines = [f"📋 Digest {datetime.now():%Y-%m-%d %H:%M}"]
    if db.paused:
        lines.append("⏸ Drafting is paused (/resume to restart).")
    upd = updates.status_line(app)
    if upd:
        lines.append(upd)
    active =[c for c in db.list_contacts() if c.last_msg_ts and now - c.last_msg_ts <= 86400]
    lines += ["", "Activity (last 24 h):"]
    if active:
        for c in active:
            n = _unsummarized(app, c.tg_id)
            lines.append(f"• {name_id(c.name, c.tg_id)}: last {_fmt_ts(c.last_msg_ts)}, {n} unsummarized")
    else:
        lines.append("(no messages)")
    drafts = db.open_drafts()
    lines += ["", f"Open drafts: {len(drafts)}"]
    if drafts:
        names = {c.tg_id: c.name for c in db.list_contacts()}
        for d in drafts[:10]:
            lines.append(f"• {name_id(names.get(d.contact_id, str(d.contact_id)), d.contact_id)}: {d.status}")
    items = collect_open_items(app)
    lines += ["", "Open items:"]
    if items:
        for _, label, item in items[:DIGEST_ITEMS]:
            lines.append(f"☐ {label}: {item}")
        if len(items) > DIGEST_ITEMS:
            lines.append(f"… +{len(items) - DIGEST_ITEMS} more (/open)")
    else:
        lines.append("(none)")
    return "\n".join(lines)


def format_imports(app: AppContext, query: str = "") -> str:
    st = app.adopter.state() if app.adopter is not None else None
    if st is None:
        return "No Telegram export has been imported (see agent/IMPORT.md)."
    pending = st.pending()
    linked = len(st.chats) - len(pending)
    rows = list(pending.items())
    q = " ".join(query.split()).casefold()
    if q:
        qf = name_forms(q) | {q}
        rows = [(k, c) for k, c in rows
                if q in k or any(any(f in form for f in qf)
                                 for n in [c.get("name") or "", *(c.get("aliases") or [])] for form in name_forms(n))]
    rows.sort(key=lambda kc: (not st.is_recent(kc[1]), -float(kc[1].get("last_ts") or 0)))
    window = st.recent_from()
    lines = [f"Imported chats: {len(st.chats)} · linked {linked} · waiting {len(pending)}"
             + (f" · recent window from {window}" if window else "")]
    if not rows:
        lines.append("No matching unlinked chats." if q else "All imported chats are linked.")
        return "\n".join(lines)
    for k, c in rows[:IMPORTS_ROWS]:
        last = _fmt_ts(float(c.get("last_ts") or 0))[:10]
        aka = [a for a in (c.get("aliases") or []) if a != c.get("name")][:2]
        lines.append(f"{'★ ' if st.is_recent(c) else '• '}{c.get('name')} [{k}] — {c.get('messages', 0)} msgs, "
                     f"last {last}" + (f" (aka {', '.join(aka)})" if aka else ""))
    if len(rows) > IMPORTS_ROWS:
        lines.append(f"… +{len(rows) - IMPORTS_ROWS} more (/imports <name> to filter)")
    lines.append("★ = active in the recent window. Link: /link <key> <contact name>")
    return "\n".join(lines)


# ---- Q&A tools ----------------------------------------------------------------------------------

def _fn(name: str, desc: str, props: dict[str, Any], required: list[str]) -> dict[str, Any]:
    return {"type": "function", "function": {
        "name": name, "description": desc,
        "parameters": {"type": "object", "properties": props, "required": required}}}


_S = {"type": "string"}
TOOLS: list[dict[str, Any]] = [
    _fn("search_kb", "Full-text search over contact cards, topic files and chat history. Returns "
        "'path › section: snippet' lines.",
        {"query": {**_S, "description": "keywords"},
         "contact": {**_S, "description": "optional contact name to restrict the search"}}, ["query"]),
    _fn("get_contact", "Contact card (profile, key facts, open items, summary, recent) and reply mode.",
        {"name": {**_S, "description": "contact name, alias or @username"},
         "section": {**_S, "description": "optional section: Profile, Key facts, Open items, Summary, Recent"}},
        ["name"]),
    _fn("get_topic", "Topic file (summary, decisions, open items, timeline).",
        {"name": {**_S, "description": "topic title or slug"},
         "section": {**_S, "description": "optional section: Summary, Decisions, Open items, Timeline"}},
        ["name"]),
    _fn("list_open_items", "Unchecked open items of all contacts or of one contact.",
        {"contact": {**_S, "description": "optional contact name"}}, []),
    _fn("recent_messages", "Last n raw chat messages with a contact (newest last).",
        {"name": {**_S, "description": "contact name"},
         "n": {"type": "integer", "description": "number of messages, 1-30", "default": 10}}, ["name"]),
]


class QATools:
    def __init__(self, app: AppContext):
        self.app = app
        self.names = Names(app)

    def _contact(self, name: str) -> Resolved | str:
        try:
            return self.names.contact(name)
        except UserError as e:
            return str(e)

    def search_kb(self, query: str, contact: str | None = None) -> str:
        scopes = None
        if contact:
            r = self._contact(contact)
            if isinstance(r, str):
                return r
            key = str(r.contact_id)
            scopes = [("contact", key), ("history", key)]
        hits = self.app.fts.search(query, scopes=scopes, limit=8)
        if not hits:
            return "No matches."
        return _clip("\n".join(f"{h.path} › {h.section}: {' '.join(h.snippet.split())}" for h in hits))

    def get_contact(self, name: str, section: str | None = None) -> str:
        r = self._contact(name)
        if isinstance(r, str):
            return r
        paths = self.app.cfg.paths
        cid = r.contact_id
        c = self.app.db.get_contact(cid)
        head = f"name: {r.label}; id: {cid}; mode: {c.mode if c else 'unknown'}; " \
               f"unsummarized messages: {_unsummarized(self.app, cid)}"
        card = kb.load_card(paths, cid)
        if card is None:
            return head + "\nNo card yet (use recent_messages)."
        path = paths.rel(paths.card(cid))
        if section:
            key = _find_section(card, section)
            if key is None:
                return f"{head}\n{path}: no section {section!r}; sections: {', '.join(card.sections)}"
            return _clip(f"{head}\n{path} › {key}:\n{card.get(key)}")
        return _clip(f"{head}\n{path}:\n{mdfile.render(card)}")

    def get_topic(self, name: str, section: str | None = None) -> str:
        try:
            r = self.names.topic(name)
        except UserError as e:
            return str(e)
        paths = self.app.cfg.paths
        doc = kb.load_topic(paths, r.slug)
        if doc is None:
            return f"Topic {r.slug}: file missing."
        path = paths.rel(paths.topic(r.slug))
        if section:
            key = _find_section(doc, section)
            if key is None:
                return f"{path}: no section {section!r}; sections: {', '.join(doc.sections)}"
            return _clip(f"{path} › {key}:\n{doc.get(key)}")
        return _clip(f"{path}:\n{mdfile.render(doc)}")

    def list_open_items(self, contact: str | None = None) -> str:
        contact_id = None
        if contact:
            r = self._contact(contact)
            if isinstance(r, str):
                return r
            contact_id = r.contact_id
        items = collect_open_items(self.app, contact_id)
        if not items:
            return "No open items."
        paths = self.app.cfg.paths
        return _clip("\n".join(f"{paths.rel(paths.card(cid))}: {name_id(label, cid)}: {i}"
                               for cid, label, i in items))

    def recent_messages(self, name: str, n: int = 10) -> str:
        r = self._contact(name)
        if isinstance(r, str):
            return r
        try:
            n = int(n)
        except (TypeError, ValueError):
            n = 10
        n = max(1, min(30, n))
        cid = r.contact_id
        msgs = self.app.history.last(cid, n)
        if not msgs:
            return f"No messages with {name_id(r.label, cid)}."
        months = self.app.history.months(cid)
        src = f"history/{cid}/{months[-1]}.md" if months else f"history/{cid}/"
        return _clip(f"name: {r.label}; id: {cid}\n{src} (last {len(msgs)}):\n{format_messages(msgs)}")

    def handlers(self) -> dict[str, Callable[..., str]]:
        return {"search_kb": self.search_kb, "get_contact": self.get_contact, "get_topic": self.get_topic,
                "list_open_items": self.list_open_items, "recent_messages": self.recent_messages}


def _qa_system(app: AppContext) -> str:
    hint = app.cfg.bot.language_hint
    contacts = ", ".join(f"{c.name} (id {c.tg_id})" for c in app.db.list_contacts()[:50]) or "(none yet)"
    return QA_SYSTEM.format(lang=f" (default: {hint})" if hint else "",
                            today=datetime.now().strftime("%Y-%m-%d %A"), contacts=contacts)


async def answer_question(app: AppContext, question: str) -> str:
    tools = QATools(app)
    messages = [{"role": "system", "content": _qa_system(app)}, {"role": "user", "content": question}]
    try:
        answer = await app.llm.chat_tools(messages, TOOLS, tools.handlers())
    except ToolsUnsupported as e:
        log.info("tool calling unavailable (%s); using packed Q&A prompt", e)
        contact_id = None
        with contextlib.suppress(UserError):
            # cheap guess: a contact named exactly in the question scopes the fallback prompt
            for word in question.replace(",", " ").replace("?", " ").split():
                if len(word) >= 3:
                    m = tools.names.contacts.resolve(word, limit=2, min_score=100)
                    if len(m) == 1:
                        contact_id = int(m[0].key)
                        break
        packed = app.packer.build_qa(question, contact_id=contact_id)
        answer = await app.llm.chat(packed.messages)
    return answer or "(no answer)"


# ---- telegram plumbing --------------------------------------------------------------------------

async def send_text(message: Message, text: str, markup: Any = None) -> list[int]:
    """Answer in the chat (and topic) of `message`, `markup` on the last part; returns the sent message ids."""
    ids = []
    parts = chunk_text(text)
    for i, part in enumerate(parts):
        m = await message.answer(part, parse_mode=None, reply_markup=markup if i == len(parts) - 1 else None)
        mid = getattr(m, "message_id", None)
        if isinstance(mid, int):
            ids.append(mid)
    return ids


@contextlib.asynccontextmanager
async def typing(bot: Bot | None, chat_id: int):
    """Keep a 'typing' chat action alive while the body runs; errors are ignored."""
    async def loop() -> None:
        while True:
            try:
                await bot.send_chat_action(chat_id, "typing")
            except Exception as e:  # noqa: BLE001
                log.debug("send_chat_action failed: %s", e)
            await asyncio.sleep(4.5)

    task = asyncio.create_task(loop()) if bot is not None else None
    try:
        if task is not None:
            await asyncio.sleep(0)      # let the first chat action go out
        yield
    finally:
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task


@dataclass
class Reply:
    """A handler answer with buttons on its last part; `sent(message, ids)` runs once it is posted."""
    text: str
    markup: Any = None
    sent: Callable[[Message, list[int]], None] | None = None


Handler = Callable[..., Awaitable["str | Reply | None"]]

# ---- digest "✅ Read" button ---------------------------------------------------------------------
DIGEST_CB = "dg:read"
_DIGEST_READ_KEY = "digest:read:{}"     # last part's message id -> "id1,id2,…" to delete on Read


def digest_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="✅ Read", callback_data=DIGEST_CB)]])


def remember_digest(app: AppContext, ids: list[int]) -> None:
    """Record the messages of a digest whose last part carries the Read button."""
    ids = [i for i in ids if i]
    if ids:
        app.db.kv_set(_DIGEST_READ_KEY.format(ids[-1]), ",".join(map(str, ids)))


def forget_digest(app: AppContext, last_id: int) -> list[int]:
    """Drop the record of the digest ending at `last_id`; returns its message ids."""
    key = _DIGEST_READ_KEY.format(last_id)
    v = app.db.kv_get(key) or ""
    app.db.conn.execute("DELETE FROM kv WHERE key=?", (key,))
    return [int(x) for x in v.split(",") if x.isdigit()]


async def on_digest_read(app: AppContext, cq: CallbackQuery) -> None:
    """Read button: delete the digest's messages (and the /digest command that asked for it)."""
    if cq.from_user is None or cq.from_user.id != int(app.cfg.telegram.owner_id):
        with contextlib.suppress(Exception):
            await cq.answer("Not allowed")
        return
    msg = cq.message
    mid = getattr(msg, "message_id", None)
    ok = False
    if isinstance(mid, int):
        ids = forget_digest(app, mid) or [mid]
        chat = app.owner_chat
        if chat is not None:
            ok = await chat.delete_now(ids)
        elif cq.bot is not None:
            with contextlib.suppress(Exception):
                ok = bool(await cq.bot.delete_messages(chat_id=int(app.cfg.telegram.owner_id), message_ids=ids))
        if not ok:      # older than 48 h: Telegram keeps it; at least drop the button
            with contextlib.suppress(Exception):
                await msg.edit_reply_markup(reply_markup=None)
    with contextlib.suppress(Exception):
        await cq.answer("" if ok else "Too old to delete")


def _safe(fn: Handler, app: AppContext | None = None) -> Callable[..., Awaitable[None]]:
    """Run a handler that returns reply text (or a Reply); map UserError/exceptions to short replies.
    With `app`, the owner's command and the answer are deleted after bot.dm_command_ttl_seconds."""
    @functools.wraps(fn)
    async def wrapper(message: Message, *args: Any, **kwargs: Any) -> None:
        reply: Reply | None = None
        try:
            text = await fn(message, *args, **kwargs)
        except UserError as e:
            text = str(e)
        except Exception as e:  # noqa: BLE001 - never let a handler crash silently
            log.exception("owner command failed: %s", (message.text or "")[:80])
            text = f"⚠️ {type(e).__name__}: {str(e)[:300]}"
        if isinstance(text, Reply):
            reply, text = text, text.text
        ids: list[int] = []
        if text:
            try:
                ids = await send_text(message, text, reply.markup if reply else None)
            except Exception:  # noqa: BLE001
                log.exception("cannot reply to owner")
        if reply is not None and reply.sent is not None and ids:
            try:
                reply.sent(message, ids)
            except Exception:  # noqa: BLE001
                log.exception("reply bookkeeping failed")
        chat = getattr(app, "owner_chat", None) if app is not None else None
        if chat is not None:
            ttl = float(app.cfg.bot.dm_command_ttl_seconds)
            for mid in (message.message_id, *ids):
                chat.expire(mid, ttl)
    return wrapper


def build_owner_router(app: AppContext) -> Router:
    router = Router(name="owner")
    owner_id = int(app.cfg.telegram.owner_id)
    router.message.filter(F.chat.type == "private", F.from_user.id == owner_id)
    paths = app.cfg.paths

    def safe(fn: Handler) -> Callable[..., Awaitable[None]]:
        return _safe(fn, app)

    @router.message(Command("start", "help"))
    @safe
    async def cmd_help(message: Message) -> str:
        return HELP

    @router.message(Command("status"))
    @safe
    async def cmd_status(message: Message) -> str:
        return format_status(app)

    @router.message(Command("who"))
    @safe
    async def cmd_who(message: Message, command: CommandObject) -> str:
        r = Names(app).contact(command.args or "")
        return format_who(app, r.contact_id, r.label)

    @router.message(Command("topic"))
    @safe
    async def cmd_topic(message: Message, command: CommandObject) -> str:
        r = Names(app).topic(command.args or "")
        return format_topic(app, r.slug, r.label)

    @router.message(Command("topics"))
    @safe
    async def cmd_topics(message: Message) -> str:
        text = mdfile.read_text(paths.topics_md)
        rows = []
        for line in (text or "").splitlines():
            line = line.strip()
            if not line.startswith("|") or set(line) <= set("|-: "):
                continue
            cells = [c.strip() for c in line.strip("|").split("|")]
            if cells and cells[0].casefold() == "topic":
                continue
            rows.append(cells)
        if not rows:
            slugs = kb.list_topics(paths)
            return "No topics yet." if not slugs else "Topics:\n" + "\n".join(f"• {s}" for s in slugs)
        out = [f"Topics ({len(rows)}):"]
        for cells in rows[:TOPICS_ROWS]:
            cells += [""] * (5 - len(cells))
            title, slug, status, contacts, updated = cells[:5]
            out.append(f"• {title} ({slug}) — {status}; {contacts}; {updated}")
        if len(rows) > TOPICS_ROWS:
            out.append(f"… +{len(rows) - TOPICS_ROWS} more")
        return "\n".join(out)

    @router.message(Command("find"))
    @safe
    async def cmd_find(message: Message, command: CommandObject) -> str:
        query = (command.args or "").strip()
        if not query:
            raise UserError("Usage: /find <query>")
        hits = app.fts.search(query, limit=8)
        if not hits:
            return f"Nothing found for “{query}”."
        return "\n\n".join(f"{h.path} › {h.section}\n{' '.join(h.snippet.split())}" for h in hits)

    @router.message(Command("open"))
    @safe
    async def cmd_open(message: Message, command: CommandObject) -> str:
        if command.args and command.args.strip():
            r = Names(app).contact(command.args)
            return format_open(app, r.contact_id, r.label)
        return format_open(app)

    @router.message(Command("brief"))
    @safe
    async def cmd_brief(message: Message, command: CommandObject, bot: Bot) -> str:
        r = Names(app).contact(command.args or "")
        async with typing(bot, message.chat.id):
            packed = app.packer.build_brief(r.contact_id, r.label)
            text = await app.llm.chat(packed.messages)
        return f"Brief — {r.label}:\n{text or '(empty answer)'}"

    @router.message(Command("mode"))
    @safe
    async def cmd_mode(message: Message, command: CommandObject) -> str:
        parts = (command.args or "").split()
        usage = "Usage: /mode <name> draft|auto|ignore"
        if len(parts) < 2:
            raise UserError(usage)
        mode = parts[-1].lower()
        if mode not in MODES:
            raise UserError(f"Unknown mode “{parts[-1]}”. {usage}")
        r = Names(app).contact(" ".join(parts[:-1]))
        c = app.db.get_contact(r.contact_id)
        if c is None:
            raise UserError(f"{r.label}: no chat recorded yet, mode can be set after the first message.")
        if mode == "auto" and c.is_group:
            raise UserError(f"{r.label} is a group: I never write in groups, so only draft or ignore.")
        if c.mode == mode:
            return f"{r.label} is already in {mode} mode."
        app.db.update_contact(r.contact_id, mode=mode)
        app.journal.append("mode_change", str(r.contact_id), mode=mode)
        app.index.mark_dirty()
        return f"{r.label}: mode {c.mode} → {mode}."

    @router.message(Command("pause"))
    @safe
    async def cmd_pause(message: Message) -> str:
        app.db.paused = True
        return "⏸ Paused: no drafts or auto-replies (messages are still recorded). /resume to continue."

    @router.message(Command("resume"))
    @safe
    async def cmd_resume(message: Message) -> str:
        app.db.paused = False
        return "▶️ Resumed."

    @router.message(Command("sync"))
    @safe
    async def cmd_sync(message: Message, command: CommandObject) -> str:
        if command.args and command.args.strip():
            r = Names(app).contact(command.args)
            app.journal.append("sync_request", str(r.contact_id))
            return f"Sync requested for {name_id(r.label, r.contact_id)}. The KB agent will refresh it on its next pass."
        todo = [c for c in app.db.list_contacts() if _unsummarized(app, c.tg_id) > 0]
        for c in todo:
            app.journal.append("sync_request", str(c.tg_id))
        if not todo:
            return "Nothing to sync: all contacts are summarized."
        return f"Sync requested for {len(todo)} contact(s): {', '.join(name_id(c.name, c.tg_id) for c in todo)}."

    @router.message(Command("digest"))
    @safe
    async def cmd_digest(message: Message) -> Reply:
        # Read deletes the answer and the /digest command itself
        return Reply(await build_digest(app), digest_keyboard(),
                     lambda m, ids: remember_digest(app, [m.message_id, *ids]))

    @router.callback_query(F.data == DIGEST_CB)
    async def _on_digest_read(cq: CallbackQuery) -> None:
        await on_digest_read(app, cq)

    @router.message(Command("reindex"))
    @safe
    async def cmd_reindex(message: Message) -> str:
        n = await asyncio.to_thread(app.fts.rebuild)
        return f"Search index refreshed (full rebuild): {n} file(s) indexed."

    @router.message(Command("imports"))
    @safe
    async def cmd_imports(message: Message, command: CommandObject) -> str:
        return format_imports(app, command.args or "")

    @router.message(Command("link"))
    @safe
    async def cmd_link(message: Message, command: CommandObject) -> str:
        parts = (command.args or "").split(maxsplit=1)
        if len(parts) < 2:
            raise UserError("Usage: /link <key> <contact name> (keys: /imports)")
        st = app.adopter.state() if app.adopter is not None else None
        if st is None or parts[0] not in st.chats:
            raise UserError(f"No imported chat with key “{parts[0]}”. /imports <name> shows the keys.")
        chat = st.chats[parts[0]]
        if chat.get("adopted_by"):
            raise UserError(f"[{parts[0]}] is already linked to contact {chat['adopted_by']}.")
        r = Names(app).contact(parts[1])
        c = app.db.get_contact(r.contact_id)
        if c is None:
            raise UserError(f"{r.label}: no chat recorded yet; link after their first message.")
        ev = app.adopter.adopt(parts[0], c, "manual")
        n = (ev.extra.get("messages") if ev else 0) or 0
        tail = (" The KB agent will summarize the recent part on its next pass."
                if ev and ev.extra.get("recent_from") else "")
        return f"Linked {chat.get('name')} [{parts[0]}] → {name_id(r.label, r.contact_id)}: {n} message(s).{tail}"

    @router.message(Command("unlink"))
    @safe
    async def cmd_unlink(message: Message, command: CommandObject) -> str:
        if app.adopter is None:
            raise UserError("No Telegram export has been imported.")
        r = Names(app).contact(command.args or "")
        try:
            key = app.adopter.unlink(r.contact_id)
        except ValueError as e:
            raise UserError(str(e)) from None
        return f"Unlinked [{key}] from {name_id(r.label, r.contact_id)}; it is waiting in /imports again."

    @router.message(F.text)
    @safe
    async def free_text(message: Message, bot: Bot) -> str:
        text = (message.text or "").strip()
        if not text:
            return ""
        if text.startswith("/"):
            return "Unknown command. /help lists the commands."
        async with typing(bot, message.chat.id):
            return await answer_question(app, text)

    return router
