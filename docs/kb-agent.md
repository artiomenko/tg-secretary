# Knowledge base agent (Hermes)

The bot records conversations but doesn't summarise them itself. A **separate AI agent** reads new
messages and keeps a knowledge base of plain Markdown files: one **card per contact** (who they are,
key facts, open items) and one **note per topic** (a project, a deal, a trip). The bot uses these as
context for drafts, `/who`, `/topic`, `/find` and your questions.

The bot works without the agent, but then drafts only see your profile and the latest messages. With
it, drafts know the whole story.

## Hermes: the recommended way to work with your data

Once a local model is running (see [Choosing the AI model](local-models.md)), **Hermes Agent** by Nous
Research is the natural companion:

- **It keeps the knowledge base current**, running the secretary's maintenance skill every few
  minutes.
- **You can talk to it about your data.** Ask "what did I promise Anna last month?" or "summarise
  everything open with the Northwind project", or have it tidy a contact card. It reads the same
  Markdown files, privately, on your PC.
- **It has a Windows app**, Hermes Desktop, so no command line is needed for daily use.
- **It uses the same local model** as the bot, e.g. PolyStrata at `http://127.0.0.1:8080/v1`. Nothing
  extra to install, and nothing leaves the PC.

Links:

- Hermes Desktop (Windows app): <https://hermes-agent.nousresearch.com/desktop>
- Documentation: <https://hermes-agent.nousresearch.com/docs/>
- Source code: <https://github.com/NousResearch/hermes-agent> (MIT license)

The Windows app is newer than Hermes' command-line version; check its docs for the current status.

> **Configure Hermes with your local model only.** Don't sign it in to a cloud model provider:
> it reads all your chats, so a cloud model would receive them. Hermes needs a model context of at
> least **64K tokens**.

### Setting it up

- **Quick path (Hermes Desktop):** step 9 of the [Windows install guide](install-windows.md#step-9-recommended-hermes-your-knowledge-base-and-ai-assistant).
- **Scheduled maintenance passes** (every 10 minutes, plus a weekly compaction):
  [agent/HERMES_SETUP.md](../agent/HERMES_SETUP.md).

## How it works

1. The bot appends every change to `journal.jsonl` (numbered 1, 2, 3, ...) and writes raw chats to
   `history/<id>/<YYYY-MM>.md`.
2. The agent reads journal entries after its *cursor* in `state/agent.json`, updates
   `kb/contacts/<id>.md`, `kb/topics/<slug>.md` and `kb/TOPICS.md`, and moves the cursor on.
3. `/status` and `scripts/status.ps1` show how far the agent lags behind. `/sync <name>` asks it to
   refresh a contact sooner.

The bot and the agent share **only files**; each file has a single writer. Why it is split this way:
[How it works and why](architecture.md#why-two-programs-the-bot-and-the-kb-agent).

## Reference documents

- [agent/CONTRACT.md](../agent/CONTRACT.md): the data contract between bot and agent (file formats,
  who writes what).
- [agent/AGENTS.md](../agent/AGENTS.md): instructions for the agent.
- [agent/skill/SKILL.md](../agent/skill/SKILL.md): the maintenance skill the agent runs.
- [agent/HERMES_SETUP.md](../agent/HERMES_SETUP.md): scheduling Hermes on Windows.
- [agent/examples/](../agent/examples/README.md): a fictional data folder before and after an agent
  pass.
- [agent/templates/](../agent/templates/): templates for the owner profile, contact cards and topics.

## Other agents

Any capable agent that can read and write files and call an LLM can do the job by following
`agent/AGENTS.md`. Check its output with:

```powershell
python scripts/validate_kb.py <data_dir>
```

`scripts/kb_pass.py` wraps a pass for the agent: `begin` takes a lock and prints a work list (at
most 60 events per pass) with the cursor, `messages` gives the agent only the messages it needs, a
page at a time, and `finish` regenerates `TOPICS.md`, validates and writes the cursor. `pending`
(and the stdlib-only `scripts/kb_gate.py` for Hermes) tells a scheduler whether a pass has work, so
idle passes never start the model.
