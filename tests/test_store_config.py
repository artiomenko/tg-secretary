from pathlib import Path

import pytest

from secretary.common.config import Config, load_config, validate_for_run
from secretary.store import BotDB


def test_store_contacts_messages_drafts(tmp_path):
    db = BotDB(tmp_path / "state" / "bot.db")
    c = db.insert_contact(42, "Anna", "anna_p", "draft", "conn1")
    assert c.tg_id == 42 and c.last_msg_id == 0
    db.update_contact(42, last_msg_id=5, last_msg_ts=10.0)
    assert db.get_contact(42).last_msg_id == 5
    with pytest.raises(ValueError):
        db.update_contact(42, tg_id=1)
    for i in range(1, 6):
        db.record_message(42, i, float(i), from_owner=i % 2 == 0)
    db.mark_deleted(42, [5])
    assert db.count_after(42, 2) == 2
    d = db.create_draft(42, 42, "conn1", 4)
    db.update_draft(d.id, status="pending", text="hi", owner_msg_id=99)
    assert db.get_draft_by_owner_msg(99).text == "hi"
    assert [x.id for x in db.open_drafts(42)] == [d.id]
    db.paused = True
    assert db.paused
    db.upsert_connection("conn1", 7, True, False)
    assert db.get_connection("conn1").can_reply is False


def test_config_env_override(tmp_path, monkeypatch):
    p = tmp_path / "config.toml"
    p.write_text('[telegram]\ntoken="x"\nowner_id=1\n[paths]\ndata_dir="d"\n', encoding="utf-8")
    monkeypatch.setenv("SECRETARY_LLM_API_KEY", "k")
    cfg = load_config(p)
    assert cfg.llm.api_key == "k"
    assert cfg.paths.data_dir == (tmp_path / "d").resolve()
    assert validate_for_run(cfg) == []
    assert cfg.paths.rel(cfg.paths.history_file(42, "2026-11")) == "history/42/2026-11.md"


# ---- check_config / python -m secretary --check ---------------------------------------------
import subprocess
import sys

from secretary.common.config import check_config

GOOD = '[telegram]\ntoken="123:abc"\nowner_id=1\n[paths]\ndata_dir="d"\n'


@pytest.fixture
def no_env(monkeypatch):
    for k in ("SECRETARY_BOT_TOKEN", "SECRETARY_OWNER_ID", "SECRETARY_LLM_API_KEY", "SECRETARY_DATA_DIR"):
        monkeypatch.delenv(k, raising=False)


def _cfg(tmp_path, text):
    p = tmp_path / "config.toml"
    p.write_text(text, encoding="utf-8")
    return p


def test_check_config_ok(tmp_path, no_env):
    assert check_config(_cfg(tmp_path, GOOD)) == []


def test_check_config_problems(tmp_path, no_env):
    assert "not found" in check_config(tmp_path / "missing.toml")[0]
    unknown = check_config(_cfg(tmp_path, GOOD + "[bot]\nnew_setting = 1\n"))
    assert len(unknown) == 1 and "new_setting" in unknown[0]
    assert "not valid TOML" in check_config(_cfg(tmp_path, GOOD + "[bot\n"))[0]
    assert "default_mode" in check_config(_cfg(tmp_path, GOOD + '[bot]\ndefault_mode="loud"\n'))[0]
    no_token = check_config(_cfg(tmp_path, '[telegram]\nowner_id=1\n'))
    assert any("telegram.token" in p for p in no_token)


def test_main_check_flag_exit_codes(tmp_path, no_env):
    root = Path(__file__).resolve().parents[1]
    ok = subprocess.run([sys.executable, "-m", "secretary", "-c", str(_cfg(tmp_path, GOOD)), "--check"],
                        cwd=root, capture_output=True, text=True)
    assert ok.returncode == 0 and "config OK" in ok.stdout
    bad = subprocess.run([sys.executable, "-m", "secretary", "-c",
                          str(_cfg(tmp_path, GOOD + "[bot]\nnew_setting = 1\n")), "--check"],
                         cwd=root, capture_output=True, text=True)
    assert bad.returncode == 2 and "new_setting" in bad.stderr
