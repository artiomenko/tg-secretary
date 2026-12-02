# Secretary data contract (v2)

This file is the single source of truth for the data folder shared by the **bot**
(`python -m secretary`) and the **KB agent** (hermes-agent or any other agent).
Both sides MUST follow it. All files are UTF-8, LF line endings.

## 1. Folder layout and ownership

```
<data_dir>/
  history/<id>/<YYYY-MM>.md     BOT    append-only raw conversation, one file per contact per month
  history/_import/<key>/<YYYY-MM>.md BOT imported chats not yet matched to a contact (§11; the agent reads
                                     only the windows named by `import_pending`/`import_topics` events)
  journal.jsonl                 BOT    append-only change log
  INDEX.md                      BOT    regenerated overview of all contacts
  kb/_owner.md                  OWNER  persona, style and rules for replies (agent reads only)
  kb/contacts/<id>.md           AGENT  contact card (owner may hand-edit `## Profile` only)
  kb/topics/<slug>.md           AGENT  topic file
  kb/TOPICS.md                  AGENT  regenerated topic index
  state/agent.json              AGENT  agent cursor
  state/agent.lock              AGENT  present while a pass runs (prevents concurrent passes)
  state/bot.db                  BOT    sqlite: connections, contacts, modes, drafts, search cache
  state/import.json             BOT    Telegram export import state (§11)
  state/feedback.jsonl          BOT    append-only style corrections: reply draft vs. what the owner sent
                                       (the agent neither reads nor writes it)
  state/bot.lock                BOT    single-instance lock
  logs/                         BOT    log files
```

**Single-writer rule:** a file is written only by its owner. The agent never writes
`history/`, `journal.jsonl`, `INDEX.md`, `state/bot.db`. The bot never writes `kb/`
(except creating `kb/_owner.md` from `agent/templates/owner.md` if missing) or `state/agent.json`.

**Atomic writes:** every non-append write is done as "write `<file>.tmp` then rename over
the target" so readers never see half-written files.

## 2. Contact ids and topic slugs

**Contact id** = the contact's Telegram user id written in decimal, e.g. `482910377`. It is
the only key for a contact: folder `history/<id>/`, card `kb/contacts/<id>.md`, journal
`contact`, `state/agent.json` `contacts.<id>`, topic `contacts` lists. It never changes and is
unique, so renames only change the display name (`name` in frontmatter / INDEX.md). In JSON
the id is a **string** (`"contact":"482910377"`, also as an object key); in YAML lists it may
be written as a plain number (`contacts: [482910377]`) — compare ids as strings.
Use the contact's display name (from the card `name`, or INDEX.md) wherever text is meant for
people: topic Timeline lines, `kb/TOPICS.md`, summaries.
A **group chat** is a contact too: its id is the group's negative chat id, e.g. `-1001234567890`
(see §12). Treat a leading `-` as part of the id everywhere.

**Topic slug** = lowercase ASCII, `[a-z0-9-]`, Cyrillic transliterated, words joined by `-`,
e.g. `Редизайн сайта` → `redizayn-sayta`, chosen by the agent, never renamed. Windows reserved
device names (`con`, `prn`, `aux`, `nul`, `com1`–`com9`, `lpt1`–`lpt9`) get `-1` appended
(`con` → `con-1`).

## 3. History files (`history/<id>/<YYYY-MM>.md`)

```markdown
---
tg_id: 123456789
name: Anna Petrova
username: anna_p
month: 2026-11
---
- 2026-11-05 14:02 #m1834 **Anna Petrova:** Hi! Can we move the call to Friday?
- 2026-11-05 14:03 #m1835 **Me:** Sure, what time works?
- 2026-11-05 14:05 #m1836 **Anna Petrova:** 11:00. Also, the invoice:
  could you resend it? The old link expired.
- 2026-11-05 14:06 #m1836 (edited) **Anna Petrova:** 11:30. Also, the invoice:
  could you resend it?
- 2026-11-05 14:07 #m1835 (deleted)
```

- One message per bullet: `- <YYYY-MM-DD HH:MM> #m<message_id> [(edited)|(deleted)] **<author>:** <text>`
  (deleted lines have no author/text).
- Author is exactly `Me` only for the owner. Otherwise it is the contact's display name at
  that time, sanitized: whitespace collapsed, `*` removed, `:` replaced by `꞉` (U+A789); a
  sanitized name equal to `Me` (any case) is written `Me (contact)`, an empty one `Contact`.
  Only the exact author `Me` denotes the owner.
- Multi-line text: continuation lines are indented by exactly two spaces.
- Non-text messages: text is the caption prefixed by a tag, e.g. `[photo] caption`,
  `[voice 0:12]`, `[sticker 😀]`, `[document report.pdf]`, `[location]`. Lines imported from a
  Telegram export (§11) may also use `[call <status>]` (e.g. `[call Missed]`) and a
  `[forwarded from <name>]` prefix; their stickers have no emoji (`[sticker]`).
- `message_id` values are Telegram ids for that chat and increase over time, so
  "messages after N" = lines with id > N. Edits and deletes refer to an existing id;
  the **latest** line for an id wins, `(deleted)` removes it.
- Times are the bot machine's local time.
- Every line, including `(edited)`/`(deleted)` lines, is appended to the month file of the
  **time of the event** (an edit made in November of an October message goes into the
  November file). The journal event's `file` field always names the file the line was
  written to.

## 4. Journal (`journal.jsonl`)

One JSON object per line, `seq` strictly increasing by 1 starting at 1:

```json
{"seq":412,"ts":"2026-11-05T14:02:11+02:00","event":"new","contact":"123456789","file":"history/123456789/2026-11.md","msg":1834}
```

| event          | meaning                                          | extra fields          |
|----------------|--------------------------------------------------|-----------------------|
| `contact_new`  | first message from/to a new contact              | `name`, `tg_id`       |
| `new`          | message appended (from contact or owner)         | `from_owner` (bool)   |
| `edit`         | message edited                                   |                       |
| `delete`       | message deleted                                  |                       |
| `rename`       | contact display name changed                     | `name`                |
| `mode_change`  | owner changed reply mode                         | `mode`                |
| `sync_request` | owner asked to refresh this contact now (`/sync`) |                      |
| `import`       | exported history merged into this contact (§11)  | `chat`, `first_msg`, `messages`, `recent_from`, `files`, `pending_seq`, `source` |
| `import_pending` | a recent imported chat not yet linked to a contact (§11); `contact` is `""` | `chat`, `name`, `aliases`, `first_msg`, `recent_from`, `files`, `source` |
| `import_topics` | the owner asked for topics from a period of an imported chat (§11); `contact` is the id, or `""` if not linked | `chat`, `name`, `aliases`, `first_msg`, `messages`, `period_from`, `period_to`, `files`, `source` |

The first message of a new contact produces `contact_new` followed by `new` (also when
that first update is an edit). An edit of a message id the bot never recorded is written
as a plain line (no `(edited)`) at the edit time and journaled as `new`; only edits of
recorded messages produce `(edited)` lines and `edit` events.
`file` and `msg` are present for `new`/`edit`/`delete`/`import`/`import_pending`/`import_topics`;
`msg` is an integer (for the import events: the highest message id of the window; `file`: the newest
month file it covers). `file` is
relative to `<data_dir>` with forward slashes.

## 5. INDEX.md (bot, regenerated)

```markdown
# Contacts index
_Updated 2026-11-05 14:07 · journal seq 412 · agent seq 398_

| Contact | ID | Mode | Last message | Unsummarized | History | Card |
|---|---|---|---|---|---|---|
| Anna Petrova (@anna_p) | 123456789 | draft | 2026-11-05 14:06 | 3 | [2026-11](history/123456789/2026-11.md) | [card](kb/contacts/123456789.md) |
```
Sorted by last message, newest first. "Unsummarized" = messages with id >
`summarized_through` for that contact (from `state/agent.json`). `Card` is `—` if the
card does not exist yet.

## 6. Contact card (`kb/contacts/<id>.md`, agent)

```markdown
---
tg_id: 123456789
name: Anna Petrova
aliases: [Anya, Анна]
tags: [client, design]
topics: [website-redesign]
summarized_through: 1836
updated: 2026-11-05
---
## Profile
(owner-written notes; the agent must preserve this section byte-for-byte)

## Key facts
- Prefers calls after 11:00 <!-- 2026-11-05 -->

## Open items
- [ ] Resend the invoice to Anna <!-- 2026-11-05 #m1836 -->
- [x] Agree on call time <!-- 2026-11-05 -->

## Summary
Designer working with us on the website redesign. ...

## Recent
- 2026-11-05: moved call to Fri 11:30; asked to resend invoice.
```

Rules:
- Required frontmatter: `tg_id` (int, equal to the file name), `name` (str), `summarized_through` (int, 0 if none),
  `updated` (YYYY-MM-DD). Optional: `aliases`, `tags`, `topics` (list of topic slugs).
- `name` is the display name of the contact's latest `contact_new` / `rename` journal event,
  exactly as written (never translated or transliterated); other spellings and nicknames go
  into `aliases`.
- Required sections in this order: `Profile`, `Key facts`, `Open items`, `Summary`, `Recent`.
- `Key facts` ≤ 30 bullets, deduplicated; trailing `<!-- date -->` comment is the source date.
- `Open items`: `- [ ]` open, `- [x]` done. Items done for > 30 days may be removed.
- `Summary` ≤ 150 words, rewritten (not appended) each pass.
- `Recent` = last ≤ 5 one-line dated entries, newest last.
- The reply mode is **not** stored in the card (it lives in `state/bot.db`, shown in INDEX.md).

## 7. Topic file (`kb/topics/<slug>.md`, agent)

```markdown
---
title: Website redesign
status: active          # active | waiting | done
contacts: [123456789]
pending_chats: [ivan-dostavka]   # optional: imported chats not yet linked to a contact (§11)
updated: 2026-11-05
---
## Summary
## Decisions
## Open items
## Timeline
- 2026-11-05 Anna Petrova: call moved to Fri 11:30
```
Required sections in this order: `Summary` (≤ 150 words), `Decisions`, `Open items`, `Timeline`.
`pending_chats` lists keys of imported chats (§11) that took part but have no contact id yet;
their Timeline lines use the chat's `name`, their Open items cite `<!-- _import/<key> #m<id> -->`.
A topic may have `contacts: []` while it has pending chats.

`kb/TOPICS.md`: table `| Topic | Slug | Status | Contacts | Updated |`, sorted by `updated` desc;
the Contacts column lists display names (comma-separated).

## 8. Agent state (`state/agent.json`)

```json
{"version": 2, "journal_seq": 398, "contacts": {"123456789": {"summarized_through": 1836}}, "updated": "2026-11-05T14:10:00+02:00"}
```
- `journal_seq`: last journal seq fully processed.
- `contacts.<id>.summarized_through` must equal the card's frontmatter value.
- The agent advances `journal_seq` **only after** all card/topic writes for that batch
  succeeded, so a crashed run is safely repeated.

## 9. Agent processing algorithm (reference)

### 9.1 Automatic topic identification (by number of related messages)

Topics are identified automatically by the agent on every pass; the owner does not name them.
A **topic** is a subject (project, deal, contract, document, trip, event, purchase, problem)
that people keep writing about. Whether something becomes a topic is decided by **how many
related messages** it has, not by whether a single message sounds important.

- **Related message**: a message, from either side and from any chat, that is about the
  subject: it names it, asks or answers about it, sends a file/photo/voice for it, or continues
  that exchange (a reply to a message about it, or the next messages of the same exchange).
  Pure greetings, thanks, "ok", emoji and stickers do not count. A message can relate to more
  than one subject. Deleted messages do not count.
- **Counting window**: the messages processed in this pass (new live messages, or the window of
  an `import`/`import_pending`/`import_topics` event), plus, for a contact in a live pass, that contact's own
  messages of the last 30 days. The agent may read already-summarized lines of that contact for
  counting, but must not summarize them again. Counts from several chats add up.
- **Threshold `T`**: create a topic when a subject has **at least `T` related messages** in
  the counting window. The default is `T = 5`; the owner may set it in `kb/_owner.md` under
  "Notes for the knowledge base" as `Topic threshold: <N> messages`.
- **Below the threshold**: no topic, even if the subject carries a commitment, an amount or a
  date. Those still go into the card's Key facts and Open items. The subject may become a topic
  on a later pass once it reaches `T`.
- **Existing topics** are updated by every new related message, whatever the count.
- **Never** create a topic for anything the owner actually lists under `_owner.md` "Things NOT
  to record", whatever the count. Nothing is excluded by default: family, friends, health,
  household and other private subjects become topics like any other when they reach `T`. Themes listed under "Things
  worth tracking as topics" use `T = 2`.

Procedure, after computing facts, open items and summary for a contact (§9 step 4), or for the
window of an `import_pending`/`import_topics` event (steps 4c, 4d):
1. List candidate subjects in the processed messages, and reuse existing topics first (same
   project, counterpart or goal as an existing topic's title/Summary → that topic).
2. For each new candidate, count its related messages in the counting window. Keep the
   candidates with count ≥ `T`; drop the rest.
3. Create a topic for each kept candidate. Link every contact (`contacts`) and pending chat
   (`pending_chats`) that wrote a related message, and add the topic to those contacts' cards.
   Timeline: one line per date per contact for the related messages; Decisions and Open items
   from them.
4. Slug per §2; never rename or duplicate an existing slug. Append to the topic Timeline, then
   refresh Summary/Decisions/Open items from the current file + the new notes only.
5. A topic with no related message for > 60 days and no open items is set to `status: done`.

0. Create `state/agent.lock` exclusively (O_EXCL) containing the current ISO time. If it
   exists: age = its timestamp content (fallback: mtime); younger than 30 minutes → exit
   (another pass is running); older → stale: delete and retry the exclusive create once.
   Delete it at the end, also on error.
1. Load `state/agent.json` (missing → seq 0, empty contacts).
2. Read `journal.jsonl` lines with `seq > journal_seq`; group by `contact`. `import_pending`
   events (`contact` = `""`) form their own group per `chat` and are never skipped (step 4c);
   `import_topics` events are handled by step 4d, are never skipped and do not make a contact
   active.
3. Skip a contact whose newest `new` event is younger than 10 minutes (conversation
   still active) unless there is a `sync_request` for it. Process every other contact
   with new events (also events after a skipped one). The new cursor is
   `min(seq of skipped contacts' events) - 1` if any contact was skipped, else the largest
   seq read — so it never jumps over unprocessed events; re-reading already processed
   events next time is harmless because of `summarized_through`.
4. For each contact: read its card (create from `agent/templates/contact.md` if missing)
   and only the history lines with id > `summarized_through` (open the month files named
   in the journal events). An `import` event is handled by step 4b instead of this rule. Update Key facts, Open items, Summary, Recent, and topics
   (automatic identification per 9.1).
   `edit`/`delete` events whose `msg` ≤ `summarized_through` refer to already-summarized
   messages: read that line from the event's `file` and correct facts/items that depended
   on it (or ignore if irrelevant). `summarized_through` never decreases.
4b. `import` event (§11) for the contact, with fields `first_msg`, `msg`, `recent_from`,
   `files`: read only the files in `files`, and only lines with `first_msg ≤ id ≤ msg` whose
   date is ≥ `recent_from` (no lines at all if `recent_from` is null). Use them as input for
   Key facts, Open items, Summary, Recent and topics (topics only from this window, per 9.1).
   Older imported messages are never summarized. Then
   `summarized_through = max(summarized_through, msg)`. If the card already had
   `summarized_through > msg` (live messages were summarized first), add the window as
   background only: no duplicate facts, and only open items not resolved by later messages.
   If none of the lines `first_msg..msg` are in the files (the owner undid the link with
   `/unlink`), ignore the event and do not change `summarized_through`.
4c. `import_pending` event (§11) for imported chat `<key>` with `name`, `aliases`, `first_msg`,
   `msg`, `recent_from`, `files`: this is the **only** case in which the agent reads
   `history/_import/`, and only the listed `files`, only lines with `first_msg ≤ id ≤ msg` dated
   ≥ `recent_from`. There is no card (no contact id yet): use the window **only for topics**
   (9.1): create/update topics, add `<key>` to their `pending_chats`, write Timeline lines with
   the chat `name`, Open items with `<!-- _import/<key> #m<id> -->`. Author `Me` is the owner;
   any other author is the chat's person. Nothing else is written for the chat.
   Later the `import` event of that contact carries `chat: <key>`; then (step 4b) create the
   card from the same window, and in every topic whose `pending_chats` contains `<key>` replace
   it by the contact id in `contacts`, rewrite `_import/<key>` comments to the contact id, add
   the topic to the card's `topics`, and add Timeline/Decisions only for what is not there yet.
4d. `import_topics` event (§11) with `chat`, `name`, `first_msg`, `msg`, `period_from`,
   `period_to`, `files`: read only the listed `files`, only lines with `first_msg ≤ id ≤ msg`
   dated `period_from`..`period_to`, and use them **only for topics** (9.1). With a contact id:
   add it to `contacts`, cite `<!-- <id> #m<id> -->`, and change nothing in the card except its
   `topics` list. With `contact` = `""`: as step 4c (`pending_chats`, `_import/<key>`). No
   duplicate Timeline lines or items when periods overlap or an event is processed again.
5. For each topic identified automatically (9.1): create/update `kb/topics/<slug>.md`
   (append Timeline, refresh Summary/Decisions/Open items from the current file + new notes
   only).
6. Regenerate `kb/TOPICS.md`; write cards/topics atomically; then write `state/agent.json`.
7. Weekly: compact cards/topics that exceed the size limits.

## 10. Versioning

Breaking changes bump the version in this file's title and in `state/agent.json`.
v2 (2026-11): contacts are keyed by Telegram user id instead of a name slug.
v2 + §11 (2026-11, additive): `import` and `import_pending` journal events, `history/_import/`,
`state/import.json`, topic `pending_chats`. `import_topics` events (step 4d, 2026-12, additive).
v2 + §12 (2026-12, additive): group chats as contacts with negative ids, several authors per history
file, `chat_type` in `contact_new`. An agent that only accepts positive ids must skip group ids
(never fail the pass on them) until it implements §12.
An agent that does not implement steps 4b/4c must stop
and report an unknown event instead of summarizing the full imported history.

## 11. Import from a Telegram Desktop export

The owner may import past chats from a Telegram Desktop **HTML** export (Settings → Advanced →
Export Telegram data) with `python -m secretary.importer <export> -c config.toml`
(guide: `agent/IMPORT.md`). The HTML has no Telegram user ids, so imported chats must be matched
to contacts.

- **Bot-side only.** The importer runs while the bot is stopped and holds `state/bot.lock`.
  Import and adoption are the only cases where a history month file is rewritten instead of
  appended: imported lines are inserted in message-id order, an id already in the file is never
  written twice, and an existing frontmatter is kept. Imported ids are always smaller than live ids
  (they share the account's private-chat message-id counter), so imported lines go before live ones.
- **Matching** (strongest first): (1) **message id**: a chat whose message id was already
  recorded live for a contact, or (in the running bot) a live update that carries an imported
  id (a reply to it, an edit or delete of it); (2) **name**: the chat name or a non-owner author
  name equals, after normalization and transliteration, the name/@username/card alias of exactly
  one contact, and no other chat claims that contact; generic names (`Deleted Account`) never
  match; (3) **manual**: owner command `/link <key> <contact>`. Folders are always keyed by user
  id; nothing is renamed after the fact.
- **Matched chats** are merged into `history/<id>/`, indexed in `state/bot.db`, and journaled as
  one `import` event per contact (§4). **Unmatched chats** are parked in
  `history/_import/<key>/` (same line format, frontmatter `tg_id: null`). `<key>` = the chat name
  slugified per §2 (`-2`, `-3` on collisions); it identifies the chat only until adoption.
  A later export finds its known chats by stored message ids (or, for newer messages only, by a
  unique name), never by folder number: Telegram numbers the folders anew in every export.
  Adoption moves the files into `history/<id>/` and journals `import`. `/unlink <contact>` moves
  them back, but only while `state/agent.json` `journal_seq` is still below that event's seq.
- `state/import.json` (BOT):
  ```json
  {"version": 1, "source": "...", "as_of": "2026-11-05", "recent_days": 30, "owner_names": ["..."],
   "imported_at": "...", "updated": "...",
   "chats": {"anna-petrova": {"folder": "chat_0042", "name": "Anna Petrova", "aliases": ["Anya P"],
     "first_msg": 104439, "last_msg": 284090, "first_ts": 1735136505.0, "last_ts": 1762300000.0,
     "messages": 106, "recent": true, "adopted_by": "123456789" | null, "adopted_at": "..." | null,
     "match": "id" | "name" | "manual" | null, "seq": 13 | null,
     "pending_seq": 7 | null, "pending_msg": 284090 | null}}}
  ```
  `recent_from` = `as_of − recent_days`. A chat is `recent` when its last message is on or after
  that date. The `import` event carries `recent_from` only for recent chats, so the KB agent builds
  cards and topics from the last month and leaves older history as raw, searchable text.
- **Onboarding topics.** Right after the import (and again if a newer import adds messages),
  the bot journals one `import_pending` event per parked chat that is `recent`. The KB agent
  can then build topics from the last `recent_days` of every active conversation at once, before
  the chats are linked to contacts (step 4c). Linking later only adds the card and swaps the chat
  key for the contact id in those topics.
- **Topics for a chosen period.** `python -m secretary.importer <export> --topics-from YYYY-MM-DD
  [--topics-to YYYY-MM-DD]` imports as usual and then journals one `import_topics` event per chat
  of the export with messages in that period (linked or parked, imported now or before). The KB
  agent builds topics from exactly those dates (step 4d); cards are not summarized from it.
- **The agent never reads `state/import.json`, and reads `history/_import/` only for the window
  of an `import_pending`/`import_topics` event.** Parked chats are not contacts and never get cards. Search
  (`/find`) covers all of them.

## 12. Group chats

The bot can be a member of the owner's Telegram groups (added by the owner only). It records them
like private chats and suggests replies the owner sends themself; it never posts in a group.

- **Id**: the group's chat id, negative, e.g. `-1001234567890` (supergroups start with `-100`). Same
  places as any contact id: `history/<id>/`, `kb/contacts/<id>.md` (`tg_id: -1001234567890`), journal
  `contact`, `state/agent.json` keys, topic `contacts` lists.
- **History**: same format as §3. `name` in the frontmatter is the group title; `username` its public
  @handle, if any. Authors are the individual senders (`**Bob:**`, `**Carol:**`); `Me` is the owner.
  Message ids are per group (never compare them with ids of other chats). Deletions in groups are not
  visible to bots, so group files have no `(deleted)` lines.
- **Journal**: the usual events; `contact_new` carries `"chat_type": "group"|"supergroup"`.
- **Card** (agent): describes the group — purpose, regular participants and their roles, the owner's
  part in it — in the usual sections. Open items are things the owner must do or answer in the group.
- **Privacy**: a group's card and history are only used for replies in that group; private chats are
  never used for group replies, and group content never for private replies.
