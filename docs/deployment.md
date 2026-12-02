# Running on a separate PC (advanced)

> **Setting up the secretary on one PC?** Follow [Install on Windows, step by step](install-windows.md)
> instead; you don't need SSH or this page. This page is for people who want to **manage** the
> secretary PC from another computer, plus reference material (task modes, router, backups, scripts).

The bot has to run continuously to record chats and send drafts. This guide sets it up on a Windows
10/11 PC that stays on, managed from your own computer over SSH; the PC pulls code from GitHub. Keep
the [dedicated-computer advice](local-models.md#use-a-separate-dedicated-computer) in mind: the
secretary PC should not have cloud AI apps, and your everyday computer only needs SSH to it.

Default locations on the remote PC: app `C:\secretary\app`, data `C:\secretary\data`, backups
`C:\secretary\backups`. Set `data_dir = "C:/secretary/data"` in the config you deploy.

On Linux or macOS you can run `python -m secretary -c config.toml` under systemd, launchd or any
process supervisor instead; the scripts below are Windows-only.

## 1. One-time SSH setup

Someone needs to be at the PC once (or use RDP). Follow [scripts/ssh-setup.md](../scripts/ssh-setup.md):
OpenSSH Server, your key, a `secretary-pc` alias, optional Tailscale, and no sleep.

## 2. Bootstrap

This installs Python 3.12 and Git with winget, clones the repo, creates the venv and registers the
`SecretaryBot` scheduled task:

```powershell
ssh secretary-pc "New-Item -ItemType Directory -Force C:\secretary | Out-Null"
scp scripts/remote-bootstrap.ps1 scripts/install-task.ps1 secretary-pc:C:/secretary/
ssh secretary-pc "powershell -NoProfile -ExecutionPolicy Bypass -File C:\secretary\remote-bootstrap.ps1"
```

By default it clones the public repo over HTTPS; no key is needed. **To deploy your own private fork**
pass `-RepoUrl git@github.com:<your-account>/tg-secretary.git`. The first run then prints a deploy
public key and stops: add it on GitHub (fork → Settings → Deploy keys, leave "Allow write access"
off) and run the command again. Re-running the bootstrap is always safe.

## 3. Copy the config and start

```powershell
.\scripts\deploy.ps1 -RemoteHost secretary-pc -CopyConfig
```

## 4. Check

```powershell
.\scripts\status.ps1 -RemoteHost secretary-pc
```

```powershell
.\scripts\logs.ps1 -RemoteHost secretary-pc -Follow
```

## Scheduled task modes

`scripts/install-task.ps1` registers `SecretaryBot` (pythonw, restart on failure, no time limit,
5-minute watchdog trigger). Choose how it runs:

| Mode | Runs when | Notes |
|---|---|---|
| default (Interactive) | only while the user is logged on | no admin needed; use auto-logon for an unattended PC |
| `-S4U` | always, from boot | needs admin to register; no network-share credentials (internet is fine) |
| `-RunAsSystem` | always, from boot | needs admin; the bot runs as SYSTEM |

Example (from an admin SSH session):

```powershell
ssh secretary-pc "powershell -NoProfile -ExecutionPolicy Bypass -File C:\secretary\app\scripts\install-task.ps1 -S4U"
```

The same switches can be passed to `remote-bootstrap.ps1`.

## Updating

There are two ways, for two kinds of people:

- **Users**: run `remote-bootstrap.ps1` again on the secretary PC (or over SSH). It installs the
  **latest release**, keeps the scheduled task as it is, and refuses (rolls back) an update that
  doesn't accept the existing `config.toml`. See [Updating](install-windows.md#updating).
  `-Version vX.Y.Z` picks a release, `-Version main` the development code.
- **Maintainers** testing their own pushes: `deploy.ps1` deploys the newest commit of `main` (or
  `-Branch`), not a release:

```powershell
.\scripts\deploy.ps1 -RemoteHost secretary-pc                # fetch, switch to origin/main, pip, restart
.\scripts\deploy.ps1 -RemoteHost secretary-pc -SkipPip       # faster when requirements didn't change
.\scripts\deploy.ps1 -RemoteHost secretary-pc -CopyConfig    # after editing config.toml locally
```

`deploy.ps1` warns about unpushed or uncommitted local work. After the restart it prints the task
state and the last 20 log lines.

## LLM router

`python -m secretary.llm_router -c config.toml` is a small OpenAI-compatible proxy configured by
`[router]` (see [configuration.md](configuration.md#router-optional)). It checks each upstream's
`/models` every `health_interval` seconds and forwards every request to the first upstream that is up
and has its model loaded, rewriting `model`. A typical setup is a faster model on another PC first and
a model on the bot PC as fallback. A request whose upstream cannot be reached (or answers 409/503) is
retried on the next one before anything was sent back; streamed answers are relayed as they arrive.

- Point the bot (`[llm] base_url = "http://127.0.0.1:47900/v1"`, `model = "secretary"`) and the KB
  agent at the router. `/v1/models` reports `context_length` (hermes needs ≥ 64K).
- Register it like the bot:
  `install-task.ps1 -TaskName SecretaryLLMRouter -Module secretary.llm_router -S4U`. `deploy.ps1`
  restarts it with the bot, and `status.ps1` shows the active upstream.
- Check it with `Invoke-RestMethod http://127.0.0.1:47900/health`; switches are logged in
  `logs/router.log`.
- The other PC's model server must listen on the LAN and usually has no authentication, so allow its
  port in that PC's firewall **only** from the bot PC's address.

## Backups

`scripts/backup.ps1` (runs on the remote) zips the data folder without logs into
`C:\secretary\backups\secretary-data-YYYYMMDD-HHMMSS.zip` (with a consistent SQLite snapshot) and keeps
the newest 14. Register a nightly run once:

```powershell
ssh secretary-pc "powershell -NoProfile -ExecutionPolicy Bypass -File C:\secretary\app\scripts\backup.ps1 -Register -At 03:30"
```

Pull copies off the PC:

```powershell
scp "secretary-pc:C:/secretary/backups/secretary-data-*.zip" .\backups\
```

Backups contain your private chats: store them like any other sensitive data.

To restore: stop the task (`Stop-ScheduledTask SecretaryBot` and the KB agent), unzip into an empty
data folder, and start again.

## Script reference

| Script | Runs | Purpose |
|---|---|---|
| `scripts/remote-bootstrap.ps1` | remote | install tools, clone/update, venv, task (deploy key only for SSH URLs) |
| `scripts/install-task.ps1` | remote | (re)register and start the `SecretaryBot` task (or `-Module secretary.llm_router`) |
| `scripts/backup.ps1` | remote | zip backup with retention; `-Register` for a daily task |
| `scripts/deploy.ps1` | local | pull + pip + restart on the remote |
| `scripts/status.ps1` | local | task, process memory, agent lag, disk, log tail |
| `scripts/logs.ps1` | local | show / follow the bot log |
| `scripts/validate_kb.py` | either | check a data folder's KB against `agent/CONTRACT.md` |
| `scripts/kb_pass.py` | remote (KB agent) | lock, regenerate `TOPICS.md`, validate and write the cursor for a KB agent pass |

All PowerShell scripts have built-in help, for example `Get-Help .\scripts\deploy.ps1 -Full`.
