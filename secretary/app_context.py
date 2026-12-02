"""Shared runtime objects passed to routers/handlers."""
from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from .adoption import Adopter
from .common.config import Config
from .common.journal import Journal
from .common.llm import LLM
from .context import ContextPacker
from .feedback import FeedbackLog
from .fts import FtsIndex
from .history import HistoryStore
from .index_md import IndexWriter
from .ingest import Ingestor
from .store import BotDB

if TYPE_CHECKING:
    from .drafts import DraftManager
    from .owner_chat import OwnerChat


@dataclass
class AppContext:
    cfg: Config
    db: BotDB
    journal: Journal
    history: HistoryStore
    index: IndexWriter
    ingestor: Ingestor
    fts: FtsIndex
    packer: ContextPacker
    llm: LLM
    drafts: "DraftManager | None" = None
    adopter: Adopter | None = None
    feedback: FeedbackLog | None = None     # state/feedback.jsonl (style corrections)
    owner_chat: "OwnerChat | None" = None   # the bot's chat with the owner (topics, cleanup, summary)
