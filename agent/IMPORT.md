# Importing past chats from a Telegram Desktop export

This guide covers getting your old Telegram conversations into Private AI Telegram Secretary. Two readers:
**you, the owner** (or a local AI agent operating the PC for you), who run the import, and the
**KB agent**, which turns the recent part of it into contact cards and topics. Formats and rules:
[CONTRACT.md §11](CONTRACT.md).

Why it works this way: the Telegram Bot API (and Business mode) only delivers *new* messages, so
the bot cannot download your history itself. Telegram Desktop can export it as HTML, but that
HTML has no user ids, only names as saved in your address book, and the bot keys every contact by
user id. The importer therefore stores every chat, links the ones it can prove, and parks the rest
until the person writes to you again (or you link them by hand).

---

## Part A — running the import (owner / operator)

### 1. Export from Telegram Desktop

Settings → Advanced → **Export Telegram data**:
- tick **Personal chats** (bots, groups and channels are ignored anyway);
- untick photos, videos, voice messages and files (they are not imported; text, captions and
  file names are);
- Format: **HTML** (the default); Path: anywhere, e.g. `Downloads\Telegram Desktop`.

You get a folder like `DataExport_2026-11-05`, containing `lists/chats.html` and
`chats/chat_0001/messages.html`, ….

### 2. Stop the bot and back up

```powershell
.\scripts\status.ps1                      # see whether the scheduled task is running
Stop-ScheduledTask -TaskName SecretaryBot # or close the console where `python -m secretary` runs
.\scripts\backup.ps1
```

The importer refuses to run while the bot holds `state/bot.lock` (exit code 3).

### 3. Dry run, then import

```powershell
python -m secretary.importer "C:\Users\me\Downloads\Telegram Desktop\DataExport_2026-11-05" -c config.toml --dry-run
```

Check the report:
- **Owner name(s)**: your own display name(s) in the export. If wrong, pass
  `--owner-name "Your Name"` (repeatable). Lines from these names become `Me`.
- **Recent window**: the last 30 days before the newest exported message. Only this window
  is summarized into cards and topics; change it with `--recent-days` / `--as-of`.
- **Matched to contacts**: chats proven to belong to a contact the bot already knows, either by
  a shared message id or by a unique exact name.
- **Parked for adoption**: all other chats. They are stored, searchable with `/find`, and linked
  later.
- Lines starting with `!` are ambiguities (e.g. two chats named "Max"). Those chats stay parked.

Then run the same command without `--dry-run`. Running it again later (e.g. on a newer export)
only adds messages that are not there yet. Known chats are recognized by their message ids, not by
folder number (it changes with every export); a chat that mixes ids of several known chats is
skipped and listed with `!`.

### 4. Start the bot and link chats

Start the bot again (`Start-ScheduledTask -TaskName SecretaryBot` or `python -m secretary`). Then:

| What happens | Result |
|---|---|
| A parked chat's person replies to, edits or deletes one of their old messages | linked automatically (exact) |
| A new person writes and their Telegram name equals one parked chat's name | linked automatically |
| Several parked chats fit a new person | the bot DMs you the candidates |
| You know who it is | `/link <key> <contact name>` |
| A wrong link | `/unlink <contact name>` (until the KB agent has processed it) |

`/imports` lists parked chats, ★ first for chats active in the recent window, with their keys.
`/imports anna` filters by name. Business shows a person's *own* profile name, which often
differs from the name you saved them under (the export uses yours), so expect to `/link` a few
important ones by hand. You can only link someone after their first message reaches the bot.

Right after the import, every parked chat active in the last month gets an `import_pending`
event. On its next pass the KB agent builds **topics** from those chats, even before they are
linked. `/topics` and `/topic` show them, along with which imported chats are still unlinked.
Each link later journals one `import` event, and the agent then adds the contact's card and moves
the chat into the topics' `contacts`.

### 5. Topics for a period you choose (optional)

By default only the last month becomes topics. To get topics for any other period, run the
importer with the same export (or a newer one) and the dates, inclusive:

```powershell
python -m secretary.importer "C:\Users\me\Downloads\Telegram Desktop\DataExport_2026-11-05" -c config.toml --topics-from 2025-01-01 --topics-to 2025-03-31 --dry-run
```

The report's last line shows how many chats have messages in that period. Run it again without
`--dry-run` (bot stopped, as for any import). Messages already imported are not written twice;
the run only adds one `import_topics` journal event per chat with messages in the period, linked
or not. On its next pass the KB agent builds or extends topics from those dates only. Cards are
not changed (only their `topics` list). `--topics-to` defaults to today.

Each chat in the period is one summarization by the KB agent, so prefer a month or a quarter
at a time over several years at once. Asking for the same or an overlapping period again is
safe: the agent does not add the same Timeline lines twice.

### Where things are

```
history/<user id>/2025-03.md        imported + live lines, by month (imported ones first)
history/_import/<key>/2025-03.md    parked chats (tg_id: null)
state/import.json                   what was imported, which chat is linked to whom
```

---

## Part B — processing imports (KB agent)

Two journal events come from an import. Both are described in [AGENTS.md](AGENTS.md) §3a/§3b.

**`import_pending`: topics for all active conversations, right away.** The importer writes one
for every parked chat with messages in the last month (47 for a typical export), so the KB has
topics before anyone is linked:

```json
{"seq":14,"event":"import_pending","contact":"","chat":"ivan-dostavka","name":"Иван доставка",
 "aliases":["Ivan Petrov"],"file":"history/_import/ivan-dostavka/2026-11.md","msg":285001,
 "first_msg":283950,"recent_from":"2026-10-06",
 "files":["history/_import/ivan-dostavka/2026-10.md","history/_import/ivan-dostavka/2026-11.md"]}
```

1. Read only those `files`, only lines with `first_msg ≤ id ≤ msg` dated on or after
   `recent_from`. This is the only time the agent reads `history/_import/`.
2. Build **topics only**, no card (the person has no contact id yet). Add the `chat` key to
   the topic's `pending_chats`, write Timeline lines with the event `name`, and make Open items
   cite `<!-- _import/<chat> #m<id> -->`.

**`import`: the card, once the chat is linked to a contact.**

```json
{"seq":60,"event":"import","contact":"7837809527","chat":"nl-phone","file":"history/7837809527/2026-10.md",
 "msg":284090,"first_msg":104439,"messages":100,"recent_from":"2026-10-06","files":["…"]}
```

1. If topics list `chat` in `pending_chats`, move it to the contact id in `contacts`, rewrite
   the `_import/<chat>` comments to the id, and add the topics to the card.
2. Build the card from the same window (lines dated on or after `recent_from`; nothing if it is
   `null`): Key facts, Open items still open, Summary, Recent, tags, aliases.
3. Set `summarized_through = max(summarized_through, msg)`. Older imported history is never
   summarized; it stays available to the owner through search.

Never read `state/import.json`.

**`import_topics`: topics for a period the owner chose** (AGENTS.md §3c). Same shape as above
plus `period_from` / `period_to`; `contact` is the contact id, or `""` for a chat not linked
yet (then `files` are under `history/_import/<chat>/`). Read only lines dated within the period,
build or extend **topics only** (never the card's sections or `summarized_through`), and do
not duplicate Timeline lines or items that are already there.

Cost: one summarization per parked chat active in the last month (for topics), plus one per
linked contact active in the last month (for the card). Chats with no recent messages cost
nothing.

After a pass, run `python scripts/validate_kb.py <data_dir>`.
