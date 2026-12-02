# How it works and why it is built this way

This page explains the main design choices in plain words first, then in a little more detail. You
don't need it to use the secretary, but it helps you trust it, and helps if you want to change it.

## The big picture

```
 Telegram (your Premium account)                 groups you add the bot to
            |  new / edited / deleted messages          |
            v                                           v
 +--------------------- 1. the secretary bot (always running) ---------------------+
 |  records every message ........ history/<contact>/<month>.md                  |
 |  notes what changed ........... journal.jsonl                                 |
 |  writes drafts and answers ...  your bot chat: [Send|Edit|Regen|Skip]         |
 +-------------------------------------------------------------------------------+
            |  "what's new since last time?"
            v
 +------------- 2. the KB agent (Hermes; runs every few minutes) ----------------+
 |  reads new messages, summarises them with the local model                     |
 |  writes ....................... kb/contacts/<id>.md, kb/topics/<name>.md       |
 +-------------------------------------------------------------------------------+
            |
            v
 draft = your profile (kb/_owner.md) + contact card + topics + recent messages  -->  local LLM
```

Everything sits in one **data folder** of ordinary text files, and both programs talk to one
**local model** on the same PC.

## Why plain Markdown files instead of a database

**In short:** your secretary's memory is a folder of text files that you can open, read, fix and back
up yourself, with no special software.

- **You stay in control.** Open any contact card in Notepad and see exactly what the secretary
  "knows". Wrong fact? Edit the file. Want to forget something? Delete the line.
- **Nothing is locked in.** If you stop using the secretary, your history and notes are still
  readable files, not rows in a proprietary database.
- **Backups are easy.** Copy the folder, or zip it (`scripts/backup.ps1` does this nightly).
- **AI reads Markdown natively.** Language models and agents such as Hermes work with Markdown
  directly, with no conversion layer. The same files serve you, the bot and the agent.
- **Changes are visible.** Text files can be compared (diffed) and versioned if you want.

The bot also keeps a small **SQLite** file (`state/bot.db`) for things that must be fast: reply
modes, open drafts and the search index. It is a helper, not the memory: the search index can be
rebuilt from the files at any time with `/reindex`.

Details: [Data and privacy](data-and-privacy.md#data-layout) and the formal file contract in
[agent/CONTRACT.md](../agent/CONTRACT.md).

## Why two programs: the bot and the KB agent

**In short:** answering quickly and thinking deeply are different jobs, so two programs do them.

| | Secretary bot | KB agent (Hermes) |
|---|---|---|
| Job | record messages, draft replies, answer you | read the history, update contact cards and topic notes |
| Speed | must react in seconds | slow, thorough; runs every few minutes |
| When it fails | you notice at once | drafts still work; it catches up later |

- **Drafts never wait for summarising.** Summarising a long conversation can take minutes on a local
  model. If the bot did it, your drafts would queue behind it.
- **Failures stay contained.** If the agent crashes or the PC was off, the bot keeps recording. The
  agent remembers where it stopped (a *cursor* in `state/agent.json`) and catches up from
  `journal.jsonl`, an append-only list of everything that changed.
- **You can choose the agent.** Hermes is the documented choice, and the natural one once a local
  model is running: it has a Windows app, and you can chat with it about your contacts and history.
  But any capable agent that follows [agent/AGENTS.md](../agent/AGENTS.md) can do the job.
- **No conflicts.** Each file has exactly **one writer**: the bot writes history, the journal and
  `INDEX.md`; the agent writes cards and topics; you write your profile. The two programs never
  talk directly; they only share files under the rules in
  [agent/CONTRACT.md](../agent/CONTRACT.md).

More: [Knowledge base agent](kb-agent.md).

## Why Telegram Business, not logging in as you

Some Telegram tools log in **as your account** (a "userbot") with your phone number and a session
file. This project deliberately doesn't.

- **Official and safe.** Telegram Business is Telegram's official way to let a bot help with your
  chats. No risk of your account being flagged, no session file that equals full access to your
  account.
- **You stay in charge.** In *Settings → Telegram Business → Chatbots* you choose which chats the bot
  sees, and you can remove it any time.

The trade-offs, set by Telegram:

- it needs **Telegram Premium**,
- a bot may reply only **within 24 hours** of the contact's last message (older drafts expire), and
- the bot can't read your **old history**; that is why there is an [importer](importing.md) for
  Telegram Desktop exports.

Groups don't go through Business: there the bot is an ordinary member and **never writes**; it only
suggests replies that you send yourself.

## Why drafts first (human in the loop)

An AI that answers your friends and clients on its own can embarrass you. So by default **nothing is
sent without your tap**. You can switch individual contacts to `auto` when you trust it, or to
`ignore`. Your corrections are remembered and teach the drafts your style.

## Why local models first, and any OpenAI-compatible endpoint

Your conversations are some of your most private data. A local model (see
[Choosing the AI model](local-models.md)) keeps them on your PC. The bot speaks the common
"OpenAI-compatible" protocol, so it works with PolyStrata, Strata, RustingStrata, Ollama, LM Studio
or, if you accept the privacy trade-off, a cloud service. The optional
[LLM router](deployment.md#llm-router) can prefer a faster model on another home PC and fall back to
the local one.

The privacy promise only holds if nothing else on the PC reads the data folder: hence the advice to
[use a dedicated computer](local-models.md#use-a-separate-dedicated-computer).

## Reliability details

- **Append-only history and journal.** New lines are only ever added; edits and deletions are
  recorded as new lines (`(edited)`, `(deleted)`), so nothing is silently lost.
- **Atomic writes.** Files that are rewritten are written to a temporary file and then swapped in, so
  a power cut never leaves a half-written card.
- **Ids as file names.** Contacts are stored under their Telegram user id (`kb/contacts/482910377.md`)
  because names change and repeat; the readable name is inside the file and in `INDEX.md`.
- **Single instance.** A lock file stops two copies of the bot from running against the same data.
- **Windows scheduled task, not a service.** It needs no administrator rights in the default mode,
  restarts the bot if it exits (a watchdog every 5 minutes) and is easy to inspect in Task Scheduler.
  See [Scheduled task modes](deployment.md#scheduled-task-modes).
