# Data and privacy

Everything the bot knows is stored as plain files in a data folder you own. Nothing is sent anywhere
except to Telegram and to the LLM endpoint you configure.

## What goes where

| Destination | What it receives |
|---|---|
| Telegram | the replies you approve (or `auto` replies), and the bot's messages to you |
| Your LLM endpoint | for each draft, nudge, brief or question: your owner profile (`kb/_owner.md`), the contact card, related topics, recent messages and style examples |
| The KB agent's LLM | new history and journal entries, to update cards and topics |
| GitHub (api.github.com) | once a day: "what is the latest release?" for the update notice. Nothing about you or your chats is sent; turn it off with `update_check = false` |
| Nowhere else | no telemetry, no analytics, no other network calls |

**Use a local model** (recommended: PolyStrata with Gemma 4, see
[Choosing the AI model](local-models.md)) for both the bot and the KB agent, and the "LLM" rows above
never leave your PC. The optional [LLM router](deployment.md#llm-router) can prefer a local model on
another PC in your home network and fall back to the one on the secretary PC.

## Two rules that keep it private

1. **Use a local model** for both the bot and Hermes, so the model sees your chats only on your PC.
   Why and how: [Choosing the AI model](local-models.md#why-a-local-model).
2. **Use a dedicated computer without cloud AI apps.** The data folder is plain text; any app that can
   read your files can read it, and a cloud AI desktop app or coding agent could send it to its
   provider. Windows offers no simple way to fence one folder off from such apps.
   Checklist: [Use a separate, dedicated computer](local-models.md#use-a-separate-dedicated-computer).

## Data layout

```
<data_dir>/
  history/<id>/<YYYY-MM>.md     bot    raw conversation per contact and month (append-only)
  history/_import/<key>/        bot    imported chats not yet linked to a contact
  journal.jsonl                 bot    change log consumed by the agent
  INDEX.md                      bot    contact overview (mode, last message, unsummarised count)
  kb/_owner.md                  you    persona, style, rules
  kb/contacts/<id>.md           agent  contact cards (you may edit the "## Profile" section)
  kb/topics/<slug>.md           agent  topic files;  kb/TOPICS.md = topic index
  state/agent.json              agent  agent cursor
  state/bot.db                  bot    SQLite: connections, contacts, modes, drafts, search cache
  state/import.json             bot    Telegram export import state
  state/feedback.jsonl          bot    style corrections: draft vs. what you sent (append-only)
  logs/secretary.log            bot    rotating log (1 MB x 3)
```

`<id>` is the contact's Telegram user id (e.g. `482910377`); display names live in the card's `name`
and in `INDEX.md`. Topic slugs are name-based (`northwind-dashboard`), chosen by the agent.

Every file has a single writer, and non-append writes are atomic (write `.tmp`, then rename). Details
are in [agent/CONTRACT.md](../agent/CONTRACT.md). For a complete fictional example see
[agent/examples/](../agent/examples/README.md).

## Keeping it private

- The data folder, `config.toml` and backups are git-ignored. Keep them out of any repository, cloud
  sync folder or issue you open.
- Commands and questions are answered only for `owner_id`.
- Logs can contain names and message snippets: redact them before sharing.
- See [SECURITY.md](../SECURITY.md) for token handling and reporting vulnerabilities.
