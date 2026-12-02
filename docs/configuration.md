# Configuration reference

The bot reads `config.toml` (pass another file with `-c`). Start from
[config.example.toml](../config.example.toml). Unknown keys are rejected at startup, so a typo shows
up as an error instead of being silently ignored. Check a config file without starting the bot:
`python -m secretary -c config.toml --check`.

## Environment variables

These override the file and let you keep secrets out of it:

| Variable | Overrides |
|---|---|
| `SECRETARY_BOT_TOKEN` | `[telegram] token` |
| `SECRETARY_OWNER_ID` | `[telegram] owner_id` |
| `SECRETARY_LLM_API_KEY` | `[llm] api_key` |
| `SECRETARY_DATA_DIR` | `[paths] data_dir` |

## `[telegram]`

| Key | Default | Meaning |
|---|---|---|
| `token` | `""` | bot token from @BotFather; Business Mode must be enabled. Required. |
| `owner_id` | `0` | your numeric Telegram user id (the Premium account that connects the bot). Required. |

## `[llm]`

| Key | Default | Meaning |
|---|---|---|
| `base_url` | `https://api.openai.com/v1` | any OpenAI-compatible endpoint (OpenRouter, LM Studio, Ollama `/v1`, vLLM, the [router](deployment.md#llm-router)) |
| `api_key` | `""` | API key; local servers usually accept any value |
| `model` | `gpt-4o-mini` | model id |
| `temperature` | `0.4` | sampling temperature |
| `timeout` | `60` | seconds per request |
| `max_retries` | `2` | retries on transient errors |
| `json_mode` | `true` | the endpoint supports `response_format={"type":"json_object"}` |
| `tools` | `true` | the endpoint supports tool / function calling |
| `extra_body` | `{}` | extra fields added to every request body. Example for local reasoning models: `extra_body = { chat_template_kwargs = { enable_thinking = false } }` |

## `[bot]`

### Drafting

| Key | Default | Meaning |
|---|---|---|
| `default_mode` | `draft` | mode for new contacts: `draft`, `auto` or `ignore` |
| `debounce_seconds` | `20` | wait this long for more messages in a burst before drafting |
| `draft_expiry_hours` | `24` | Telegram allows business replies only within 24 h of the last incoming message |
| `context_budget_tokens` | `3000` | approximate size of the context sent with each draft |
| `tail_cap` | `30` | at most this many not-yet-summarised messages in the reply context |
| `tail_fallback` | `10` | recent messages included when a contact has no summary yet |
| `language_hint` | `""` | extra instruction, e.g. `"Reply in the contact's language"` |

### Index, search and digest

| Key | Default | Meaning |
|---|---|---|
| `index_interval_seconds` | `30` | debounce for rewriting `INDEX.md` |
| `fts_rescan_seconds` | `300` | how often the search index picks up changed KB files |
| `digest_time` | `"09:00"` | local time of the daily digest; `""` disables it |

### Nudges

| Key | Default | Meaning |
|---|---|---|
| `nudge_after_hours` | `4` | nudge when the contact's message has waited this long; `0` disables nudges |
| `nudge_interval_minutes` | `30` | how often to scan |
| `nudge_lookback_days` | `14` | ignore chats whose last message is older than this |
| `nudge_max_per_run` | `3` | nudges per scan, newest first; the rest come on later scans |

### Style learning

| Key | Default | Meaning |
|---|---|---|
| `style_examples_contact` | `5` | your own messages from this chat; `0` turns this part off |
| `style_examples_global` | `5` | your short messages from other chats (no digits, links, @handles or emails) |
| `style_corrections` | `5` | "draft vs. what I sent" pairs, this chat first |
| `style_global` | `true` | `false`: never use anything from other chats |

### Groups

| Key | Default | Meaning |
|---|---|---|
| `group_classify` | `true` | ask the LLM whether new group messages are addressed to you; `false` = draft only on @mentions and replies to you |

### Bot chat tidiness

| Key | Default | Meaning |
|---|---|---|
| `dm_topics` | `true` | use 📥 Inbox / 🗂 History topics (topics must be enabled for the bot in @BotFather) |
| `dm_card_linger_seconds` | `4` | a handled card stays this long, then is deleted |
| `dm_note_ttl_seconds` | `60` | short notices are deleted after this; `0` keeps them |
| `dm_command_ttl_seconds` | `600` | your commands and their answers are deleted after this; `0` keeps them |
| `dm_card_refresh_hours` | `44` | waiting cards are re-posted after this (bots can delete messages only within 48 h) |

### Updates

| Key | Default | Meaning |
|---|---|---|
| `update_check` | `true` | once a day ask GitHub for the latest release number and tell you when a newer version is out (one small request to api.github.com, no chat data); `false` turns it off |

## `[paths]`

| Key | Default | Meaning |
|---|---|---|
| `data_dir` | `data` | data folder; relative to the folder of `config.toml`, or absolute (e.g. `C:/secretary/data`) |

## `[router]` (optional)

Read only by `python -m secretary.llm_router`. See [LLM router](deployment.md#llm-router).

| Key | Default | Meaning |
|---|---|---|
| `listen` | `127.0.0.1:47900` | address the router listens on |
| `model_name` | `secretary` | the model id clients use |
| `context_length` | `65536` | reported to clients; keep it at or below the smallest upstream's context (hermes needs 64K) |
| `health_interval` | `15` | seconds between `/models` checks |
| `health_timeout` | `2` | seconds per health check |
| `connect_timeout` | `3` | seconds to connect to an upstream before trying the next |
| `read_timeout` | `900` | longest silence allowed between chunks of an upstream answer |
| `[[router.upstreams]]` | | one block per upstream, first = preferred: `name`, `base_url`, `model` (required, at least one) |
