# Install on Windows, step by step

This guide is written for **non-developers**. You don't need to know programming: if you can install
an app, copy and paste a command, and edit a text file in Notepad, you can set this up. Plan about an
hour, most of it waiting for downloads.

At the end you will have, on one Windows PC:

- a **local AI model** (PolyStrata with Gemma 4) that writes the drafts, with no cloud involved,
- the **secretary bot**, which starts automatically with Windows,
- optionally **Hermes**, an AI assistant that keeps your knowledge base up to date and that you can
  chat with about your contacts.

Each step ends with a **✅ Check**. Don't continue until the check passes; if it doesn't, see
[Troubleshooting](troubleshooting.md).

## Words you'll see

| Word | Meaning |
|---|---|
| **LLM / model** | the AI that writes text. Here it runs on your own PC. |
| **Endpoint** | the web address where the model answers, e.g. `http://127.0.0.1:8080/v1`. `127.0.0.1` means "this PC". |
| **Bot token** | a password-like key for your Telegram bot. Keep it secret. |
| **User id** | your account's number in Telegram, e.g. `123456789`. Not your phone number. |
| **PowerShell** | Windows' command window. You paste commands into it and press Enter. |
| **Scheduled task** | a Windows feature that starts a program automatically, e.g. at logon. |
| **Data folder** | `C:\secretary\data`: all chats and notes the secretary keeps, as plain text files. |

---

## Step 1. Check the computer

You need:

- **Windows 10 or 11**
- for the local model: an **NVIDIA graphics card with 8 GB or more** (RTX 20-series or newer), about
  **32 GB RAM** in total, and **40 GB free disk space**. See [Choosing the AI model](local-models.md)
  for other options.
- **Telegram Premium** on your own Telegram account (Telegram Business needs it).

> ⚠️ **Use a dedicated computer.** The secretary keeps all your private conversations in plain files.
> Any app on the same PC that can read files can read them, including cloud AI apps such as ChatGPT,
> Claude, Copilot or Gemini desktop apps. Install the secretary on a PC (or at least a Windows user
> account) **without any cloud AI apps**. Why this matters: [Use a separate, dedicated
> computer](local-models.md#use-a-separate-dedicated-computer).

**✅ Check:** *Settings → System → About* shows Windows 10/11 and your RAM. *Task Manager →
Performance → GPU* shows your graphics card and its "Dedicated GPU memory".

No suitable graphics card? You can still use the secretary with a cloud model (see
[local-models.md](local-models.md#also-works)), but your chats then go to that provider.

## Step 2. Install the local AI model (PolyStrata + Gemma 4)

1. Open <https://github.com/simplexai-labs/PolyStrata>, click the green **Code** button →
   **Download ZIP**.
2. Unzip it, for example to `C:\PolyStrata` (right-click the ZIP → *Extract All…*).
3. Open the folder and double-click **`START-HERE.bat`**. If Windows shows "Windows protected your
   PC", click *More info → Run anyway*.
4. Answer the questions: choose **Gemma 4** as the model. For the rest, press **Enter** to accept the
   recommended choice. If you plan to use Hermes (step 9), choose a context of **64K or more**.
5. Wait for the download (11–17 GB) and the start. While the model loads, the PC may be slow for 1–3
   minutes. **Leave the window open**: closing it stops the model.

**✅ Check:** open <http://127.0.0.1:8080> in your browser: PolyStrata's page appears. Then open
<http://127.0.0.1:8080/v1/models> and write down the text after `"id":` (for example
`gemma-4-26b-a4b-qat-ud-q4_k_xl`). You'll need it in step 5.

After a restart of the PC, start PolyStrata again with `START-HERE.bat`. To start it automatically,
put a shortcut to `START-HERE.bat` into the Startup folder (press **Win + R**, type `shell:startup`,
press Enter, and paste the shortcut there).

## Step 3. Create your Telegram bot

Do this in the Telegram app (phone or desktop) on your Premium account.

1. Open [@BotFather](https://t.me/BotFather) and send `/newbot`. Choose a name (e.g. "My Secretary")
   and a username ending in `bot` (e.g. `my_secretary_2026_bot`).
2. BotFather replies with a **token** like `123456789:AAH...`. Copy it somewhere safe; it is a
   password for your bot.
3. Turn on Business Mode: in BotFather send `/mybots` → choose your bot → **Bot Settings** →
   **Business Mode** → **Turn on**.
4. Recommended: in the same **Bot Settings**, turn on **topics**. The bot chat then
   gets a tidy 📥 Inbox section.
5. Connect the bot to your account: Telegram **Settings → Telegram Business → Chatbots**, type your
   bot's username, then
   - allow **Reply to messages**,
   - allow **Read messages** (so a chat is marked read once you send or skip its draft),
   - choose which chats it may see (all private chats, or only selected ones).
6. Find your **user id**: open [@userinfobot](https://t.me/userinfobot), press Start, and copy the
   number it shows as "Id".

**✅ Check:** you have the **token**, your **user id**, and your bot appears under *Settings →
Telegram Business → Chatbots*.

## Step 4. Install the secretary

1. Press the **Start** button, type `PowerShell`, and open **Windows PowerShell** (a normal window is
   fine; no "Run as administrator" needed).
2. Copy this whole block, paste it into the window (right-click pastes), and press Enter:

   ```powershell
   New-Item -ItemType Directory -Force C:\secretary | Out-Null
   Invoke-WebRequest https://github.com/artiomenko/tg-secretary/releases/latest/download/remote-bootstrap.ps1 -OutFile C:\secretary\remote-bootstrap.ps1
   powershell -NoProfile -ExecutionPolicy Bypass -File C:\secretary\remote-bootstrap.ps1
   ```

   What it does: downloads the installer script and runs it. The installer gets Python and Git (the
   tools the secretary needs) if they are missing, downloads the **latest release** of the secretary
   into `C:\secretary\app`,
   prepares it, creates the data folder `C:\secretary\data`, and registers the "SecretaryBot"
   scheduled task. `-ExecutionPolicy Bypass` only allows this one script to run; it doesn't change
   your Windows settings.
3. If Windows asks "Do you want to allow this app to make changes?" while Python or Git installs,
   click **Yes**.

**✅ Check:** the window ends with **"Bootstrap finished: v…"** in green, showing the installed
version. A yellow warning that
`config.toml` is missing is expected: you create it in the next step. If it says Python was installed
but can't be found, close PowerShell, open a new one, and run the last line again.

## Step 5. Write the settings file

1. In PowerShell run:

   ```powershell
   notepad C:\secretary\app\config.toml
   ```

   Notepad asks whether to create a new file: click **Yes**.
2. Paste the text below and replace the three marked values:

   ```toml
   [telegram]
   token = "PASTE-YOUR-BOT-TOKEN-HERE"
   owner_id = 123456789                        # your user id from step 3

   [llm]
   base_url = "http://127.0.0.1:8080/v1"
   api_key = "local"
   model = "gemma-4-26b-a4b-qat-ud-q4_k_xl"    # the id you wrote down in step 2
   temperature = 1
   timeout = 180
   extra_body = { chat_template_kwargs = { enable_thinking = false } }

   [paths]
   data_dir = "C:/secretary/data"
   ```

3. Save (**Ctrl + S**) and close Notepad.
4. Let the secretary check the file:

   ```powershell
   cd C:\secretary\app
   .\.venv\Scripts\python.exe -m secretary -c config.toml --check
   ```

Everything else has sensible defaults. All settings are explained in
[configuration.md](configuration.md). The full template with comments is
`C:\secretary\app\config.example.toml`.

> Keep `config.toml` private: it contains your bot token.

**✅ Check:** the check prints **"config OK"**. Otherwise it lists what to fix. Make sure the
quotes stayed straight (`"`), not curly ones.

## Step 6. First start (test run)

1. Make sure PolyStrata is running (step 2).
2. In PowerShell run:

   ```powershell
   cd C:\secretary\app
   .\.venv\Scripts\python.exe -m secretary -c config.toml
   ```

   The window shows log lines; leave it open.
3. In Telegram, open your bot and press **Start** (or send `/start`). The bot can only message you
   after this.
4. Send `/status`.

**✅ Check:** the bot answers `/status` with the business connection and "can reply". Ask a friend to
send you a message: within about a minute you get a draft with **Send / Edit / Regen / Skip**.

Then stop the test run: click into the PowerShell window and press **Ctrl + C**.

## Step 7. Start automatically

The installer already registered the **SecretaryBot** task. Start it now:

```powershell
Start-ScheduledTask SecretaryBot
```

From now on it starts when you log on to Windows and restarts itself if it stops. It runs in the
background without a window.

- Want it to run even when nobody is logged on (e.g. after a power cut)? Open PowerShell **as
  administrator** and run
  `powershell -NoProfile -ExecutionPolicy Bypass -File C:\secretary\app\scripts\install-task.ps1 -S4U`.
- Make sure the PC doesn't go to sleep: *Settings → System → Power → Screen and sleep → "Never"* for
  sleep when plugged in.

**✅ Check:** send `/status` to the bot again: it answers. The log is in
`C:\secretary\data\logs\secretary.log`.

## Step 8. Tell the secretary about yourself

Open `C:\secretary\data\kb\_owner.md` in Notepad. Describe who you are, how you write (tone, length,
greetings, emoji) and your rules ("never agree to meetings on Sundays"). This text is part of every
draft and has the biggest effect on how much the drafts sound like you. Save; no restart needed.

**✅ Check:** send `/brief` + a contact's name, or wait for the next draft, and see whether it sounds
more like you.

## Step 9 (recommended). Hermes: your knowledge base and AI assistant

Out of the box, drafts see your profile and the recent messages of a chat. **Hermes Agent** turns the
full history into contact cards and topic notes, so drafts and answers know the whole story. Because
your local model is already running, Hermes is also the most convenient way to **work with the
secretary's data**: you can ask it about your contacts, open items and past conversations, all
privately on this PC.

Hermes has a Windows app, **Hermes Desktop**:

1. Download it from <https://hermes-agent.nousresearch.com/desktop> and install it (docs:
   <https://hermes-agent.nousresearch.com/docs/>). The Windows app is newer than Hermes' command-line
   version; check its docs for the current status.
2. In Hermes' model settings choose a **custom / OpenAI-compatible** provider with the address
   `http://127.0.0.1:8080/v1` and the same model id as in step 5. **Don't** sign in to a cloud model
   there; that would send your chats out.
3. Give Hermes the secretary's instructions: [agent/AGENTS.md](../agent/AGENTS.md) and the skill
   [agent/skill/SKILL.md](../agent/skill/SKILL.md), with the data folder `C:\secretary\data`.
4. For automatic updates every few minutes, follow [agent/HERMES_SETUP.md](../agent/HERMES_SETUP.md).

More background: [Knowledge base agent](kb-agent.md).

**✅ Check:** after Hermes' first pass, `/status` shows a small "KB agent lag", and `/who` + a
contact's name shows a filled-in card.

## Step 10 (optional). Import your old chats

The bot only sees messages that arrive after it was connected. To give it your history, export your
chats from Telegram Desktop and import them: see [Importing past chats](importing.md).

---

## Updating

**You'll be told.** Once a day the bot checks whether a new version has been released. If so, you get
one message in the bot chat: "🆕 Update available", with a link to what's new and the exact command
to run. `/status` and the daily digest also show it until you update. (Turn this off with
`update_check = false` in `[bot]`.) You can also follow releases on GitHub: on the
[project page](https://github.com/artiomenko/tg-secretary) click **Watch → Custom → Releases**.

**To update**, run this in PowerShell on the secretary PC:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File C:\secretary\app\scripts\remote-bootstrap.ps1
```

What happens:

- It installs the **newest release** (never unfinished work), then restarts the bot. Your
  `config.toml`, your data and the way the bot starts (step 7) stay exactly as they are.
- It checks your `config.toml` against the new version first. If the new version needs a change
  (the message and the release notes say "Action needed"), the update is **not applied**: the
  previous version keeps running, and the window shows what to change. Edit `config.toml` as
  described in the release notes and run the command again.
- Changed your mind? Go back to an earlier release with `-Version`, for example
  `... remote-bootstrap.ps1 -Version v0.1.0`. The list of versions is on the
  [releases page](https://github.com/artiomenko/tg-secretary/releases).

What changed in each version: [CHANGELOG.md](../CHANGELOG.md).

**If you use Hermes (step 9):** the update does not touch Hermes' copy of the skill. When the release
notes mention the KB agent, copy the skill files and the gate script again as described in
[agent/HERMES_SETUP.md](../agent/HERMES_SETUP.md) (steps 2–3 and "Save GPU time and tokens").

## Backups

Your data is in `C:\secretary\data`. To back it up, see [Backups](deployment.md#backups) (a nightly
zip with one command). Store backups privately: they contain your chats.

## Uninstalling

1. In Telegram: *Settings → Telegram Business → Chatbots* → remove the bot.
2. In PowerShell:

   ```powershell
   Stop-ScheduledTask SecretaryBot
   ```

   ```powershell
   Unregister-ScheduledTask SecretaryBot -Confirm:$false
   ```

3. Delete `C:\secretary\app`. Delete `C:\secretary\data` only if you no longer want the recorded
   chats and notes; this can't be undone.
4. Optionally delete the bot in @BotFather (`/deletebot`) and uninstall PolyStrata by deleting its
   folders.
