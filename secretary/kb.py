"""Read-only access to agent-owned KB files (cards, topics, agent state). Bot never writes kb/
except creating kb/_owner.md from the template when missing (CONTRACT §1)."""
from __future__ import annotations

import json
import logging
import shutil
from dataclasses import dataclass, field
from pathlib import Path

from .common import mdfile
from .common.config import Paths

log = logging.getLogger(__name__)

CARD_SECTIONS = ("Profile", "Key facts", "Open items", "Summary", "Recent")
TOPIC_SECTIONS = ("Summary", "Decisions", "Open items", "Timeline")


AGENT_STATE_VERSIONS = (1, 2)     # versions this reader understands; others are read best-effort


@dataclass
class AgentState:
    journal_seq: int = 0
    summarized: dict[str, int] = field(default_factory=dict)   # str(contact_id) -> summarized_through
    updated: str = ""
    version: int = 2

    def summarized_for(self, contact_id: int) -> int:
        """summarized_through for a contact (0 if unknown)."""
        return self.summarized.get(str(contact_id), 0)


def _int(value, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def read_agent_state(paths: Paths) -> AgentState:
    try:
        raw = json.loads(paths.agent_state.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return AgentState()
    except (OSError, ValueError) as e:
        log.warning("cannot read %s: %s", paths.agent_state, e)
        return AgentState()
    if not isinstance(raw, dict):
        log.warning("cannot read %s: not a JSON object", paths.agent_state)
        return AgentState()
    version = _int(raw.get("version"), 0)
    if version not in AGENT_STATE_VERSIONS:
        log.warning("%s has unexpected version %r; reading anyway", paths.agent_state, raw.get("version"))
    contacts = raw.get("contacts")
    if not isinstance(contacts, dict):
        contacts = {}
    summarized = {}
    for k, v in contacts.items():
        st = v.get("summarized_through") if isinstance(v, dict) else None
        summarized[str(k).strip()] = _int(st)
    return AgentState(
        journal_seq=_int(raw.get("journal_seq")),
        summarized=summarized,
        updated=str(raw.get("updated") or ""),
        version=version,
    )


def summarized_through(paths: Paths, contact_id: int, card: mdfile.MdDoc | None = None) -> int:
    """Card frontmatter wins (it is written together with the summary); agent.json is the fallback."""
    if card is None:
        card = load_card(paths, contact_id)
    if card is not None and card.meta.get("summarized_through") is not None:
        try:
            return int(card.meta["summarized_through"])
        except (TypeError, ValueError):
            pass
    return read_agent_state(paths).summarized_for(contact_id)


def load_card(paths: Paths, contact_id: int) -> mdfile.MdDoc | None:
    return mdfile.read(paths.card(contact_id))


def load_topic(paths: Paths, slug: str) -> mdfile.MdDoc | None:
    return mdfile.read(paths.topic(slug))


def list_cards(paths: Paths) -> list[int]:
    """Contact ids that have a card (`kb/contacts/<id>.md`), ascending; groups (CONTRACT §12) have
    negative ids. Non-canonical names (non-numeric, leading zeros, '-0') are ignored."""
    out = []
    for p in paths.contacts_dir.glob("*.md"):
        digits = p.stem[1:] if p.stem.startswith("-") else p.stem
        if digits.isascii() and digits.isdigit() and str(int(p.stem)) == p.stem and int(p.stem) != 0:
            out.append(int(p.stem))
    return sorted(out)


def list_topics(paths: Paths) -> list[str]:
    return sorted(p.stem for p in paths.topics_dir.glob("*.md"))


def load_owner(paths: Paths) -> str:
    return mdfile.read_text(paths.owner_md) or ""


def ensure_owner_file(paths: Paths, template: Path) -> None:
    if not paths.owner_md.exists() and template.exists():
        paths.owner_md.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(template, paths.owner_md)


def open_items(doc: mdfile.MdDoc) -> list[str]:
    """Unchecked `- [ ]` items of the 'Open items' section, without the checkbox and trailing comment."""
    out = []
    for b in doc.bullets("Open items"):
        if b.startswith("[ ]"):
            out.append(strip_comment(b[3:].strip()))
    return out


def strip_comment(text: str) -> str:
    i = text.find("<!--")
    return text[:i].rstrip() if i >= 0 else text
