# Private AI Telegram Secretary

[![tests](https://github.com/artiomenko/tg-secretary/actions/workflows/tests.yml/badge.svg)](https://github.com/artiomenko/tg-secretary/actions/workflows/tests.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue)

**Never miss a Telegram message again.** A personal AI secretary for your own Telegram account.
It connects through **Telegram Business**, records your chats as plain Markdown files, drafts replies with an LLM using what it knows about each
contact, and lets you **approve, edit, regenerate or skip** each draft with one tap. A separate KB
agent turns the raw history into contact cards and topic files, so you can also ask questions such as
"what did Anna say about the invoice?".

**Private by design**: everything is stored as human-readable files in a folder you own, and the
recommended setup runs the AI model on your own PC (PolyStrata with Gemma 4), so your conversations
never leave your home.

## Why I built this

I get messages from dozens of people every day, private and work, all in Telegram. A chat list only
shows what came in last: anything older slides down under newer chats and is easily forgotten. Things
got lost: a question I meant to answer in the evening, a promise to send something, a friend waiting
for a reply. Keeping all of that in my head was tiring.

So I built a secretary that does the remembering for me:

- **Nothing slips through.** Every new message turns into a card in one inbox, with a ready-made
  reply. A card stays there until I send, edit or skip it, and the bot reminds me about chats I
  haven't answered.
- **Less thinking per message.** Most replies take one tap on **Send**; for the rest I write my own
  text or ask for a different draft.
- **It remembers for me.** Every conversation is saved, and I can ask "what did Anna say about the
  invoice?" instead of scrolling back for weeks.
- **It stays private.** The AI model runs on my own PC, so none of these conversations go to a cloud
  service.

### The idea: simple, built from what already exists

The goal was a simple solution, not a new platform. Instead of building everything from scratch, it
uses, and sometimes rethinks, tools that already exist:

- **Telegram Premium's Business features do the hard part.** Telegram Business lets a bot work
  *inside your own account*: it sees your private chats and can reply on your behalf, the way the
  business "chatbots" feature is meant to. There's no awkward "add the bot to every chat", no second
  account, and no unofficial login that could get your account banned.
- **Topics become navigation.** Telegram's forum topics are rethought as folders inside the bot chat:
  📥 **Inbox** holds the cards waiting for you, and 🗂 **History** keeps what's done. Your work queue
  is one tap away and never mixed with old noise.
- **An old computer instead of a server.** It runs at home on any Windows PC that can stay on, even a
  retired one. There's no hosting to rent, no server to administer and no monthly bill, and the same
  PC runs the local AI model.
- **Hermes Agent for the background work.** [Hermes](https://hermes-agent.nousresearch.com/) has a
  built-in scheduler ("cron jobs": tasks that run by themselves on a timetable). Every 10 minutes it
  reads what the bot recorded and updates contact cards and topic files; once a week it tidies and
  compacts them. Hermes runs natively on Windows, with its own desktop app, so none of this needs
  Linux or the cloud. You can also simply chat with it about your data
  ([more](docs/kb-agent.md)).

## Who is this for

**People who want a private AI assistant for their Telegram, not only developers.** No programming
is needed: if you can install an app, paste a command and edit a text file in Notepad, you can set it
up with the [step-by-step Windows guide](docs/install-windows.md). You need:

- **Telegram Premium** (for Telegram Business),
- a **Windows 10/11 PC** that can stay on, ideally with an NVIDIA graphics card with 8 GB+ memory for
  the local AI model,
- about an hour for the setup.

> ⚠️ For real privacy, run it on a **dedicated computer without cloud AI apps** (ChatGPT, Claude,
> Copilot, Gemini desktop apps...): any app on the same PC could read your saved chats.
> [Why](docs/local-models.md#use-a-separate-dedicated-computer).

## Features

<p align="center">
  <img src="docs/images/draft-cards.webp" width="250" alt="Draft cards for incoming messages, each with Send, Edit, Regen and Skip buttons">
  <img src="docs/images/edit-draft.webp" width="250" alt="After tapping Edit, the bot asks for your own text">
  <img src="docs/images/edit-sent.webp" width="250" alt="The bot confirms your edited text was sent to the contact">
</p>
<p align="center"><sub>Incoming messages with drafts · writing your own reply with Edit · confirmation that it was sent</sub></p>

- **Draft and approve**: a draft for every incoming message burst, with **Send / Edit / Regen / Skip**.
  Quote a draft with an instruction ("shorter, propose Friday") to rewrite it.
- **Per-contact modes**: `draft` (default), `auto` (send and notify you) or `ignore`.
- **Ask about your chats**: `/who`, `/topic`, `/find`, `/open`, `/brief`, a daily `/digest`, or just
  ask in plain words.
- **Nudges** for chats you haven't answered yet.
- **Learns your style** from your own messages and the drafts you corrected.
- **Group chats**: suggests replies when someone addresses you; you send them yourself.
- **Tidy bot chat**: 📥 Inbox and 🗂 History topics; handled cards clean themselves up.
- **Import past chats** from a Telegram Desktop export.
- **Runs on local models**: PolyStrata, Strata, RustingStrata, Ollama, LM Studio, or any
  OpenAI-compatible service.
- **Hermes integration**: the [Hermes](https://hermes-agent.nousresearch.com/) agent (with a Windows
  app) keeps the knowledge base up to date, and you can chat with it about your data.

## How it works

```
 Telegram (your account, via Telegram Business)
          |
          v
 secretary bot  --records-->  data folder: plain Markdown files  <--updates--  Hermes (KB agent)
          |                   (history, contact cards, topics)                     |
          |                                                                        |
          +----------------------->  local AI model on your PC  <------------------+
          |                          (PolyStrata + Gemma 4)
          v
 your bot chat: draft  [Send] [Edit] [Regen] [Skip]
```

Why Markdown files, why two programs, why Telegram Business: see
[How it works and why](docs/architecture.md).

## Get started

**Non-developers**: follow **[Install on Windows, step by step](docs/install-windows.md)**.

**Developers** (Python 3.11+):

```powershell
git clone https://github.com/artiomenko/tg-secretary.git
cd tg-secretary
py -3.12 -m venv .venv; .\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
Copy-Item config.example.toml config.toml   # then set token, owner_id and [llm]
python -m secretary -c config.toml
```

**Updates**: the bot tells you when a new release is out; updating is one command, keeps your
settings, and is undone automatically if your config doesn't fit
([details](docs/install-windows.md#updating)).

## Documentation

| Guide | What's in it |
|---|---|
| [Install on Windows (step by step)](docs/install-windows.md) | everything from zero, for non-developers |
| [Choosing the AI model](docs/local-models.md) | why local, PolyStrata + Gemma 4, alternatives, the dedicated-PC advice |
| [User guide](docs/user-guide.md) | draft cards, modes, commands, questions, nudges, style, groups |
| [Knowledge base agent (Hermes)](docs/kb-agent.md) | contact cards and topics; chatting with your data |
| [Importing past chats](docs/importing.md) | bring in your history from Telegram Desktop |
| [Data and privacy](docs/data-and-privacy.md) | what is stored where, what the model sees |
| [How it works and why](docs/architecture.md) | design choices: Markdown files, bot + agent, Telegram Business |
| [Configuration](docs/configuration.md) | every `config.toml` setting |
| [Running on a separate PC (advanced)](docs/deployment.md) | remote management over SSH, LLM router, backups, scripts |
| [Troubleshooting and FAQ](docs/troubleshooting.md) | common problems and answers |
| [Getting started overview](docs/getting-started.md) | the short version, plus the developer setup |

Developers: [CONTRIBUTING.md](CONTRIBUTING.md), the bot–agent file contract in
[agent/CONTRACT.md](agent/CONTRACT.md), and the [changelog](CHANGELOG.md).

## Security

Keep `config.toml`, the data folder and backups private; they hold your token and your chats. Report
vulnerabilities privately as described in [SECURITY.md](SECURITY.md).

## License

[MIT](LICENSE) © 2026 artiomenko. Third-party components and their licenses are listed in
[THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).

This is an independent project, **not affiliated with or endorsed by Telegram**. Telegram is a
trademark of Telegram FZ-LLC.
