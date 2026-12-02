import tomllib
from pathlib import Path
from types import SimpleNamespace

import pytest

import secretary
from secretary import updates
from secretary.common.config import Config, Paths, TelegramCfg
from secretary.store import BotDB
from secretary.updates import Release, is_newer, parse_version, release_from_api

ROOT = Path(__file__).resolve().parents[1]


def test_version_matches_pyproject():
    meta = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert secretary.__version__ == meta["project"]["version"]


def test_parse_and_compare_versions():
    assert parse_version("v0.2.0") == (0, 2, 0)
    assert parse_version("1.10") == (1, 10)
    assert parse_version("v1.2.3-rc1") == (1, 2, 3)
    assert parse_version("garbage") is None and parse_version(None) is None
    assert is_newer("v0.2.0", "0.1.0")
    assert is_newer("v0.10.0", "0.9.9")
    assert not is_newer("v0.1.0", "0.1.0")
    assert not is_newer("v0.1", "0.1.0")
    assert not is_newer("v0.0.9", "0.1.0")
    assert not is_newer("nightly", "0.1.0")


def test_release_from_api():
    r = release_from_api({"tag_name": "v0.2.0", "html_url": "https://x/rel",
                          "body": "## Changes\n### Action needed\nRename `foo`."})
    assert (r.tag, r.url, r.action_needed) == ("v0.2.0", "https://x/rel", True)
    assert release_from_api({"tag_name": "v0.2.0", "body": "fixes"}).action_needed is False
    assert release_from_api({"tag_name": "v0.3.0", "prerelease": True}) is None
    assert release_from_api({}) is None


@pytest.fixture
def app(tmp_path):
    cfg = Config(telegram=TelegramCfg(token="123:abc", owner_id=1), paths=Paths(tmp_path / "data"),
                 app_dir=tmp_path / "app")
    return SimpleNamespace(cfg=cfg, db=BotDB(":memory:"))


def _fetcher(*releases):
    seq = list(releases)

    async def fetch():
        return seq.pop(0) if seq else None
    return fetch


async def test_check_notifies_once_per_new_version(app, monkeypatch):
    monkeypatch.setattr(updates, "__version__", "0.1.0")
    sent = []

    async def send(text):
        sent.append(text)

    newer = Release("v0.2.0", "https://github.com/x/releases/tag/v0.2.0", action_needed=True)
    fetch = _fetcher(newer, newer, Release("v0.1.0", "u"), Release("v0.3.0", "u3"))
    await updates.check(app, send, fetch)
    assert len(sent) == 1
    assert "v0.2.0" in sent[0] and "you have v0.1.0" in sent[0] and "needs a change" in sent[0]
    assert str(app.cfg.app_dir / "scripts" / "remote-bootstrap.ps1") in sent[0]
    assert "v0.2.0" in updates.status_line(app)

    await updates.check(app, send, fetch)           # same version again (e.g. after a restart)
    assert len(sent) == 1
    await updates.check(app, send, fetch)           # GitHub says the installed version is the latest
    assert len(sent) == 1 and updates.status_line(app) is None
    await updates.check(app, send, fetch)           # another new version -> one more notice
    assert len(sent) == 2 and "v0.3.0" in sent[1] and "needs a change" not in sent[1]


async def test_check_quiet_when_offline_or_disabled(app):
    sent = []

    async def send(text):
        sent.append(text)

    assert await updates.check(app, send, _fetcher(None)) is None
    app.cfg.bot.update_check = False
    assert await updates.check(app, send, _fetcher(Release("v99.0.0", "u"))) is None
    assert sent == [] and updates.status_line(app) is None


async def test_fetch_latest_never_raises(monkeypatch):
    monkeypatch.setattr(updates, "LATEST_API", "http://127.0.0.1:9/nothing-listens-here")
    assert await updates.fetch_latest() is None
