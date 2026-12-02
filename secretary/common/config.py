"""Configuration loading (config.toml + env overrides) and data-folder paths."""
from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Any

MODES = ("draft", "auto", "ignore")


@dataclass
class TelegramCfg:
    token: str = ""
    owner_id: int = 0


@dataclass
class LLMCfg:
    base_url: str = "https://api.openai.com/v1"
    api_key: str = ""
    model: str = "gpt-4o-mini"
    temperature: float = 0.4
    timeout: float = 60
    max_retries: int = 2
    json_mode: bool = True
    tools: bool = True
    # extra JSON fields merged into every chat request body (server-specific options,
    # e.g. {chat_template_kwargs = {enable_thinking = false}} to switch off reasoning)
    extra_body: dict[str, Any] = field(default_factory=dict)


@dataclass
class BotCfg:
    default_mode: str = "draft"
    debounce_seconds: float = 20
    draft_expiry_hours: float = 24
    context_budget_tokens: int = 3000
    tail_cap: int = 30
    tail_fallback: int = 10
    index_interval_seconds: float = 30
    fts_rescan_seconds: float = 300
    digest_time: str = "09:00"
    language_hint: str = ""
    # nudges about chats whose newest message is the contact's (0 hours = off)
    nudge_after_hours: float = 4
    nudge_interval_minutes: float = 30
    nudge_lookback_days: float = 14
    nudge_max_per_run: int = 3
    # groups (CONTRACT §12): ask the LLM whether each new group batch is addressed to the owner;
    # false = draft only when the owner is @mentioned or replied to (no LLM call per message)
    group_classify: bool = True
    # style learning: the owner's own messages and draft corrections shown to the reply LLM (0 = off)
    style_examples_contact: int = 5
    style_examples_global: int = 5
    style_corrections: int = 5
    style_global: bool = True       # also use (privacy-filtered) items from other chats
    # bot chat tidiness: 📥 Inbox / 🗂 History topics (topic mode on in @BotFather), cards deleted once
    # handled, short notes and command answers deleted after a while (0 = keep), cards re-posted
    # before Telegram's 48 h delete limit
    dm_topics: bool = True
    dm_card_linger_seconds: float = 4
    dm_note_ttl_seconds: float = 60
    dm_command_ttl_seconds: float = 600
    dm_card_refresh_hours: float = 44
    # once a day ask GitHub for the latest release number and tell the owner about a newer one
    update_check: bool = True


@dataclass
class Paths:
    """All data-folder locations defined by agent/CONTRACT.md."""

    data_dir: Path

    @property
    def history_dir(self) -> Path:
        return self.data_dir / "history"

    @property
    def journal(self) -> Path:
        return self.data_dir / "journal.jsonl"

    @property
    def index_md(self) -> Path:
        return self.data_dir / "INDEX.md"

    @property
    def kb_dir(self) -> Path:
        return self.data_dir / "kb"

    @property
    def contacts_dir(self) -> Path:
        return self.kb_dir / "contacts"

    @property
    def topics_dir(self) -> Path:
        return self.kb_dir / "topics"

    @property
    def owner_md(self) -> Path:
        return self.kb_dir / "_owner.md"

    @property
    def topics_md(self) -> Path:
        return self.kb_dir / "TOPICS.md"

    @property
    def state_dir(self) -> Path:
        return self.data_dir / "state"

    @property
    def agent_state(self) -> Path:
        return self.state_dir / "agent.json"

    @property
    def bot_db(self) -> Path:
        return self.state_dir / "bot.db"

    @property
    def feedback(self) -> Path:
        """Bot-owned, append-only: draft suggestion vs. what the owner actually sent."""
        return self.state_dir / "feedback.jsonl"

    @property
    def logs_dir(self) -> Path:
        return self.data_dir / "logs"

    def history_file(self, contact_id: int, month: str) -> Path:
        """contact_id = Telegram user id; month = 'YYYY-MM'."""
        return self.history_dir / str(contact_id) / f"{month}.md"

    def card(self, contact_id: int) -> Path:
        return self.contacts_dir / f"{contact_id}.md"

    def topic(self, slug: str) -> Path:
        return self.topics_dir / f"{slug}.md"

    def rel(self, path: Path) -> str:
        """Path relative to data_dir with forward slashes (as used in journal/INDEX)."""
        return path.relative_to(self.data_dir).as_posix()

    def ensure(self) -> None:
        for d in (self.history_dir, self.contacts_dir, self.topics_dir, self.state_dir, self.logs_dir):
            d.mkdir(parents=True, exist_ok=True)


@dataclass
class Config:
    telegram: TelegramCfg = field(default_factory=TelegramCfg)
    llm: LLMCfg = field(default_factory=LLMCfg)
    bot: BotCfg = field(default_factory=BotCfg)
    paths: Paths = field(default_factory=lambda: Paths(Path("data").resolve()))
    app_dir: Path = field(default_factory=lambda: Path.cwd())


def _fill(cls: type, data: dict[str, Any], section: str) -> Any:
    known = {f.name for f in fields(cls)}
    unknown = set(data) - known
    if unknown:
        raise ValueError(f"Unknown config keys in [{section}]: {sorted(unknown)} "
                         "(misspelled, or no longer used by this version)")
    return cls(**data)


def load_config(path: str | Path = "config.toml") -> Config:
    """Load config.toml (missing file is allowed if env vars provide secrets)."""
    path = Path(path)
    raw: dict[str, Any] = {}
    if path.exists():
        with path.open("rb") as f:
            raw = tomllib.load(f)
    app_dir = path.resolve().parent

    # [router] is read by secretary.llm_router only
    tg = _fill(TelegramCfg, raw.get("telegram", {}), "telegram")
    llm = _fill(LLMCfg, raw.get("llm", {}), "llm")
    bot = _fill(BotCfg, raw.get("bot", {}), "bot")
    data_dir = Path(raw.get("paths", {}).get("data_dir", "data"))
    if not data_dir.is_absolute():
        data_dir = app_dir / data_dir

    env = os.environ
    if env.get("SECRETARY_BOT_TOKEN"):
        tg.token = env["SECRETARY_BOT_TOKEN"]
    if env.get("SECRETARY_OWNER_ID"):
        tg.owner_id = int(env["SECRETARY_OWNER_ID"])
    if env.get("SECRETARY_LLM_API_KEY"):
        llm.api_key = env["SECRETARY_LLM_API_KEY"]
    if env.get("SECRETARY_DATA_DIR"):
        data_dir = Path(env["SECRETARY_DATA_DIR"])

    if bot.default_mode not in MODES:
        raise ValueError(f"bot.default_mode must be one of {MODES}")
    return Config(telegram=tg, llm=llm, bot=bot, paths=Paths(data_dir.resolve()), app_dir=app_dir)


def check_config(path: str | Path = "config.toml") -> list[str]:
    """Problems that would stop the bot from starting with this config file ([] = OK).

    Used by `python -m secretary --check` and by the installer before it switches to a new version.
    """
    path = Path(path)
    if not path.exists():
        return [f"{path} not found"]
    try:
        cfg = load_config(path)
    except tomllib.TOMLDecodeError as e:
        return [f"{path}: not valid TOML ({e})"]
    except (ValueError, TypeError) as e:  # unknown keys, bad values, bad default_mode
        return [f"{path}: {e}"]
    return validate_for_run(cfg)


def validate_for_run(cfg: Config) -> list[str]:
    """Return a list of human-readable problems that prevent the bot from running."""
    problems = []
    if not cfg.telegram.token:
        problems.append("telegram.token is empty (or set SECRETARY_BOT_TOKEN)")
    if not cfg.telegram.owner_id:
        problems.append("telegram.owner_id is 0 (or set SECRETARY_OWNER_ID)")
    if not cfg.llm.base_url:
        problems.append("llm.base_url is empty")
    return problems
