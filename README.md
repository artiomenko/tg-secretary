# Private AI Telegram Secretary

[![tests](https://github.com/artiomenko/tg-secretary/actions/workflows/tests.yml/badge.svg)](https://github.com/artiomenko/tg-secretary/actions/workflows/tests.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue)

A personal secretary for your own Telegram account. It connects through **Telegram Business**,
records your chats as plain Markdown files, drafts replies with an LLM using what it knows about each
contact, and lets you **approve, edit, regenerate or skip** each draft with one tap. A separate KB
agent turns the raw history into contact cards and topic files, so you can also ask questions such as
"what did Anna say about the invoice?".

**Private by design**: everything is stored as human-readable files in a folder you own, and the
recommended setup runs the AI model on your own PC (PolyStrata with Gemma 4), so your conversations
never leave your home.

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
