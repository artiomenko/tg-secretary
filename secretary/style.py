"""Style learning for reply drafts: the owner's own messages and their draft corrections.

StyleExamples.for_reply() picks, for one contact:
  examples            the owner's own recently typed messages in this chat (not in the tail already in the
                      prompt, not bot-sent: messages.by_bot or equal to a sent draft's text), newest first;
  corrections         'draft vs. what I sent' pairs from state/feedback.jsonl for this chat, newest first;
  global_examples     the same from other chats, and
  global_corrections
                      only when cfg.style_global, only in the script (Cyrillic/Latin) of the contact's latest
                      message, and only short items without digits, links, @handles or emails: the reply
                      prompt must not carry other contacts' facts (see context.py), so cross-chat items are
                      there for tone only and the prompt says so.
Nothing here calls the LLM; the result is rendered into the reply system prompt by ContextPacker.

Debug: python -m secretary.style -c config.toml --contact <id>   prints the blocks for that contact.
"""
from __future__ import annotations

import argparse
import logging
import re
import sys
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Iterable

from .feedback import Correction, FeedbackLog

if TYPE_CHECKING:
    from .common.config import BotCfg
    from .history import HistoryStore, Message
    from .store import BotDB

log = logging.getLogger(__name__)

MIN_LEN = 2
CONTACT_MAX = 300           # characters, examples from this chat
GLOBAL_MAX = 120            # characters, examples from other chats
GLOBAL_CORR_MAX = 200       # characters per side, corrections from other chats
MONTHS_BACK = 3             # history files read per contact
GLOBAL_CONTACTS = 20        # most recently active contacts scanned for the global pool
GLOBAL_PER_CONTACT = 2      # at most this many global examples from one chat
POOL_PER_CONTACT = 10
CACHE_TTL = 600.0

_CYR = re.compile(r"[Ѐ-ӿ]")
_LAT = re.compile(r"[A-Za-z]")
_PRIVATE = re.compile(r"\d|https?://|www\.|t\.me/|@\w|\S@\S", re.I)
_MEDIA_TAG = re.compile(r"^\[(?:photo|voice|sticker|video note|video|animation|audio|document|location|"
                        r"contact|poll|message)\b[^\]]*\]\s*", re.I)


def script_of(text: str) -> str | None:
    """'cyr' / 'lat' by majority of letters; None when there are too few letters to tell."""
    c, l = len(_CYR.findall(text or "")), len(_LAT.findall(text or ""))
    if c + l < 3:
        return None
    return "cyr" if c >= l else "lat"


def strip_media(text: str) -> str:
    """The typed part of a history text: '[photo] caption' -> 'caption', '[sticker 😀]' -> ''."""
    return _MEDIA_TAG.sub("", (text or "").strip(), count=1).strip()


def is_private(text: str) -> bool:
    """Looks like it carries facts (numbers, dates, prices, links, handles, emails)."""
    return bool(_PRIVATE.search(text or ""))


def _shareable(text: str, limit: int) -> bool:
    return len(text) <= limit and "\n" not in text.strip() and not is_private(text)


@dataclass
class StyleBlock:
    examples: list[str] = field(default_factory=list)
    corrections: list[Correction] = field(default_factory=list)
    global_examples: list[str] = field(default_factory=list)
    global_corrections: list[Correction] = field(default_factory=list)

    def empty(self) -> bool:
        return not (self.examples or self.corrections or self.global_examples or self.global_corrections)

    def drop_one(self) -> str | None:
        """Drop the least useful item (global before this chat's, oldest first). Returns its label."""
        for name in ("global_examples", "global_corrections", "examples", "corrections"):
            items = getattr(self, name)
            if items:
                items.pop()
                return name
        return None


def render_examples(block: StyleBlock) -> str:
    parts: list[str] = []
    if block.examples:
        parts.append("How I actually write in this chat (my own recent messages; copy the tone, length and "
                     "wording habits, not the content):\n" + "\n".join(f"- {_one_line(t)}" for t in block.examples))
    if block.global_examples:
        parts.append("How I write in other chats (style only, never use their content):\n"
                     + "\n".join(f"- {_one_line(t)}" for t in block.global_examples))
    return "\n\n".join(parts)


def render_corrections(block: StyleBlock) -> str:
    items = block.corrections + block.global_corrections
    if not items:
        return ""
    lines = ["Corrections: drafts you wrote vs. what I actually sent. Learn from the difference "
             "(wording, length, tone); the content of other chats' corrections does not apply here:"]
    for c in items:
        lines.append(f"- Draft: {_one_line(c.suggested)}\n  I sent: {_one_line(c.actual)}")
    return "\n".join(lines)


def _one_line(text: str) -> str:
    return " ⏎ ".join(ln.strip() for ln in text.strip().splitlines() if ln.strip())


class StyleExamples:
    def __init__(self, cfg: "BotCfg", history: "HistoryStore", db: "BotDB", feedback: FeedbackLog | None):
        self.cfg = cfg
        self.history = history
        self.db = db
        self.feedback = feedback
        self._pool: list[tuple[float, int, str]] | None = None     # (ts, contact_id, text), newest first
        self._pool_at = 0.0

    # ---- owner messages ----------------------------------------------------------
    def owner_texts(self, contact_id: int, *, limit: int, max_len: int,
                    exclude_ids: Iterable[int] = ()) -> list[tuple[float, str]]:
        """The owner's own typed messages in a chat, newest first, as (timestamp, text)."""
        if limit <= 0:
            return []
        months = self.history.months(contact_id)[-MONTHS_BACK:]
        if not months:
            return []
        msgs: list[Message] = self.history.messages(contact_id, months=months)
        skip = set(exclude_ids) | self.db.bot_msg_ids(contact_id)
        sent = self.db.sent_draft_texts(contact_id)
        out: list[tuple[float, str]] = []
        seen: set[str] = set()
        for m in reversed(msgs):
            if not m.from_owner or m.msg_id in skip:
                continue
            text = strip_media(m.text)
            if not (MIN_LEN <= len(text) <= max_len) or m.text.strip() in sent or text.lower() in seen:
                continue
            seen.add(text.lower())
            out.append((m.ts.timestamp(), text))
            if len(out) >= limit:
                break
        return out

    def _global_pool(self) -> list[tuple[float, int, str]]:
        now = time.monotonic()
        if self._pool is not None and now - self._pool_at < CACHE_TTL:
            return self._pool
        pool: list[tuple[float, int, str]] = []
        for c in self.db.list_contacts()[:GLOBAL_CONTACTS]:
            if c.mode == "ignore" or getattr(c, "is_group", False) or c.tg_id < 0:
                continue            # groups: other people read those; not the owner's 1:1 voice
            try:
                texts = self.owner_texts(c.tg_id, limit=POOL_PER_CONTACT, max_len=GLOBAL_MAX)
            except Exception:  # noqa: BLE001
                log.warning("style pool: cannot read %s", c.tg_id, exc_info=True)
                continue
            pool += [(ts, c.tg_id, t) for ts, t in texts if _shareable(t, GLOBAL_MAX)]
        pool.sort(key=lambda x: x[0], reverse=True)
        self._pool, self._pool_at = pool, now
        return pool

    def invalidate(self) -> None:
        self._pool = None

    # ---- selection ---------------------------------------------------------------
    def for_reply(self, contact_id: int, tail: Iterable["Message"] = (), incoming_text: str = "") -> StyleBlock:
        cfg = self.cfg
        tail = list(tail)
        block = StyleBlock()
        block.examples = [t for _, t in self.owner_texts(
            contact_id, limit=int(cfg.style_examples_contact), max_len=CONTACT_MAX,
            exclude_ids=[m.msg_id for m in tail])]
        n_corr = int(cfg.style_corrections)
        if self.feedback is not None and n_corr > 0:
            block.corrections = self.feedback.recent(contact_id, n_corr)
        if not cfg.style_global:
            return block

        script = script_of(incoming_text) or script_of(" ".join(m.text for m in tail[-6:]))

        def same_script(text: str) -> bool:
            s = script_of(text)
            return script is None or s is None or s == script

        n_glob = int(cfg.style_examples_global)
        if n_glob > 0:
            have = {t.lower() for t in block.examples}
            per: dict[int, int] = {}
            for _, cid, text in self._global_pool():
                if len(block.global_examples) >= n_glob:
                    break
                if cid == contact_id or text.lower() in have or per.get(cid, 0) >= GLOBAL_PER_CONTACT:
                    continue
                if not same_script(text):
                    continue
                per[cid] = per.get(cid, 0) + 1
                have.add(text.lower())
                block.global_examples.append(text)

        left = n_corr - len(block.corrections)
        if self.feedback is not None and left > 0:
            for c in reversed(self.feedback.all()):
                if len(block.global_corrections) >= left:
                    break
                if c.contact_id == contact_id or not same_script(c.actual):
                    continue
                if _shareable(c.suggested, GLOBAL_CORR_MAX) and _shareable(c.actual, GLOBAL_CORR_MAX):
                    block.global_corrections.append(c)
        return block


# ---- debug CLI -----------------------------------------------------------------------
def main(argv: list[str] | None = None) -> int:
    from .common.config import load_config
    from .history import HistoryStore
    from .store import BotDB

    ap = argparse.ArgumentParser(prog="python -m secretary.style",
                                 description="Print the style blocks a reply to this contact would get.")
    ap.add_argument("-c", "--config", default="config.toml")
    ap.add_argument("--contact", type=int, required=True, help="contact Telegram id")
    ap.add_argument("--text", default="", help="pretend incoming text (picks the language)")
    a = ap.parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):          # Windows consoles default to a legacy code page
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    cfg = load_config(a.config)
    db = BotDB(cfg.paths.bot_db)
    try:
        history = HistoryStore(cfg.paths)
        se = StyleExamples(cfg.bot, history, db, FeedbackLog(cfg.paths.feedback))
        tail = history.tail(a.contact, cap=cfg.bot.tail_cap, fallback=cfg.bot.tail_fallback)
        incoming = a.text or next((m.text for m in reversed(tail) if not m.from_owner), "")
        block = se.for_reply(a.contact, tail, incoming)
        out = "\n\n".join(p for p in (render_examples(block), render_corrections(block)) if p)
        print(out or "(nothing to show yet)")
    finally:
        db.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
