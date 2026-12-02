# Security policy

## Reporting a vulnerability

Please **do not open a public issue** for security problems. Use GitHub's private reporting instead:
**Security → Report a vulnerability** on <https://github.com/artiomenko/tg-secretary/security>.
You should get a first answer within a week. Please include the version (commit), what you did, what
happened, and whether your bot token, chats or LLM key could be exposed.

Supported version: the latest commit on `main`.

## What to keep in mind when running the bot

- **Secrets** (bot token, LLM API key, owner id) belong only in `config.toml` or environment variables
  (`SECRETARY_BOT_TOKEN`, `SECRETARY_LLM_API_KEY`, `SECRETARY_OWNER_ID`). `config.toml` is in
  `.gitignore`; never commit it and never paste it into issues or logs you share.
- **Your chats are private data.** The data folder (`data/` by default) holds full conversation
  history, contact cards and a SQLite database. It is git-ignored; keep it, and its backups, out of any
  repository or shared folder.
- **The LLM sees your conversations.** Each draft or question sends your persona (`kb/_owner.md`), the
  contact card, related topics and recent messages to the LLM endpoint in `[llm]`. Use a local model
  (LM Studio, Ollama, vLLM, llama.cpp) if that is not acceptable.
- **Update check.** Once a day the bot asks api.github.com for the latest release number, to tell
  you about updates. The request carries no chat data or personal information; set
  `update_check = false` in `[bot]` to turn it off. Updates are only installed when you run the
  installer yourself.
- **Only the owner is answered.** Commands and questions are answered only for `owner_id`; anyone else
  gets no reply. Groups: the bot leaves any group someone other than the owner adds it to.
- **Remote access**: if you run the bot on another PC, use key-only SSH (`PasswordAuthentication no`)
  and preferably a VPN such as Tailscale instead of an open port. The optional LLM router and local
  model servers usually have no authentication: allow their ports only from the bot PC.
- If a token leaks, revoke it at once in @BotFather (`/revoke`) and rotate the LLM API key.
