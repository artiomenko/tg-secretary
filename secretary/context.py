"""ContextPacker: bounded prompt assembly from summaries + unsummarized tail.

Never reads full history: uses the card/topic summaries and HistoryStore.tail() after
`summarized_through`. Token estimate = ceil(len(chars)/4) (+4 per chat message).

Reply prompt blocks in priority order (lowest priority dropped/trimmed first when over budget):
  1. system: role + rules + kb/_owner.md                        (always; owner text trimmed to 25% budget)
     + style blocks (secretary/style.py): my own recent messages and 'draft vs. what I sent' corrections,
       this chat's first, then privacy-filtered ones from other chats  (capped at 25% budget)
  2. contact card: Profile, Key facts, Open items, Summary       (always; trimmed per section if needed)
  3. linked topic summaries (card meta `topics`)                (each: title, status, Summary, open items)
  4. conversation tail (HistoryStore.tail)                       (oldest messages dropped first; newest
                                                                  incoming message is never dropped)
  5. FTS hits for the incoming text, scoped by exact (kind, key) to this contact's own card and
     history plus the topics linked in its card — never a global search, so other contacts' data
     cannot leak into a reply (de-duplicated against blocks 2-4)  (dropped first)
Briefs use the same restriction (card, linked topics, own tail; no search). Only build_qa (owner-facing)
searches globally.
Reduction order when over budget: FTS hits (worst first) -> style items (other chats' first, oldest
first) -> tail down to the last TAIL_FLOOR
messages -> topics (last first) -> rest of the tail (never the newest incoming message) ->
card sections (Key facts, Profile, Summary, Open items) -> owner text -> newest incoming text.
The tail is rendered as alternating chat messages: contact -> role "user", Me -> role "assistant",
consecutive same-role messages merged, each prefixed with "[HH:MM] " (full date when the day changes).
The final user-role instruction asks for ONLY the reply text in the contact's language, in the owner's
style, never inventing facts/commitments, and to keep it short.
"""
from __future__ import annotations

import logging
import re
import sqlite3
from dataclasses import dataclass, field
from typing import Any

from . import kb
from .common import mdfile
from .common.config import BotCfg, Paths
from .fts import FtsIndex, Hit
from .history import HistoryStore, Message
from .style import StyleBlock, StyleExamples, render_corrections, render_examples

log = logging.getLogger(__name__)

MSG_OVERHEAD = 4
TAIL_FLOOR = 6
FTS_SCOPED = 5
GROUP_CLASSIFY_TAIL = 15      # group messages shown to the 'addressed to the owner?' classifier
QA_HITS = 8
_COMMENT_RE = re.compile(r"<!--.*?-->", re.S)
_NAME_RE = re.compile(r"^\s*-?\s*Name:\s*(.+?)\s*$", re.M | re.I)
_HIST_SECTION_RE = re.compile(r"#m(\d+)-#m(\d+)")

CARD_PACK_SECTIONS = ("Profile", "Key facts", "Open items", "Summary")
CARD_TRIM_ORDER = ("Key facts", "Profile", "Summary", "Open items")


def estimate_tokens(text: str) -> int:
    return (len(text or "") + 3) // 4


def _msg_tokens(m: dict[str, Any]) -> int:
    return estimate_tokens(m.get("content") or "") + MSG_OVERHEAD


def _trim(text: str, max_tokens: int) -> str:
    """Cut text to roughly max_tokens: whole lines first, then characters; adds '…' when cut."""
    if estimate_tokens(text) <= max_tokens:
        return text
    if max_tokens <= 1:
        return ""
    limit = max_tokens * 4 - 1
    cut = text[:limit]
    nl = cut.rfind("\n")
    if nl > limit // 2:
        cut = cut[:nl]
    return cut.rstrip() + "…"


def _clean(text: str) -> str:
    text = _COMMENT_RE.sub("", text or "")
    return "\n".join(line.rstrip() for line in text.split("\n")).strip()


def _owner_name(owner_text: str) -> str:
    m = _NAME_RE.search(owner_text or "")
    if m:
        name = m.group(1).strip()
        if name and not name.startswith("("):
            return name
    return "the owner"


def _stamp(m: Message, prev: Message | None) -> str:
    if prev is None or prev.ts.date() != m.ts.date():
        return f"[{m.ts:%Y-%m-%d %H:%M}] "
    return f"[{m.ts:%H:%M}] "


_LEADING_STAMPS = re.compile(r"^\s*(?:\[(?:\d{4}-\d{2}-\d{2} )?\d{1,2}:\d{2}\]\s*)+")


def strip_stamps(text: str) -> str:
    """Drop `[HH:MM]` / `[YYYY-MM-DD HH:MM]` prefixes a model copied from the stamped tail (see _stamp)."""
    return _LEADING_STAMPS.sub("", text, count=1)


def _tail_text(msgs: list[Message]) -> str:
    return "\n".join(f"[{m.ts:%Y-%m-%d %H:%M}] {m.author}: {m.text}" for m in msgs)


def _hit_block(h: Hit) -> str:
    return f"[{h.path} — {h.section}]\n{h.text.strip()}"


@dataclass
class Packed:
    messages: list[dict[str, Any]]          # OpenAI chat messages
    tokens: int                              # estimated total
    debug: dict[str, Any] = field(default_factory=dict)   # per-block token counts, dropped blocks, tail size


@dataclass
class _Card:
    path: str
    name: str
    sections: dict[str, str]                 # cleaned bodies of CARD_PACK_SECTIONS (non-empty only)

    def render(self) -> str:
        if not self.sections:
            return ""
        parts = [f"Contact card ({self.path}):"]
        for name in CARD_PACK_SECTIONS:
            if self.sections.get(name):
                parts.append(f"## {name}\n{self.sections[name]}")
        return "\n".join(parts)


class ContextPacker:
    def __init__(self, cfg: BotCfg, paths: Paths, history: HistoryStore, fts: FtsIndex | None,
                 style: StyleExamples | None = None):
        self.cfg = cfg
        self.paths = paths
        self.history = history
        self.fts = fts
        self.style = style

    # ---- shared loaders ----------------------------------------------------
    def _owner(self) -> str:
        return kb.load_owner(self.paths).strip()

    def _card(self, contact_id: int, doc: mdfile.MdDoc | None, *, with_recent: bool = False) -> _Card:
        rel = f"kb/contacts/{contact_id}.md"
        if doc is None:
            return _Card(rel, "", {})
        secs: dict[str, str] = {}
        for name in CARD_PACK_SECTIONS + (("Recent",) if with_recent else ()):
            if name == "Open items":
                items = kb.open_items(doc)
                body = "\n".join(f"- [ ] {i}" for i in items)
            else:
                body = _clean(doc.get(name))
            if body:
                secs[name] = body
        c = _Card(rel, str(doc.meta.get("name") or ""), secs)
        return c

    def _topics(self, card: mdfile.MdDoc | None) -> list[tuple[str, str]]:
        """[(topic slug, rendered block)] for the card's linked topics."""
        if card is None:
            return []
        raw = card.meta.get("topics") or []
        if isinstance(raw, str):
            raw = [raw]
        out = []
        for t in raw:
            t = str(t)
            doc = kb.load_topic(self.paths, t)
            if doc is None:
                continue
            title = str(doc.meta.get("title") or t)
            status = str(doc.meta.get("status") or "")
            lines = [f"Topic: {title}" + (f" ({status})" if status else "") + f" [kb/topics/{t}.md]"]
            summary = _clean(doc.get("Summary"))
            if summary:
                lines.append(summary)
            items = kb.open_items(doc)
            if items:
                lines.append("Open items:\n" + "\n".join(f"- [ ] {i}" for i in items))
            out.append((t, "\n".join(lines)))
        return out

    def _search(self, query: str, **kw: Any) -> list[Hit]:
        if self.fts is None or not query.strip():
            return []
        try:
            return self.fts.search(query, **kw)
        except (sqlite3.Error, RuntimeError) as e:
            log.warning("fts search failed: %s", e)
            return []

    def _reply_hits(self, contact_id: int, topic_slugs: list[str], query: str, after_id: int,
                    card: _Card) -> list[Hit]:
        included = {(card.path, s) for s in card.sections}
        topic_paths = {f"kb/topics/{t}.md" for t in topic_slugs}
        hits: list[Hit] = []
        seen: set[tuple[str, str]] = set()

        def accept(h: Hit) -> bool:
            key = (h.path, h.section)
            if key in seen or key in included:
                return False
            if h.path in topic_paths and h.section in ("Summary", "Open items"):
                return False
            if h.kind == "history" and h.key == str(contact_id):
                m = _HIST_SECTION_RE.search(h.section)
                if m and int(m.group(2)) > after_id:      # overlaps the tail (older part is summarized)
                    return False
            seen.add(key)
            return True

        # Privacy: only this contact's own card/history and the topics linked in its card.
        # Never a global search here — other contacts' data must not reach a reply prompt.
        for h in self._search(query, scopes=self._own_scopes(contact_id, topic_slugs), limit=FTS_SCOPED * 2):
            if len(hits) >= FTS_SCOPED:
                break
            if accept(h):
                hits.append(h)
        return hits

    @staticmethod
    def _own_scopes(contact_id: int, topic_slugs: list[str]) -> list[tuple[str, str]]:
        key = str(contact_id)
        return [("contact", key), ("history", key)] + [("topic", t) for t in topic_slugs]

    # ---- reply ---------------------------------------------------------------
    def _style_block(self, contact_id: int, tail: list[Message], incoming: str) -> StyleBlock | None:
        if self.style is None:
            return None
        try:
            block = self.style.for_reply(contact_id, tail, incoming)
        except Exception:  # noqa: BLE001 - style is a bonus; never fail a reply over it
            log.warning("style examples for %s failed", contact_id, exc_info=True)
            return None
        return None if block.empty() else block

    def _system_reply(self, owner: str, owner_name: str, budget: int, style: StyleBlock | None = None,
                      group: str | None = None) -> str:
        intro = (f"You are {owner_name}'s secretary, replying on their behalf in their personal Telegram chats. "
                 "Write as them, in the first person.")
        if group is not None:
            intro = (f"You are {owner_name}'s secretary. You draft a message that {owner_name} will copy and send "
                     f"themself in the Telegram group chat \"{group}\". Write as them, in the first person. "
                     "Other participants' lines are shown as 'Name: text'; my own messages are the assistant turns.")
        parts = [
            intro,
            "Rules:\n"
            "- Never invent facts, prices, dates, deadlines or commitments. Use only what is in the context.\n"
            "- Mirror the contact's language and form of address.\n"
            "- Plain text only, no markdown. Keep it short and natural.\n"
            "- Background from the knowledge base is private: never reveal information about other people.",
        ]
        if self.cfg.language_hint:
            parts.append(f"Language hint: {self.cfg.language_hint}")
        if owner:
            parts.append("Owner profile (kb/_owner.md):\n" + _trim(owner, max(budget // 4, 0)))
        if style is not None:
            ex, corr = render_examples(style), render_corrections(style)
            if ex:
                parts.append(ex)
            if corr:
                parts.append(corr)
        return "\n\n".join(parts)

    def build_reply(self, contact_id: int, contact_name: str, *, instruction: str | None = None,
                    group: bool = False, target: str | None = None) -> Packed:
        """Prompt to draft a reply to the latest incoming messages of contact `contact_id`. `instruction`
        (optional owner hint, e.g. from Regen with a note) is appended to the final instruction.
        group=True: `contact_id` is a group chat (CONTRACT §12): speakers are named in the tail and the
        reply answers whoever addressed the owner. Scope (card, history, topics) stays this chat's only.
        `target` (group): the message to answer, as 'Author: text'; without it the latest ones are answered."""
        budget = max(int(self.cfg.context_budget_tokens), 1)
        name = contact_name or str(contact_id)
        owner = self._owner()
        owner_name = _owner_name(owner)
        card_doc = kb.load_card(self.paths, contact_id)
        after_id = kb.summarized_through(self.paths, contact_id, card_doc)
        tail = self.history.tail(contact_id, after_id=after_id, cap=self.cfg.tail_cap, fallback=self.cfg.tail_fallback)
        card = self._card(contact_id, card_doc)
        topics = self._topics(card_doc)
        incoming = [m for m in tail if not m.from_owner]
        query = " ".join(m.text for m in incoming[-3:])
        hits = self._reply_hits(contact_id, [t for t, _ in topics], query, after_id, card)
        newest_in = max(range(len(tail)), key=lambda i: (not tail[i].from_owner, i)) if incoming else -1
        style = self._style_block(contact_id, tail, incoming[-1].text if incoming else "")
        while style is not None and not style.empty() and \
                estimate_tokens(render_examples(style) + render_corrections(style)) > budget // 4:
            style.drop_one()            # keep the style blocks within ~1/4 of the budget up front

        if group and target:
            what = (f"this message addressed to me in the group {name} (answer only it, not other "
                    f"people's messages):\n{target}\n")
        elif group:
            what = f"the latest message(s) above addressed to me in the group {name}. "
        else:
            what = f"{name}'s latest message(s) above. "
        final = (f"Write the reply to {what}Output ONLY the reply text: "
                 "in the contact's language, in my style (owner profile, my example messages and the "
                 "corrections), short, plain text. "
                 "Do not invent facts, prices, dates or commitments. "
                 "The [time] prefixes on chat lines are for context only: never start the reply with one.")
        if tail and tail[-1].from_owner:
            final += (" Note: the last message in the chat is already mine, so only a brief follow-up "
                      "to their unanswered message may be needed.")
        if not tail:
            final += " (No recent messages are available; write a brief, neutral reply.)"
        if instruction:
            final += f"\nOwner's note for this reply: {instruction.strip()}"

        debug: dict[str, Any] = {"dropped": [], "summarized_through": after_id}
        gname = name if group else None
        system_text = self._system_reply(owner, owner_name, budget, style, gname)
        start = newest_in if newest_in >= 0 else len(tail)
        keep_from = 0                          # tail[keep_from:] is kept

        def ctx_text() -> str:
            parts = [f"Context about the group {name}" if group else f"Context about {name}"]
            c = card.render()
            parts.append(c if c else ("(No knowledge-base card for this group yet.)" if group
                                      else "(No knowledge-base card for this contact yet.)"))
            parts += [b for _, b in topics]
            if hits:
                parts.append("Search results (may be partial):\n" + "\n\n".join(_hit_block(h) for h in hits))
            return "\n\n".join(parts)

        def tail_msgs(newest_text: str | None = None) -> list[dict[str, Any]]:
            out: list[dict[str, Any]] = []
            prev: Message | None = None
            for i in range(keep_from, len(tail)):
                m = tail[i]
                text = newest_text if (i == newest_in and newest_text is not None) else m.text
                line = _stamp(m, prev) + (f"{m.author}: " if group and not m.from_owner else "") + text
                prev = m
                role = "assistant" if m.from_owner else "user"
                if out and out[-1]["role"] == role:
                    out[-1]["content"] += "\n" + line
                else:
                    out.append({"role": role, "content": line})
            return out

        newest_text: str | None = None

        def assemble() -> list[dict[str, Any]]:
            return ([{"role": "system", "content": system_text},
                     {"role": "system", "content": ctx_text()}]
                    + tail_msgs(newest_text)
                    + [{"role": "user", "content": final}])

        def total() -> int:
            return sum(_msg_tokens(m) for m in assemble())

        # 1. FTS hits, worst first
        while hits and total() > budget:
            h = hits.pop()
            debug["dropped"].append(f"fts:{h.path}#{h.section}")
        # 1b. style items: other chats' first, oldest first
        while style is not None and not style.empty() and total() > budget:
            debug["dropped"].append(f"style:{style.drop_one()}")
            system_text = self._system_reply(owner, owner_name, budget, style, gname)
        # 2. tail down to a floor
        floor_from = min(start, max(len(tail) - TAIL_FLOOR, 0))
        while keep_from < floor_from and total() > budget:
            keep_from += 1
        # 3. topics, last first
        while topics and total() > budget:
            t, _ = topics.pop()
            debug["dropped"].append(f"topic:{t}")
        # 4. rest of the tail, never the newest incoming message
        while keep_from < start and total() > budget:
            keep_from += 1
        if keep_from:
            debug["dropped"].append(f"tail:{keep_from} oldest")
        # 5. card sections
        for sec in CARD_TRIM_ORDER:
            over = total() - budget
            if over <= 0:
                break
            body = card.sections.get(sec)
            if not body:
                continue
            keep = estimate_tokens(body) - over
            trimmed = _trim(body, keep) if keep > 8 else ""
            if trimmed:
                card.sections[sec] = trimmed
            else:
                card.sections.pop(sec, None)
            debug["dropped"].append(f"card:{sec}" + (" (trimmed)" if trimmed else ""))
        # 6. owner text, then newest incoming text
        over = total() - budget
        if over > 0 and owner:
            keep = estimate_tokens(_trim(owner, budget // 4)) - over
            system_text = self._system_reply(owner if keep > 0 else "", owner_name, max(keep, 0) * 4, style,
                                             gname)
            debug["dropped"].append("owner (trimmed)" if keep > 0 else "owner")
        over = total() - budget
        if over > 0 and newest_in >= 0:
            orig = tail[newest_in].text
            newest_text = _trim(orig, max(estimate_tokens(orig) - over, 16))
            debug["dropped"].append("newest incoming (trimmed)")

        messages = assemble()
        kept_tail = tail[keep_from:]
        debug.update({
            "system": _msg_tokens(messages[0]),
            "context": _msg_tokens(messages[1]),
            "card": estimate_tokens(card.render()),
            "topics": sum(estimate_tokens(b) for _, b in topics),
            "fts": sum(estimate_tokens(_hit_block(h)) for h in hits),
            "fts_hits": [f"{h.path}#{h.section}" for h in hits],
            "tail": sum(_msg_tokens(m) for m in messages[2:-1]),
            "instruction": _msg_tokens(messages[-1]),
            "tail_count": len(kept_tail),
            "tail_total": len(tail),
            "budget": budget,
            "style": ({k: len(getattr(style, k)) for k in
                       ("examples", "corrections", "global_examples", "global_corrections")} if style else {}),
        })
        return Packed(messages, sum(_msg_tokens(m) for m in messages), debug)

    # ---- group: is it addressed to the owner? ----------------------------------
    def build_group_classify(self, contact_id: int, group_name: str, after_msg_id: int,
                             owner_handles: list[str] | None = None) -> Packed:
        """Prompt asking which group messages with id > after_msg_id are addressed to the owner.
        Answer: JSON {"addressed_ids": [int], "reason": str}. Context is this group's recent tail and
        the owner profile (names, aliases) only."""
        owner = self._owner()
        owner_name = _owner_name(owner)
        tail = self.history.tail(contact_id, cap=GROUP_CLASSIFY_TAIL, fallback=GROUP_CLASSIFY_TAIL)
        lines = []
        for m in tail:
            mark = "NEW " if m.msg_id > after_msg_id and not m.from_owner else ""
            who = "Me (the owner)" if m.from_owner else m.author
            lines.append(f"{mark}#{m.msg_id} [{m.ts:%Y-%m-%d %H:%M}] {who}: {m.text}")
        handles = ", ".join(f"@{h}" for h in (owner_handles or []))
        system = (
            f"You watch the Telegram group \"{group_name}\" for {owner_name}. Find the messages marked NEW "
            "that are addressed to the owner or need the owner's answer: the owner is named, mentioned, "
            "asked directly, replied to, or the question is clearly meant for them given the conversation. "
            "General chatter, messages to other people and questions to the whole group that others can answer "
            "are NOT addressed to the owner.\n"
            "Answer with JSON only: {\"addressed_ids\": [<the #ids of those NEW messages, [] if none>], "
            "\"reason\": \"<short reason>\"}."
            + (f"\nThe owner's Telegram usernames: {handles}" if handles else "")
            + ("\n\nOwner profile (kb/_owner.md, names and aliases):\n" + _trim(owner, 400) if owner else ""))
        messages = [{"role": "system", "content": system},
                    {"role": "user", "content": "\n".join(lines) or "(no messages)"}]
        return Packed(messages, sum(_msg_tokens(m) for m in messages), {"tail_count": len(tail)})

    # ---- brief ---------------------------------------------------------------
    def build_brief(self, contact_id: int, contact_name: str) -> Packed:
        """Prompt for a 5-line owner briefing about a contact (card + topics + tail)."""
        budget = max(int(self.cfg.context_budget_tokens), 1)
        name = contact_name or str(contact_id)
        owner = self._owner()
        owner_name = _owner_name(owner)
        card_doc = kb.load_card(self.paths, contact_id)
        after_id = kb.summarized_through(self.paths, contact_id, card_doc)
        tail = self.history.tail(contact_id, after_id=after_id, cap=self.cfg.tail_cap, fallback=self.cfg.tail_fallback)
        card = self._card(contact_id, card_doc, with_recent=True)
        topics = self._topics(card_doc)
        lang = self.cfg.language_hint or "the language the owner uses in the owner profile"
        system = (f"You are {owner_name}'s secretary. You brief {owner_name} about one of their Telegram "
                  "contacts using only the context provided. Never invent facts; say 'unknown' if something "
                  f"is not in the context. Plain text, no markdown. Write in {lang}.")
        if owner:
            system += "\n\nOwner profile (kb/_owner.md):\n" + _trim(owner, budget // 8)
        final = (f"Brief me about {name} in exactly 5 short lines, nothing else:\n"
                 "1. Who: who they are to me.\n"
                 "2. State: where things stand now.\n"
                 "3. Open: open items and promises (who owes what).\n"
                 "4. Last: the last interaction (date and gist).\n"
                 "5. Next: the suggested next step for me.")
        debug: dict[str, Any] = {"dropped": [], "summarized_through": after_id}
        keep_from = 0

        def ctx() -> str:
            parts = [f"Context about {name}"]
            c = card.render()
            parts.append(c if c else "(No knowledge-base card for this contact yet.)")
            if "Recent" in card.sections:
                parts.append("## Recent\n" + card.sections["Recent"])
            parts += [b for _, b in topics]
            kept = tail[keep_from:]
            if kept:
                parts.append("Messages since the last summary:\n" + _tail_text(kept))
            return "\n\n".join(parts)

        def assemble() -> list[dict[str, Any]]:
            return [{"role": "system", "content": system},
                    {"role": "system", "content": ctx()},
                    {"role": "user", "content": final}]

        def total() -> int:
            return sum(_msg_tokens(m) for m in assemble())

        while keep_from < len(tail) - 1 and total() > budget:
            keep_from += 1
        if keep_from:
            debug["dropped"].append(f"tail:{keep_from} oldest")
        while topics and total() > budget:
            debug["dropped"].append(f"topic:{topics.pop()[0]}")
        for sec in ("Recent",) + CARD_TRIM_ORDER:
            over = total() - budget
            if over <= 0:
                break
            body = card.sections.get(sec)
            if body:
                keep = estimate_tokens(body) - over
                trimmed = _trim(body, keep) if keep > 8 else ""
                if trimmed:
                    card.sections[sec] = trimmed
                else:
                    card.sections.pop(sec, None)
                debug["dropped"].append(f"card:{sec}" + (" (trimmed)" if trimmed else ""))
        messages = assemble()
        debug.update({"tail_count": len(tail[keep_from:]), "tail_total": len(tail), "budget": budget,
                      "system": _msg_tokens(messages[0]), "context": _msg_tokens(messages[1])})
        return Packed(messages, sum(_msg_tokens(m) for m in messages), debug)

    # ---- qa --------------------------------------------------------------------
    def build_qa(self, question: str, *, contact_id: int | None = None) -> Packed:
        """Fallback (no tool calling) prompt to answer an owner question: owner.md, card of `contact_id`
        if given, FTS hits for the question across kb/ and history, budget-bounded. The answer
        must cite file paths it used."""
        budget = max(int(self.cfg.context_budget_tokens), 1)
        owner = self._owner()
        owner_name = _owner_name(owner)
        system = (f"You are {owner_name}'s secretary assistant. Answer {owner_name}'s question using only the "
                  "knowledge-base excerpts provided (contact cards, topics, chat history). "
                  "Answer in the language of the question, briefly, in plain text. "
                  "Cite the file paths you used in parentheses, e.g. (kb/contacts/123456789.md). "
                  "If the excerpts do not contain the answer, say so plainly; never guess.")
        if self.cfg.language_hint:
            system += f"\nLanguage hint: {self.cfg.language_hint}"
        if owner:
            system += "\n\nOwner profile (kb/_owner.md):\n" + _trim(owner, budget // 5)

        card_text = ""
        card_rel = f"kb/contacts/{contact_id}.md" if contact_id is not None else ""
        if contact_id is not None:
            doc = kb.load_card(self.paths, contact_id)
            if doc is not None:
                card_text = f"[{card_rel}]\n" + _clean(mdfile.render(mdfile.MdDoc(
                    meta={}, preamble="", sections=dict(doc.sections))))
        hits: list[Hit] = []
        seen: set[tuple[str, str]] = set()
        searches = []
        if contact_id is not None:
            key = str(contact_id)
            searches.append(dict(scopes=[("contact", key), ("history", key)], limit=QA_HITS // 2))
        searches.append(dict(limit=QA_HITS))
        for kw in searches:
            for h in self._search(question, **kw):
                key = (h.path, h.section)
                if key in seen or (card_text and h.path == card_rel):
                    continue
                seen.add(key)
                hits.append(h)
        hits = hits[:QA_HITS]
        debug: dict[str, Any] = {"dropped": []}

        def ctx() -> str:
            parts = ["Knowledge-base excerpts:"]
            if card_text:
                parts.append(card_text)
            parts += [_hit_block(h) for h in hits]
            if not card_text and not hits:
                parts.append("(nothing relevant found)")
            return "\n\n".join(parts)

        def assemble() -> list[dict[str, Any]]:
            return [{"role": "system", "content": system},
                    {"role": "system", "content": ctx()},
                    {"role": "user", "content": question.strip()}]

        def total() -> int:
            return sum(_msg_tokens(m) for m in assemble())

        while hits and total() > budget:
            h = hits.pop()
            debug["dropped"].append(f"fts:{h.path}#{h.section}")
        over = total() - budget
        if over > 0 and card_text:
            keep = estimate_tokens(card_text) - over
            card_text = _trim(card_text, keep) if keep > 16 else ""
            debug["dropped"].append("card (trimmed)" if card_text else "card")
        messages = assemble()
        debug.update({"fts_hits": [f"{h.path}#{h.section}" for h in hits], "budget": budget,
                      "system": _msg_tokens(messages[0]), "context": _msg_tokens(messages[1])})
        return Packed(messages, sum(_msg_tokens(m) for m in messages), debug)
