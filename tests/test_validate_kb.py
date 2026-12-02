"""Tests for scripts/validate_kb.py against agent/examples and mutated copies."""
from __future__ import annotations

import importlib.util
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
EXAMPLES = ROOT / "agent" / "examples"
BEFORE = EXAMPLES / "before"
AFTER = EXAMPLES / "after"
SCRIPT = ROOT / "scripts" / "validate_kb.py"

_spec = importlib.util.spec_from_file_location("validate_kb", SCRIPT)
validate_kb = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(validate_kb)


def run(data_dir: Path, before: Path | None = None) -> list[str]:
    return validate_kb.Validator(data_dir, before).run()


def edit(path: Path, old: str, new: str) -> None:
    text = path.read_text(encoding="utf-8")
    assert old in text, f"{old!r} not in {path}"
    path.write_text(text.replace(old, new, 1), encoding="utf-8", newline="\n")


@pytest.fixture
def after(tmp_path: Path) -> Path:
    dst = tmp_path / "after"
    shutil.copytree(AFTER, dst)
    return dst


def test_examples_after_valid_against_before():
    assert run(AFTER, BEFORE) == []


def test_examples_before_valid():
    assert run(BEFORE) == []


def test_cli_ok_and_exit_codes(after: Path):
    ok = subprocess.run([sys.executable, str(SCRIPT), str(AFTER), "--before", str(BEFORE)],
                        capture_output=True, text=True, encoding="utf-8")
    assert ok.returncode == 0, ok.stdout + ok.stderr
    edit(after / "kb" / "contacts" / "482910377.md", "Head of data", "CTO")
    bad = subprocess.run([sys.executable, str(SCRIPT), str(after), "--before", str(BEFORE)],
                         capture_output=True, text=True, encoding="utf-8")
    assert bad.returncode == 1
    assert "kb/contacts/482910377.md: Profile section changed" in bad.stdout


def test_modified_profile(after: Path):
    edit(after / "kb" / "contacts" / "482910377.md",
         "Referred by Priya Nair.", "Referred by Priya Nair (agent note).")
    errors = run(after, BEFORE)
    assert errors == ["kb/contacts/482910377.md: Profile section changed (must be preserved byte-for-byte)"]


def test_profile_whitespace_change_detected(after: Path):
    edit(after / "kb" / "contacts" / "482910377.md",
         "legal team.\n\n## Key facts", "legal team.\n## Key facts")
    assert any("Profile section changed" in e for e in run(after, BEFORE))


def test_missing_section(after: Path):
    path = after / "kb" / "contacts" / "731004582.md"
    text = path.read_text(encoding="utf-8")
    path.write_text(text[: text.index("## Recent")], encoding="utf-8", newline="\n")
    assert "kb/contacts/731004582.md: missing section 'Recent'" in run(after)


def test_sections_out_of_order(after: Path):
    path = after / "kb" / "topics" / "tax-return-2025.md"
    text = path.read_text(encoding="utf-8")
    text = text.replace("## Decisions", "## TMP").replace("## Timeline", "## Decisions").replace("## TMP", "## Timeline")
    path.write_text(text, encoding="utf-8", newline="\n")
    assert any(e.startswith("kb/topics/tax-return-2025.md: sections out of order") for e in run(after))


def test_too_many_key_facts(after: Path):
    extra = "".join(f"- Extra fact number {i} <!-- 2026-11-05 -->\n" for i in range(25))
    edit(after / "kb" / "contacts" / "482910377.md", "\n## Open items", extra + "\n## Open items")
    errors = run(after)
    assert "kb/contacts/482910377.md: Key facts has 35 bullets (max 30)" in errors


def test_too_many_recent_and_long_summary(after: Path):
    path = after / "kb" / "contacts" / "731004582.md"
    edit(path, "## Recent\n", "## Recent\n" + "- 2026-10-01: older.\n" * 3)
    edit(path, "taxpayer account.\n", "taxpayer account. " + "word " * 100 + "\n")
    errors = run(after)
    assert "kb/contacts/731004582.md: Recent has 6 entries (max 5)" in errors
    assert any(e.startswith("kb/contacts/731004582.md: Summary has") for e in errors)


def test_cursor_beyond_journal(after: Path):
    path = after / "state" / "agent.json"
    state = json.loads(path.read_text(encoding="utf-8"))
    state["journal_seq"] = 99
    path.write_text(json.dumps(state), encoding="utf-8")
    assert run(after) == ["state/agent.json: journal_seq 99 is beyond the last journal seq 43"]


def test_card_and_state_disagree(after: Path):
    edit(after / "kb" / "contacts" / "482910377.md", "summarized_through: 248", "summarized_through: 247")
    assert "kb/contacts/482910377.md: summarized_through 247 != state/agent.json value 248" in run(after)


def test_summarized_through_beyond_history(after: Path):
    edit(after / "kb" / "contacts" / "482910377.md", "summarized_through: 248", "summarized_through: 999")
    path = after / "state" / "agent.json"
    path.write_text(path.read_text(encoding="utf-8").replace("248", "999"), encoding="utf-8")
    assert run(after) == [
        "kb/contacts/482910377.md: summarized_through 999 is beyond the last history message id 248"]


def test_bot_file_modified(after: Path):
    with open(after / "journal.jsonl", "a", encoding="utf-8", newline="\n") as f:
        f.write('{"seq":44,"ts":"2026-11-05T15:01:00+02:00","event":"sync_request","contact":"482910377"}\n')
    edit(after / "history" / "731004582" / "2026-11.md", "Подам сам", "Подам сама")
    errors = run(after, BEFORE)
    assert "journal.jsonl: bot-owned file changed" in errors
    assert "history/731004582/2026-11.md: bot-owned file changed" in errors


def test_unknown_topic_slug(after: Path):
    edit(after / "kb" / "contacts" / "482910377.md",
         "topics: [northwind-dashboard]", "topics: [northwind-dashboard, phase-2]")
    assert run(after) == [
        "kb/contacts/482910377.md: unknown topic slug 'phase-2' (no kb/topics/phase-2.md)"]


def test_topic_missing_from_index(after: Path):
    shutil.copy(after / "kb" / "topics" / "tax-return-2025.md", after / "kb" / "topics" / "tax-refund.md")
    errors = run(after)
    assert "kb/TOPICS.md: topic 'tax-refund' is not listed" in errors


def test_invalid_frontmatter_and_card_name(after: Path):
    src = after / "kb" / "contacts" / "731004582.md"
    bad = after / "kb" / "contacts" / "marina-belova.md"
    shutil.move(src, bad)
    edit(bad, "tg_id: 731004582", "tg_id: abc")
    errors = run(after)
    assert any(e.startswith("kb/contacts/marina-belova.md: invalid contact id 'marina-belova'") for e in errors)
    assert any("frontmatter 'tg_id' missing or not an integer" in e for e in errors)


def test_card_file_name_must_equal_tg_id(after: Path):
    edit(after / "kb" / "contacts" / "731004582.md", "tg_id: 731004582", "tg_id: 731004583")
    errors = run(after)
    assert "kb/contacts/731004582.md: frontmatter tg_id 731004583 does not match the file name '731004582'" in errors


def test_topic_unknown_contact_id(after: Path):
    edit(after / "kb" / "topics" / "tax-return-2025.md",
         "contacts: [731004582]", "contacts: [731004582, 555000111]")
    assert run(after) == [
        "kb/topics/tax-return-2025.md: unknown contact id '555000111' (no kb/contacts/555000111.md)"]


def test_topic_contacts_as_strings_accepted_and_slugs_rejected(after: Path):
    path = after / "kb" / "topics" / "tax-return-2025.md"
    edit(path, "contacts: [731004582]", "contacts: ['731004582']")
    assert run(after) == []
    edit(path, "contacts: ['731004582']", "contacts: [marina-belova]")
    assert run(after) == ["kb/topics/tax-return-2025.md: invalid contact id 'marina-belova' in contacts"]


def test_agent_state_version_and_keys(after: Path):
    path = after / "state" / "agent.json"
    state = json.loads(path.read_text(encoding="utf-8"))
    state["version"] = 1
    state["contacts"]["james-carter"] = state["contacts"].pop("482910377")
    path.write_text(json.dumps(state), encoding="utf-8")
    errors = run(after)
    assert "state/agent.json: 'version' must be 2" in errors
    assert any(e.startswith("state/agent.json: invalid contact id 'james-carter'") for e in errors)
    assert "kb/contacts/482910377.md: contact missing from state/agent.json contacts" in errors
    assert "state/agent.json: contacts.james-carter has no card kb/contacts/james-carter.md" in errors


def test_reserved_device_name_slug_rejected(after: Path):
    edit(after / "kb" / "contacts" / "482910377.md",
         "topics: [northwind-dashboard]", "topics: [northwind-dashboard, con]")
    assert run(after) == ["kb/contacts/482910377.md: invalid topic slug 'con' in topics"]
    assert validate_kb.SLUG_RE.match("con-1") and validate_kb.SLUG_RE.match("console")


def test_contact_author_labels_accepted(after: Path):
    # history written by the bot for a contact whose display name is "Me" / contains markup
    path = after / "history" / "482910377" / "2026-11.md"
    with open(path, "a", encoding="utf-8", newline="\n") as f:
        f.write("- 2026-11-05 15:30 #m249 **Me (contact):** hi\n"
                "- 2026-11-05 15:31 #m250 **Bob꞉ x:** hello\n")
    assert run(after) == []
    assert validate_kb.Validator(after, None).history_info("482910377")[0] == 250


def test_leftover_tmp_file(after: Path):
    (after / "kb" / "contacts" / "482910377.md.tmp").write_text("x", encoding="utf-8")
    assert run(after) == ["kb/contacts/482910377.md.tmp: leftover temporary file (interrupted atomic write?)"]


def test_card_name_must_match_journal(after: Path):
    card = after / "kb" / "contacts" / "731004582.md"
    edit(card, "name: Марина Белова", "name: Marina Belova")
    errs = run(after)
    assert any("731004582.md: name 'Marina Belova' differs from the name in the journal" in e for e in errs)
    # a later rename event makes the new name the expected one
    j = after / "journal.jsonl"
    j.write_text(j.read_text(encoding="utf-8") + json.dumps(
        {"seq": 44, "ts": "2026-11-05T16:00:00+02:00", "event": "rename", "contact": "731004582",
         "name": "Marina Belova"}, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")
    assert not [e for e in run(after) if "differs from the name" in e]


def test_agent_state_override(after: Path):
    state = json.loads((after / "state" / "agent.json").read_text(encoding="utf-8"))
    state["journal_seq"] = 99
    errs = validate_kb.Validator(after, agent_state=state).run()
    assert any("journal_seq 99 is beyond" in e for e in errs)
    assert not validate_kb.Validator(after).run()
