# Changelog

All notable changes are listed here. The format follows [Keep a Changelog](https://keepachangelog.com/),
and versions follow [Semantic Versioning](https://semver.org/).

## [Unreleased]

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
