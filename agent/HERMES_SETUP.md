# Running the KB agent with hermes-agent (Windows)

> **Prefer an app?** Hermes also has a Windows desktop app,
> [Hermes Desktop](https://hermes-agent.nousresearch.com/desktop): see step 9 of
> [docs/install-windows.md](../docs/install-windows.md) for the quick setup with a local model, and
> [docs/kb-agent.md](../docs/kb-agent.md) for why Hermes is the recommended way to work with the
> secretary's data. This page covers the scheduled, unattended maintenance passes.

This guide wires **hermes-agent** (Nous Research) on the Windows PC that holds the
secretary data folder, so it runs the `secretary-kb-maintenance` skill every 10 minutes and a
compaction pass once a week. Any other capable agent can do the same job by following
`agent/AGENTS.md`; only sections 2–5 are hermes-specific.

> **What is verified and what is not.** The KB side (AGENTS.md, the skill, templates,
> examples, `scripts/validate_kb.py`) is tested in this repository. The hermes commands
> below follow hermes' public documentation as understood when this was written, but they
> were **not** executed against a real hermes install. Everything marked
> **(verify with hermes docs)** must be checked against
> <https://github.com/NousResearch/hermes-agent> before you rely on it — hermes changes
> quickly.

Placeholders: `DATA_DIR` = the bot's data folder (e.g. `D:\secretary-data`),
`REPO` = this repository checkout (e.g. `C:\secretary\app`).

---

## 1. Prerequisites

- Windows 10/11, PowerShell, the bot already running and producing
  `DATA_DIR\journal.jsonl` and `DATA_DIR\history\`.
- An LLM provider account/key for hermes (OpenRouter, Nous Portal, OpenAI-compatible
  endpoint, local model, …). **This is the only place KB content is sent.** Choose a
  provider whose data-retention terms you accept for private conversations.
- A strong model is recommended: the pass involves careful editing of several files
  (structure-following matters more than speed).

## 2. Install hermes-agent

Use the official native-Windows install command — **see
https://github.com/NousResearch/hermes-agent for the current install command** (a
PowerShell one-liner in the README / docs). Do not copy install URLs from anywhere else.

Notes:
- The native install lives under `%LOCALAPPDATA%\hermes` (verify with hermes docs).
- The installer uses **uv** (`uv.exe`) to manage Python. Some antivirus products flag
  `uv.exe` as a false positive and quarantine it, which makes the install fail halfway.
  If that happens, check your AV quarantine, restore the file and add an exclusion for the
  uv/hermes folders — only after confirming the binary came from the official installer.
- Open a new terminal afterwards and check that `hermes --version` (or `hermes --help`)
  works.

## 3. Configure the model

```powershell
hermes model        # interactive: pick provider and model, enter the API key
hermes setup        # optional full wizard (tools, gateway, …)  (verify with hermes docs)
```

Recommendations:
- Disable tools the KB agent does not need (web search, browser, image generation,
  messaging/"send message" tools) via `hermes tools` or the config file
  (verify with hermes docs). The pass needs only file read/write (and optionally a
  terminal to run Python for the validator).
- Do **not** connect hermes' messaging gateway to the owner's Telegram account or to the
  bot's token. The KB agent must never send messages to contacts.

## 4. Install the skill

1. Find hermes' user skills folder (verify with hermes docs). On Linux/macOS it is
   `~/.hermes/skills/`; for the native Windows install it is expected under
   `%LOCALAPPDATA%\hermes\` (e.g. `%LOCALAPPDATA%\hermes\skills\`) or
   `%USERPROFILE%\.hermes\skills\` — **to be confirmed in the hermes docs**. Running
   `hermes skills list` (verify) should show where installed skills come from.
2. Copy the skill and its reference files into a folder named after the skill:

   ```powershell
   $Skills = "$env:LOCALAPPDATA\hermes\skills"          # adjust to the confirmed folder
   $Dst = Join-Path $Skills "secretary-kb-maintenance"
   New-Item -ItemType Directory -Force $Dst, "$Dst\scripts" | Out-Null
   Copy-Item REPO\agent\skill\SKILL.md     $Dst
   Copy-Item REPO\agent\AGENTS.md          $Dst
   Copy-Item REPO\agent\CONTRACT.md        $Dst
   Copy-Item REPO\agent\templates          $Dst -Recurse
   Copy-Item REPO\scripts\validate_kb.py   "$Dst\scripts"
   Copy-Item REPO\scripts\kb_pass.py       "$Dst\scripts"
   ```

   After a repository update, copy `SKILL.md`, `AGENTS.md`, `validate_kb.py` and
   `kb_pass.py` again and redo step 3: the skill and the helper must match.

3. Replace the placeholders in the installed `SKILL.md` and `AGENTS.md`: `{{DATA_DIR}}` with
   the data folder and `{{KB_PASS}}` with the command that runs the pass helper — a Python
   with PyYAML (the bot's venv has it) plus the copied `kb_pass.py` (forward slashes are fine):

   ```powershell
   $KbPass = "REPO/.venv/Scripts/python.exe $($Dst -replace '\','/')/scripts/kb_pass.py"
   foreach ($f in "$Dst\SKILL.md", "$Dst\AGENTS.md") {
     $t = [IO.File]::ReadAllText($f).Replace('{{DATA_DIR}}', 'D:/secretary-data').Replace('{{KB_PASS}}', $KbPass)
     [IO.File]::WriteAllText($f, $t, (New-Object Text.UTF8Encoding $false))
   }
   ```

   `kb_pass.py` is what makes a pass safe: it takes the lock, regenerates `kb/TOPICS.md`,
   validates the KB and writes the cursor `state/agent.json` only when the KB is valid. The
   agent itself writes only cards and topics. Check it runs:
   `REPO\.venv\Scripts\python.exe $Dst\scripts\kb_pass.py --help`.

4. Start `hermes` and ask: *"Which skills do you have? Show the secretary-kb-maintenance
   skill."* It should find it. (Skills are agentskills.io-style folders with a `SKILL.md`;
   hermes loads them on demand.)

`validate_kb.py` and `kb_pass.py` need Python 3.10+ with PyYAML — use the bot's venv
(`REPO\.venv\Scripts\python.exe`), as in `{{KB_PASS}}` above. The agent needs hermes'
terminal tool to run them.

## 5. Schedule the jobs

hermes has a built-in cron scheduler; jobs can be created in natural language from a hermes
chat or via the `hermes cron` command family. Scheduled jobs are executed by the hermes
gateway/scheduler process, so that process must be running (and should start with
Windows) — **verify exact commands and how to run the scheduler as a background
service with hermes docs.**

Create the jobs from a `hermes` chat, for example:

```text
Create a cron job named "secretary-kb-pass" that runs every 10 minutes:
"Use the secretary-kb-maintenance skill and run one maintenance pass (Variant A) on
D:/secretary-data. The pass is finished only when kb_pass.py finish prints OK; if it lists
problems, fix them and run it again (at most 3 times), otherwise run kb_pass.py abort.
Report only counts, contact ids, topic slugs and the finish result."
Deliver the result locally only (do not send it to any messaging platform).
```

```text
Create a cron job named "secretary-kb-compaction" that runs every Sunday at 04:00:
"Use the secretary-kb-maintenance skill and run the weekly compaction (Variant B) on
D:/secretary-data. It is finished only when kb_pass.py finish --compaction prints OK.
Report only counts, contact ids, topic slugs and the finish result."
Deliver the result locally only.
```

Then list the jobs (e.g. `hermes cron list`, verify with hermes docs) and check:
- schedule is every 10 minutes / weekly,
- delivery target is local (no Telegram/Discord/… delivery of run reports),
- the two jobs cannot overlap in practice; the skill's `state/agent.lock` also prevents
  concurrent passes.

Schedule syntax (natural language vs. `*/10 * * * *` style) differs between hermes
versions — **verify with hermes docs**.

### Save GPU time and tokens

Every pass costs a full model prompt (the hermes system prompt, tools and the skill: tens of
thousands of tokens, about a minute of prefill on a local GPU), even when there is nothing
new. These settings keep that small:

1. **Skip idle passes without the model.** hermes cron runs a job's pre-run `script` first;
   a last stdout line `{"wakeAgent": false}` skips the run with no model call.
   `scripts/kb_gate.py` prints exactly that when there are no new journal events (or a pass
   is still running). Scripts must live in `$HERMES_HOME\scripts` (here
   `%LOCALAPPDATA%\hermes\scripts`); the gate needs only the standard library:

   ```powershell
   $Gate = "$env:LOCALAPPDATA\hermes\scripts\secretary_kb_gate.py"
   New-Item -ItemType Directory -Force (Split-Path $Gate) | Out-Null
   $t = [IO.File]::ReadAllText("REPO\scripts\kb_gate.py").Replace('{{DATA_DIR}}', 'D:/secretary-data')
   [IO.File]::WriteAllText($Gate, $t, (New-Object Text.UTF8Encoding $false))
   python $Gate                       # prints PENDING/NOTHING TO DO and {"wakeAgent": ...}
   ```

   Then attach it to the job: from a hermes chat, *"update the cron job secretary-kb-pass:
   script secretary_kb_gate.py"* (the `cronjob` tool's `script` field; `hermes cron edit`
   documents `--script` only together with `--no-agent`, which would turn the agent off —
   **verify with hermes docs**). Check with `hermes cron list` that the job shows the script
   and still runs the agent.
2. **Only the tools the pass needs, and less thinking.** Set the job's `enabled_toolsets`
   to `["terminal", "file"]` (the job already loads the skill) and its `reasoning_effort` to
   `low` (from a hermes chat: *"update the cron job secretary-kb-pass: enabled_toolsets
   terminal, file; reasoning effort low"*). Browser, vision, image, web and the other tool
   schemas then stay out of every prompt, and a local model with a large thinking budget
   does not think for minutes per step. Re-creating the job drops these settings (and the
   script): set them again.
3. **A working compression model.** When the context fills up, hermes summarizes older
   turns with `auxiliary.compression.model` (empty = the main model). If that model is
   unavailable, hermes only drops old tool output, and a pass can lose its own progress and
   loop. Point it at your local endpoint (e.g. `hermes config set
   auxiliary.compression.model <model name>`, plus `auxiliary.compression.base_url` if
   needed) and check that `logs/agent.log` shows no `summary_model_benched`.
4. **Bounded runs.** `agent.max_turns` (e.g. 60) caps the tool-call turns of a run;
   `HERMES_CRON_TIMEOUT` (seconds of inactivity, default 600) stops a stuck run. A pass
   that stops early is safe: the lock goes stale after 30 minutes and the next pass
   repeats the batch.

The pass itself is kept small by `kb_pass.py`: `begin` takes at most 60 journal events
(`--max-events`) and prints a work list, and `messages` hands the agent only the messages
it needs, a page at a time. A backlog (for example after an import or downtime) drains
over several passes instead of one huge prompt.

## 6. Restrict file access to the data folder

hermes' local terminal and file tools run with the permissions of the Windows user that
runs hermes. hermes does not (as far as verified here) offer a per-folder sandbox for the
local backend, so restrict access at the OS level:

1. Create a dedicated local Windows user for hermes (e.g. `kbagent`) and run the hermes
   scheduler/gateway as that user.
2. Give it modify rights on the data folder only, and read-only rights where needed:

   ```powershell
   icacls D:\secretary-data /grant "kbagent:(OI)(CI)M"
   icacls D:\secretary-data\history /grant "kbagent:(OI)(CI)RX"
   icacls D:\secretary-data\journal.jsonl /grant "kbagent:R"
   icacls D:\secretary-data\INDEX.md /grant "kbagent:R"
   icacls D:\secretary-data\kb\_owner.md /grant "kbagent:R"
   icacls D:\secretary-data\state\bot.db /deny "kbagent:(R,W)"
   icacls D:\secretary-data\logs /deny "kbagent:(OI)(CI)(R,W)"
   ```

   Review the result with `icacls D:\secretary-data` — inherited permissions from the
   parent folder may still grant more; adjust to your setup. The bot's own user keeps full
   control. Do not put API keys or other secrets inside the data folder.
3. Alternatively, if you use hermes' Docker terminal backend, mount only `DATA_DIR`
   (verify the backend configuration with hermes docs).

Even with these restrictions, the agent follows AGENTS.md's single-writer rule; the ACLs
are a safety net, not the primary mechanism.

## 7. Test against the examples before going live

1. Copy the example input to a scratch folder:

   ```powershell
   Copy-Item REPO\agent\examples\before C:\temp\kb-test -Recurse
   ```

2. Ask hermes (interactive chat, not cron): *"Use the secretary-kb-maintenance skill and
   run one maintenance pass on C:/temp/kb-test. Assume the current time is
   2026-11-05 15:00 +02:00."*
3. Validate and compare:

   ```powershell
   REPO\.venv\Scripts\python REPO\scripts\validate_kb.py C:\temp\kb-test --before REPO\agent\examples\before
   ```

   It must print `OK`. Then diff `C:\temp\kb-test\kb` and `state` against
   `REPO\agent\examples\after\` — wording will differ, but the facts, open items (who owes
   what, which are closed), topics, `summarized_through` values (248 and 5129) and
   `journal_seq` (43) should match. Check in particular that the edited budget (EUR 35k),
   the edited payment terms (net 45) and the edited fee (15,000 RUB) were used, and that
   the deleted NDA message did not produce an open item. See `agent/examples/README.md`.
4. Run the pass a second time: nothing should change (idempotency).
5. Only then point the cron jobs at the real `DATA_DIR`, and run the validator on it after
   the first few scheduled passes.

## 8. Operating notes

- To force a contact to be refreshed while a conversation is active, use the bot's
  `/sync` command (journal `sync_request`).
- If the owner edits a card, only the `## Profile` section is preserved by contract; other
  sections are regenerated over time.
- If a pass reports a problem (bad journal line, unknown version), the cursor does not
  advance; fix the cause and the next scheduled pass catches up automatically.
- Upgrading the skill: repeat section 4 (it overwrites the installed copy) and re-apply the
  `{{DATA_DIR}}` replacement.
