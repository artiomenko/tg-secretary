#!/usr/bin/env python3
"""Pre-run gate for the scheduled KB pass: wake the agent (and the LLM) only when there is work.

Hermes cron runs it before each `secretary-kb-pass` (job field `script`; it must sit in
$HERMES_HOME/scripts/). Its last stdout line decides: `{"wakeAgent": false}` skips the run
without any model call. Same answer as `kb_pass.py pending`, but stdlib only, so it runs
under any Python. Set DATA_DIR below (the installer replaces the placeholder), or pass the
data folder as the first argument.
"""
from __future__ import annotations

import datetime as dt
import json
import sys
from pathlib import Path

DATA_DIR = "{{DATA_DIR}}"
LOCK_STALE = dt.timedelta(minutes=30)


def pending(root: Path, now: dt.datetime) -> tuple[bool, str]:
    lock = root / "state" / "agent.lock"
    if lock.exists():
        try:
            t = dt.datetime.fromisoformat(lock.read_text(encoding="utf-8").strip().replace("Z", "+00:00"))
            if t.tzinfo is None:
                raise ValueError
        except (OSError, ValueError, UnicodeDecodeError):
            t = dt.datetime.fromtimestamp(lock.stat().st_mtime).astimezone()
        if now - t < LOCK_STALE:
            return False, "BUSY: a KB pass is running"
    state_path = root / "state" / "agent.json"
    seq = json.loads(state_path.read_text(encoding="utf-8")).get("journal_seq", 0) if state_path.exists() else 0
    last = 0
    journal = root / "journal.jsonl"
    if journal.exists():
        for line in journal.read_text(encoding="utf-8").splitlines():
            try:
                obj = json.loads(line)
            except ValueError:
                break          # an incomplete last line, as kb_pass.py treats it
            if isinstance(obj, dict) and isinstance(obj.get("seq"), int):
                last = obj["seq"]
    if last > seq:
        return True, f"PENDING: {last - seq} new journal events after seq {seq}"
    return False, f"NOTHING TO DO: no journal events after seq {seq}"


def main(argv: list[str]) -> int:
    root = Path(argv[1] if len(argv) > 1 else DATA_DIR)
    try:
        wake, msg = pending(root, dt.datetime.now().astimezone())
    except (OSError, ValueError) as e:
        wake, msg = True, f"gate error ({e}); running the pass to report it"
    print(msg)
    print(json.dumps({"wakeAgent": wake}))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
