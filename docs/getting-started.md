# Getting started

**Not a developer?** Skip this page and follow **[Install on Windows, step by step](install-windows.md)**.
It covers everything from zero, with a check after each step.

This page is the short version: the overall steps, and the setup for developers.

## The steps at a glance

1. **A dedicated Windows PC** that can stay on, ideally without cloud AI apps
   ([why](local-models.md#use-a-separate-dedicated-computer)).
2. **A local AI model** on it: PolyStrata with Gemma 4 is recommended
   ([Choosing the AI model](local-models.md)).
3. **A Telegram bot** from @BotFather with Business Mode, connected to your Premium account under
   *Settings → Telegram Business → Chatbots*.
4. **The secretary**, installed with one PowerShell command, plus a short `config.toml` with your bot
   token, your user id and the model address.
5. **Start it**, send `/start` to your bot, and write your profile in `kb/_owner.md`.
6. Recommended: **Hermes** to build the knowledge base ([kb-agent.md](kb-agent.md)), and
   [import your past chats](importing.md).

## Telegram setup (reference)

1. **Create the bot**: [@BotFather](https://t.me/BotFather) → `/newbot`, copy the token.
2. **Enable Business Mode**: @BotFather → `/mybots` → your bot → **Bot Settings** →
   **Business Mode** → Turn on.
3. **Connect it**: Telegram **Settings → Telegram Business → Chatbots** → your bot; allow **reply to
   messages**; choose which chats it may access.
4. **Your user id**: e.g. from [@userinfobot](https://t.me/userinfobot); goes into `owner_id`.
5. **Open the bot chat**: send `/start` to your bot from the same account.
6. **Topics (recommended)**: @BotFather → **Bot Settings** → turn on topics, for the 📥 Inbox and
   🗂 History sections ([user guide](user-guide.md#inbox-and-history-topics)).
7. **Groups (optional)**: @BotFather → `/setprivacy` → **Disable**
   ([group chats](user-guide.md#group-chats)).

## For developers

Requirements: Python 3.11+ (3.12 recommended; the python.org build includes SQLite FTS5) and Git.

```powershell
git clone https://github.com/artiomenko/tg-secretary.git
cd tg-secretary
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt -r requirements-dev.txt
Copy-Item config.example.toml config.toml
notepad config.toml        # token, owner_id, [llm], [paths] data_dir
python -m secretary -c config.toml
python -m pytest
```

On macOS/Linux use `python3 -m venv .venv && source .venv/bin/activate`. Secrets can also come from
environment variables (`SECRETARY_BOT_TOKEN`, `SECRETARY_OWNER_ID`, `SECRETARY_LLM_API_KEY`); see
[configuration.md](configuration.md).

Only one process may poll a bot token at a time: use a separate test bot for development, or stop
the bot on your always-on PC. Contribution guidelines: [CONTRIBUTING.md](../CONTRIBUTING.md).
