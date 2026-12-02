"""Tell the owner when a newer release is published on GitHub.

Once a day (bot.update_check = true) the bot asks GitHub for the latest release of the public repo:
one HTTPS GET to api.github.com that carries no chat data, only a generic User-Agent. When the
release is newer than this install, the owner gets ONE message per new version (with the release
notes link and the update command) and /status and the digest show a line until the update is done.
No release yet, no network, rate limits: silently ignored (logged at debug level).
"""
from __future__ import annotations

import json
import logging
import re
import time
from dataclasses import asdict, dataclass
from typing import Any, Awaitable, Callable

from . import __version__

log = logging.getLogger(__name__)

REPO = "artiomenko/tg-secretary"
LATEST_API = f"https://api.github.com/repos/{REPO}/releases/latest"
RELEASES_PAGE = f"https://github.com/{REPO}/releases"
CHECK_EVERY = 24 * 3600
TIMEOUT = 15

KV_LATEST = "update:latest"
KV_NOTIFIED = "update:notified"


@dataclass
class Release:
    tag: str
    url: str
    action_needed: bool = False
    checked: float = 0.0


def parse_version(v: str | None) -> tuple[int, ...] | None:
    """'v0.2.0' / '0.2' / 'v1.2.3-rc1' -> (0, 2, 0) / (0, 2) / (1, 2, 3); garbage -> None."""
    m = re.match(r"^\s*v?(\d+(?:\.\d+)*)", v or "")
    return tuple(int(x) for x in m.group(1).split(".")) if m else None


def is_newer(latest: str | None, installed: str | None = None) -> bool:
    """True when `latest` is a higher version than `installed` (default: this install)."""
    a, b = parse_version(latest), parse_version(installed if installed is not None else __version__)
    if a is None or b is None:
        return False
    n = max(len(a), len(b))
    return a + (0,) * (n - len(a)) > b + (0,) * (n - len(b))


def release_from_api(data: dict[str, Any]) -> Release | None:
    tag = str(data.get("tag_name") or "").strip()
    if not tag or data.get("draft") or data.get("prerelease"):
        return None
    body = str(data.get("body") or "")
    return Release(tag=tag, url=str(data.get("html_url") or f"{RELEASES_PAGE}/tag/{tag}"),
                   action_needed=bool(re.search(r"action needed", body, re.IGNORECASE)),
                   checked=time.time())


async def fetch_latest() -> Release | None:
    """The latest published release, or None (no release yet, offline, rate-limited, ...)."""
    import aiohttp

    headers = {"Accept": "application/vnd.github+json", "User-Agent": f"tg-secretary/{__version__}"}
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=TIMEOUT)) as s:
            async with s.get(LATEST_API, headers=headers) as r:
                if r.status != 200:
                    log.debug("update check: GitHub answered %s", r.status)
                    return None
                return release_from_api(await r.json())
    except Exception as e:  # noqa: BLE001 - never let the update check disturb the bot
        log.debug("update check failed: %s", e)
        return None


def stored(db) -> Release | None:
    raw = db.kv_get(KV_LATEST)
    if not raw:
        return None
    try:
        return Release(**json.loads(raw))
    except (ValueError, TypeError):
        return None


def update_command(app) -> str:
    script = app.cfg.app_dir / "scripts" / "remote-bootstrap.ps1"
    return f"powershell -NoProfile -ExecutionPolicy Bypass -File {script}"


def notice_text(app, rel: Release) -> str:
    lines = [f"🆕 Update available: {rel.tag} (you have v{__version__})",
             f"What's new: {rel.url}"]
    if rel.action_needed:
        lines.append("⚠️ This version needs a change in your setup (e.g. config.toml): "
                     "read the release notes before updating.")
    lines += ["", "To update, run this in PowerShell on the secretary PC:", update_command(app),
              "Your settings and data are kept; if your config doesn't fit the new version, "
              "the update is undone automatically."]
    return "\n".join(lines)


def status_line(app) -> str | None:
    """'🆕 Update available: …' while a newer release is known, else None."""
    if not getattr(app.cfg.bot, "update_check", True):
        return None
    rel = stored(app.db)
    if rel is None or not is_newer(rel.tag):
        return None
    return f"🆕 Update available: {rel.tag} (installed v{__version__}) · {rel.url}"


async def check(app, send: Callable[[str], Awaitable[Any]],
                fetch: Callable[[], Awaitable[Release | None]] = fetch_latest) -> Release | None:
    """One update check: remember the latest release; notify once per newer version."""
    if not getattr(app.cfg.bot, "update_check", True):
        return None
    rel = await fetch()
    if rel is None:
        return None
    app.db.kv_set(KV_LATEST, json.dumps(asdict(rel)))
    if is_newer(rel.tag) and app.db.kv_get(KV_NOTIFIED) != rel.tag:
        app.db.kv_set(KV_NOTIFIED, rel.tag)     # before sending: never repeat, even if sending fails
        await send(notice_text(app, rel))
        log.info("update available: %s (installed %s)", rel.tag, __version__)
    return rel
