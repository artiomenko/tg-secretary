# Changelog

All notable changes are listed here. The format follows [Keep a Changelog](https://keepachangelog.com/),
and versions follow [Semantic Versioning](https://semver.org/).

## [Unreleased]

## [0.2.1] - 2026-12-08

### Action needed

Only if you use Hermes for the knowledge base: updating the bot does not update Hermes' copy of the
skill. Copy `SKILL.md`, `AGENTS.md`, `kb_pass.py` and `validate_kb.py` again and install the gate
script, as in [agent/HERMES_SETUP.md](agent/HERMES_SETUP.md) steps 2–3 and "Save GPU time and tokens".

### Changes

- KB agent: a maintenance pass stays small. `kb_pass.py begin` now prints a work list (one block per
  contact, with the exact command to run) and the cursor, taking at most 60 events that need work per
  pass, so a backlog drains over several passes. The new `kb_pass.py messages` hands the agent only the
  messages it needs, already parsed, a page at a time; the agent no longer reads `journal.jsonl` or
  history files. Before, a large backlog could fill the model context and the pass could loop for hours.
- KB agent: a contact whose card was never written after an import now gets only the import's recent
  window, not the whole imported history.
- KB agent: the skill is shorter (it no longer reads all of AGENTS.md on every pass) and works one
  contact at a time.
- KB agent: new `scripts/kb_gate.py` lets Hermes skip a pass without calling the model when there is
  nothing new, and `kb_pass.py pending` gives the same answer for other schedulers.

## [0.2.0] - 2026-12-08

- Drafts: Send, Edit-and-send and Skip now mark the contact's chat as read in Telegram, up to their
  newest message. This needs the **Read messages** permission in Telegram Business → Chatbots; without
  it the bot tells you once. Auto replies and copy-only cards leave the chat unread.

## [0.1.3] - 2026-12-08

- Drafts: the reply prompt no longer tells the model to fall back to a holding reply ("I'll get back
  to you") or a clarifying question when unsure. You review the draft anyway, so it now tries to answer.
- Drafts: a time stamp like `[00:47]` that the model copied from the chat history is removed from the
  start of the draft, and the prompt now tells the model not to add one.

## [0.1.2] - 2026-12-07

- Bot chat: the 🗂 History topic is gone (the bot deletes it at startup). The line per handled
  draft is now posted outside the topics, so it shows in the chat's "All" view.

## [0.1.1] - 2026-12-03

- Digest: the daily digest and `/digest` replies have a "Read" button that deletes them (and the
  `/digest` command). Messages older than 48 hours can't be deleted, so the button is removed instead.
- The bot's command menu now shows `/digest` in your chat with the bot.
- History topic: when you answer a contact yourself, the line now quotes what you actually wrote,
  not the bot's unsent suggestion.

## [0.1.0] - 2026-12-02

First public release.

- Telegram Business integration: records every connected private chat into Markdown history files.
- Draft / approve flow with Send, Edit, Regen and Skip buttons. Per-contact `draft`, `auto` and
  `ignore` modes.
- Owner commands (`/status`, `/who`, `/topic`, `/find`, `/open`, `/brief`, `/mode`, `/digest`, ...)
  and free-text questions about your chats.
- Group chats: the bot records groups it is added to and drafts replies you send yourself.
- Unanswered-chat nudges, a daily digest and style learning from your own messages and corrections.
- 📥 Inbox and 🗂 History topics in the bot chat.
- Knowledge base maintained by a separate agent (hermes-agent) under a documented file contract.
- Import of past chats from a Telegram Desktop export.
- Optional OpenAI-compatible LLM router with health checks and fallback.
- Windows scripts for an always-on PC: bootstrap, scheduled task, deploy, status, logs, backups.
- Safe updates: the installer installs published releases only (`-Version` to choose), keeps the
  scheduled task's mode, checks `config.toml` against the new version and rolls back if it doesn't
  fit. `python -m secretary --check` validates a config without starting the bot.
- Update notice: once a day the bot checks for a newer release and tells you (`update_check`).
