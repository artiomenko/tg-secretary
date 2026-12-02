# Example: one maintenance pass

`before/` is a data folder as the KB agent finds it; `after/` is the expected result of one
correct pass (Variant A in `agent/skill/SKILL.md`) run at **2026-11-05 15:00 +02:00**.
Bot- and owner-owned files (`history/`, `journal.jsonl`, `INDEX.md`, `kb/_owner.md`) are
identical in both. Check with:

```
python scripts/validate_kb.py agent/examples/after --before agent/examples/before
```

Scenario:
- Owner Alexei writes `kb/_owner.md` in English, so the whole KB is English, also for the
  Russian conversation; Cyrillic names stay as written (`Марина Белова`).
- Contacts are keyed by their Telegram user id (contract v2): James Carter is `482910377`,
  Марина Белова is `731004582` (`history/<id>/`, `kb/contacts/<id>.md`, journal `contact`,
  `state/agent.json` keys, topic `contacts`). Topic Timeline lines and `kb/TOPICS.md` use
  their display names.
- James Carter, `482910377` (English): already summarized through `#m231` (journal seq 11). New since
  then: the owner delivers the promised scope late (closes an open item), CSV export moves to
  phase 1, the contract draft arrives (closes another item, creates two for the owner), an
  edit of `#m244` changes net 30 → net 45, a message is deleted (`#m247`, NDA) and retracted.
  Also an **edit of an already summarized message** (`#m230`, budget 30k → 35k, logged in
  the November file) which must be applied as a correction.
- Марина Белова, `731004582` (Russian): new contact (`contact_new`), card created from the template;
  an edited price (12 000 → 15 000 ₽), a multi-line document list, a deleted sticker, a
  photo, a document, an untranscribed voice note, promises on both sides, the INN sent as a
  document (number never recorded).
- No contact is active at 15:00 (last message 09:13), so the cursor moves to seq 43.
- Topics: `northwind-dashboard` updated; `tax-return-2025` created (status `waiting`).
  The James card's Recent list is trimmed to 5 lines.
