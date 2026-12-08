# Troubleshooting and FAQ

Start with `/status` in the bot chat and the log (`<data_dir>/logs/secretary.log`, or
`.\scripts\logs.ps1 -RemoteHost secretary-pc` for a remote PC).

## Common problems

| Problem | Things to check |
|---|---|
| Bot receives no business messages | Business Mode is on in @BotFather; the bot is added under Settings → Telegram Business → Chatbots; the chat is among the selected chats; the account still has Premium; only one process polls this token. `/status` shows the connection. |
| Drafts can't be sent ("not allowed" / "expired") | "Reply to messages" permission in the Chatbots settings; the contact's last message is older than 24 h (Telegram limit); the bot was re-added and the connection changed: check `/status`. |
| You get no DMs from the bot | Send `/start` to the bot from the owner account; `owner_id` must be your numeric id. |
| No drafts from a group | Privacy mode must be disabled in @BotFather (then re-add the bot to the group), or make the bot an admin; `/groups` shows the group's mode; with `group_classify = false` only @mentions and replies trigger drafts. |
| Startup error "Unknown config keys" | A typo, or a setting this version no longer uses; compare with `config.example.toml` and the release notes. Check any time with `.venv\Scripts\python.exe -m secretary -c config.toml --check` (in `C:\secretary\app`). |
| Update says "Update NOT applied" | The new version needs a change in `config.toml` (listed in the window and in the release notes under "Action needed"). Your bot keeps running the previous version. Make the change, then run the update command again. |
| "Files of the app … were changed by hand" during an update | Someone edited files in `C:\secretary\app`. Undo with `git -C C:\secretary\app checkout -- .` (your `config.toml` is not affected) and update again. |
| `no such module: fts5` / search empty | The Python build lacks SQLite FTS5. Use the python.org Python 3.12 (`winget install Python.Python.3.12`), recreate `.venv`, then `/reindex`. |
| Drafts are slow | Local reasoning models: set `extra_body = { chat_template_kwargs = { enable_thinking = false } }` in `[llm]`; or use a smaller / faster model. |
| LLM errors about JSON or tools | Set `json_mode = false` and/or `tools = false` in `[llm]` if your endpoint doesn't support them. |
| Task "Ready" but bot not running / LastResult 0x2 | 0x2 = config invalid (see the log); 0x3 = another instance holds the lock; the default task mode needs a logged-on user (use `-S4U`). |
| Files disappear / python blocked | Antivirus (Defender) quarantined `pythonw.exe` or a venv file: check Protection history, add an exclusion for `C:\secretary\app\.venv` and `C:\secretary\data`, re-run `remote-bootstrap.ps1`. |
| `deploy.ps1`: "files … were changed on the remote" | Someone edited files in the remote checkout. On the remote run `git -C C:\secretary\app status`, and `git -C C:\secretary\app checkout -- .` if the changes are not needed. |
| Drafts never arrive / "connection refused" in the log | The local model server is not running: start PolyStrata (`START-HERE.bat`) and open <http://127.0.0.1:8080> to check. After a PC restart it has to be started again (or put it in the Startup folder). |
| "model not found" in the log | `model` in `config.toml` must match the `id` shown at <http://127.0.0.1:8080/v1/models> exactly. |
| PolyStrata: port 8080 is busy | PolyStrata is probably already running in another window. Otherwise start it on another port (`START-HERE.bat --port 8081`) and change `base_url` to match. |
| PC freezes for a few minutes when PolyStrata starts | Normal while the model loads (1–3 minutes). Don't close the window. |
| First draft after a pause is slow | The model "warms up" (30–60 s). Keep `timeout = 180`; later drafts are faster. Keep `enable_thinking = false`. |
| Agent lag keeps growing | hermes-agent is not running or failing: see [agent/HERMES_SETUP.md](../agent/HERMES_SETUP.md). |
| A KB pass never finishes; the model server repeats the same requests for hours | An old skill that makes the agent read the whole journal, so the context overflows and Hermes keeps dropping what it read. Cancel the run in Hermes, then copy the current skill and `kb_pass.py` again and set up the gate: [agent/HERMES_SETUP.md](../agent/HERMES_SETUP.md), "Save GPU time and tokens". |

## FAQ

**Do I need Telegram Premium?**
Yes, for private chats: Telegram Business, which lets a bot see and answer your chats, is a Premium
feature. Groups work without Business, because the bot joins them as a member.

**Can the bot send messages without my approval?**
Only for contacts you set to `auto` mode. The default is `draft`, and the bot never writes in groups.

**Which LLMs work?**
Any OpenAI-compatible endpoint. Recommended is a local model: PolyStrata with Gemma 4 (the author's
setup), Strata or RustingStrata; Ollama and LM Studio work too. Cloud services (OpenAI, OpenRouter)
also work, but then your chats leave your PC. The KB agent needs at least 64K context. See
[Choosing the AI model](local-models.md).

**Does it run on Linux or macOS?**
The bot itself is plain Python and runs anywhere with Python 3.11+. Only the deployment scripts in
`scripts/` are Windows-specific.

**Can I run two copies, e.g. for testing?**
Not with the same token: only one process may poll a bot token. Create a second test bot in
@BotFather.

**Who can see my chats?**
You, the LLM endpoint(s) you configure, and anyone with access to the data folder or its backups. See
[data-and-privacy.md](data-and-privacy.md).

**Where do I report a bug?**
[GitHub issues](https://github.com/artiomenko/tg-secretary/issues). Redact tokens, keys and chat text
first. Security problems go through [SECURITY.md](../SECURITY.md).
