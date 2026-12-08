# User guide

Everything happens in your private chat with the bot. Only your account (`owner_id`) gets answers;
everyone else is ignored.

## Draft cards

For each incoming message burst (the bot waits `debounce_seconds` for more messages), you get a draft
reply with four buttons:

| Button | What it does |
|---|---|
| **Send** | sends the draft to the contact as is and marks their chat as read |
| **Edit** | the bot asks for your own text; only your reply to that prompt is sent, as you typed it |
| **Regen** | writes a new draft |
| **Skip** | closes the card without sending and marks the chat as read |

Marking chats as read needs the **Read messages** permission in Telegram Business → Chatbots. Auto
replies leave the chat unread, so you still notice them.

<table>
  <tr>
    <td align="center" width="33%"><img src="images/draft-cards.webp" width="240" alt="Draft cards for incoming messages, each with Send, Edit, Regen and Skip buttons"></td>
    <td align="center" width="33%"><img src="images/edit-draft.webp" width="240" alt="After tapping Edit, the bot asks for your own text; you type it as a reply"></td>
    <td align="center" width="33%"><img src="images/edit-sent.webp" width="240" alt="The bot confirms your text was sent to the contact"></td>
  </tr>
  <tr>
    <td align="center"><sub><b>1.</b> Each incoming message gets a card: the contact's message, then the draft. The pinned message counts what is waiting.</sub></td>
    <td align="center"><sub><b>2.</b> <b>Edit</b>: the bot asks for your text. Reply to that prompt with exactly what should be sent.</sub></td>
    <td align="center"><sub><b>3.</b> The bot confirms what was sent: "✅ Sent to …". The contact receives it from your account.</sub></td>
  </tr>
</table>

- **Steer a draft by quoting it.** Reply to (quote) the draft card with an instruction such as
  "shorter, propose Friday". Nothing is sent; the draft is regenerated in place. Commands like `/who`
  still work as replies.
- **Answering in the chat yourself** cancels the draft.
- Replies longer than Telegram's 4096-character limit are sent as several messages.
- Telegram lets a business bot reply only **within 24 hours** of the contact's last message. Older
  drafts expire instead of being sent.

## Reply modes

Each contact has a mode; new contacts get `default_mode`.

| Mode | Behaviour |
|---|---|
| `draft` (default) | you approve every reply |
| `auto` | the reply is sent without asking; you get a notification |
| `ignore` | messages are recorded, no drafts |

Change it with `/mode <name> draft|auto|ignore`. `/pause` stops all drafting and auto-replies
(recording continues) until `/resume`.

## Commands

| Command | What it does |
|---|---|
| `/status` | connection state, reply rights, pause flag, open drafts, KB agent lag |
| `/who <name>` | contact card: mode, tags, topics, key facts, open items |
| `/topic <name>` | topic summary, decisions, open items |
| `/topics` | topic index |
| `/find <query>` | full-text search over the knowledge base |
| `/open [name]` | open items (all contacts or one) |
| `/brief <name>` | short LLM briefing before a call or meeting |
| `/mode <name> draft\|auto\|ignore` | set the reply mode for a contact |
| `/pause`, `/resume` | stop / resume all drafting and auto-replies (recording continues) |
| `/sync [name]` | ask the KB agent to refresh a contact now |
| `/digest` | activity of the last 24 h, open drafts and items (also sent daily at `digest_time`); tap **✅ Read** under it to delete it. Also in the bot's `/` menu |
| `/reindex` | rebuild the search index |
| `/groups` | list the groups the bot is in; add it to a group |
| `/imports [name]` | imported chats not yet linked to a contact |
| `/link <key> <name>` | link an imported chat to a contact |
| `/unlink <name>` | undo the last link (until the KB agent processed it) |

Contact names are matched fuzzily: names, @usernames, aliases, Cyrillic or Latin spelling.

## Asking questions

Any other message is a question about your chats and knowledge base, for example "when is the call
with Anna?" or "what's open on the website redesign?".

## Nudges about unanswered chats

Every `nudge_interval_minutes` the bot looks for chats whose newest message is the contact's and has
waited at least `nudge_after_hours` (up to `nudge_lookback_days` back, imported history included).
Each such message gets one nudge: a reminder under the open draft if there is one, otherwise a fresh
suggested reply. Inside the 24 h reply window it has the usual Send/Edit/Regen/Skip buttons; after
that it is copy-only text with Regen/Done. Set `nudge_after_hours = 0` to turn nudges off.

## Style learning

Drafts also see how you really write:

- your own recently typed messages, and
- **corrections**: a draft you changed with Edit, or ignored and answered yourself. Both are stored as
  "draft vs. what I sent" in `state/feedback.jsonl`.

Items from the same chat come first. Short items from other chats are added for tone only, and only
when they contain no digits, links, @handles or emails. Unchanged bot sends never count as your
style. Tune it with the `style_*` settings in [configuration.md](configuration.md). To see what a
contact's drafts would get:

```powershell
python -m secretary.style -c config.toml --contact <id>
```

## Group chats

Groups don't come through Telegram Business, so the bot joins them as an ordinary member. First
disable privacy mode in @BotFather (`/setprivacy` → your bot → **Disable**; see [Telegram setup](getting-started.md#telegram-setup-reference)), then
send `/groups` to the bot and tap **➕ Add to group**. If the bot was already in a group before you
changed privacy mode, remove and re-add it.

- Only you can add it: if anyone else adds it to a group, it leaves at once and tells you.
- It records every message in `history/<group id>/`, and the KB agent keeps a card for the group.
- When someone @mentions you or replies to you, or the LLM decides a new message is addressed to you
  (`group_classify`), you get a draft with **📋 Copy** (drafts up to 256 characters) and **↗ Open**.
  There is one draft per person who addressed you (up to 3 per batch). For public groups, Open fills
  the draft into your message box; for private groups it jumps to the message.
- **The bot never writes in groups**: you send the reply from your own account. A draft closes when
  you reply to that person in Telegram or send (nearly) the draft's text; otherwise tap ✔ Done.
- `/mode <group> ignore` keeps recording without drafts.
- Limits: bots can't see deletions in groups, nor messages from before they joined.

## Inbox topic

With topics turned on for the bot in @BotFather (and `dm_topics = true`), the bot chat has a
**📥 Inbox** topic: only drafts waiting for you, plus a pinned "N waiting" summary. One silent line per
handled draft is posted outside the topics, so it shows in the chat's **All** view.

Handled cards, short notices and your commands with their answers delete themselves after a while
(`dm_*` settings). Waiting cards are re-posted after `dm_card_refresh_hours`, because bots can delete
messages only within 48 hours. Without topics everything happens in one chat and there are no handled-draft
lines.

## Updates

When a new version is released, the bot sends you one "🆕 Update available" message with a link to
the release notes and the command to run on the secretary PC; `/status` shows your installed version
and, until you update, the available one. Details: [Updating](install-windows.md#updating).

## Your owner profile

Edit `kb/_owner.md` in the data folder to describe yourself, your tone and your rules. It is part of
every reply prompt.
