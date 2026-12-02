# One-time remote PC preparation (OpenSSH)

After this guide you can manage the remote Windows PC entirely from your own computer with
`ssh secretary-pc ...`, `scripts/deploy.ps1`, `scripts/status.ps1` and `scripts/logs.ps1`.

Steps 1-3 and 5 must be done **on the remote PC once** (someone sitting at it, or over an existing
RDP / remote-support session). Everything else happens on your local computer.

Names used below: remote Windows user `bob`, remote PC `SECRETARY-PC`, ssh alias `secretary-pc`.

---

## 1. Install and start OpenSSH Server (remote, elevated PowerShell)

Open **PowerShell as Administrator** on the remote PC:

```powershell
# install (no-op if already installed)
Get-WindowsCapability -Online -Name OpenSSH.Server*
Add-WindowsCapability -Online -Name OpenSSH.Server~~~~0.0.1.0

# start now and on every boot
Start-Service sshd
Set-Service -Name sshd -StartupType Automatic

# firewall rule (the installer usually creates it; this makes sure)
if (-not (Get-NetFirewallRule -Name 'OpenSSH-Server-In-TCP' -ErrorAction SilentlyContinue)) {
    New-NetFirewallRule -Name 'OpenSSH-Server-In-TCP' -DisplayName 'OpenSSH Server (sshd)' `
        -Enabled True -Direction Inbound -Protocol TCP -Action Allow -LocalPort 22
}
```

If you will only connect over Tailscale (step 6) you can restrict the rule to the Tailscale range:
`Set-NetFirewallRule -Name OpenSSH-Server-In-TCP -RemoteAddress 100.64.0.0/10`.

## 2. Make PowerShell the default ssh shell (remote, elevated)

The deploy scripts work with either shell, but PowerShell is much nicer interactively and allows longer
command lines:

```powershell
New-ItemProperty -Path 'HKLM:\SOFTWARE\OpenSSH' -Name DefaultShell `
    -Value 'C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe' -PropertyType String -Force
```

## 3. Disable sleep (remote, elevated)

A sleeping PC answers no Telegram messages:

```powershell
powercfg /change standby-timeout-ac 0
powercfg /change hibernate-timeout-ac 0
powercfg /change monitor-timeout-ac 15     # screen may turn off, that's fine
powercfg /hibernate off                    # optional
```

On a laptop also set "When I close the lid" to "Do nothing" (Control Panel -> Power Options) and keep it
plugged in. Consider enabling automatic restart after power loss in the BIOS.

## 4. Create your key (local)

On **your** computer (skip if `~/.ssh/id_ed25519` already exists):

```powershell
ssh-keygen -t ed25519 -C "me@my-laptop"
Get-Content $HOME\.ssh\id_ed25519.pub
```

Use a passphrase and the `ssh-agent` service if you like (`Get-Service ssh-agent | Set-Service -StartupType Automatic; Start-Service ssh-agent; ssh-add`).

## 5. Install your public key on the remote

Copy the single line printed by `Get-Content ...id_ed25519.pub` to the remote PC (chat, USB stick, the
RDP clipboard). Which file it goes into depends on whether `bob` is an administrator
(`net localgroup Administrators` lists them).

### 5a. `bob` is an administrator (typical home PC)

Windows OpenSSH ignores `~/.ssh/authorized_keys` for administrators and uses one shared file instead.
In an **elevated** PowerShell on the remote:

```powershell
$key = 'ssh-ed25519 AAAA... me@my-laptop'     # paste your public key line here
$file = 'C:\ProgramData\ssh\administrators_authorized_keys'
Add-Content -Path $file -Value $key -Encoding ascii
# sshd refuses the file unless only Administrators and SYSTEM can access it
icacls $file /inheritance:r /grant "Administrators:F" /grant "SYSTEM:F"
```

On non-English Windows use the SIDs instead of names:
`icacls $file /inheritance:r /grant "*S-1-5-32-544:F" /grant "*S-1-5-18:F"`.

### 5b. `bob` is a standard user

In a normal PowerShell **as bob** on the remote:

```powershell
$key = 'ssh-ed25519 AAAA... me@my-laptop'
New-Item -ItemType Directory -Force "$HOME\.ssh" | Out-Null
Add-Content -Path "$HOME\.ssh\authorized_keys" -Value $key -Encoding ascii
icacls "$HOME\.ssh\authorized_keys" /inheritance:r /grant "${env:USERNAME}:F" /grant "SYSTEM:F"
```

Note: registering the bot task with `-S4U` or `-RunAsSystem` needs an administrator account; a standard
user can only use the default "Interactive" task mode (see `scripts/install-task.ps1`).

### Optional hardening (remote, elevated)

Once key login works, disable password logins in `C:\ProgramData\ssh\sshd_config`:

```
PasswordAuthentication no
```

then `Restart-Service sshd`.

## 6. Optional: Tailscale (recommended when the PC is not on your LAN)

Tailscale gives both machines a private, encrypted network without opening ports on the router.

1. Install on **both** computers: `winget install --id Tailscale.Tailscale -e` (or from tailscale.com)
   and sign in to the same tailnet.
2. In the Tailscale admin console make sure **MagicDNS** is enabled. The remote is then reachable as
   `secretary-pc` or `secretary-pc.<tailnet>.ts.net` (the machine name, lower-cased).
3. On the remote, consider "Disable key expiry" for this machine in the admin console so it never drops off.
4. Use the MagicDNS name as `HostName` in step 7.

Without Tailscale use the LAN IP / hostname, or forward a port on the router (then definitely set
`PasswordAuthentication no`).

## 7. ssh alias (local)

Add to `~/.ssh/config` on your computer (`notepad $HOME\.ssh\config`; save **without** BOM - in
Notepad choose encoding "UTF-8", not "UTF-8 with BOM"):

```
Host secretary-pc
    HostName secretary-pc.example-tailnet.ts.net
    User bob
    IdentityFile ~/.ssh/id_ed25519
    ServerAliveInterval 30
```

- `HostName`: the MagicDNS name, or the LAN IP / hostname without Tailscale.
- `User`: the remote Windows user. For a Microsoft account this is usually the local profile name
  (`whoami` on the remote shows it) or the account e-mail.
- Do not put `#` comments at the end of a line in this file; put them on their own line.

## 8. Test

```powershell
ssh secretary-pc hostname
ssh secretary-pc "whoami; `$PSVersionTable.PSVersion"
```

The first prints the remote computer name; the second should show PowerShell 5.1 (step 2 worked).
Accept the host key fingerprint on the first connection.

## 9. Next steps

1. Bootstrap the app (installs Python/Git, clones, venv, scheduled task):

   ```powershell
   ssh secretary-pc "New-Item -ItemType Directory -Force C:\secretary | Out-Null"
   scp scripts/remote-bootstrap.ps1 scripts/install-task.ps1 secretary-pc:C:/secretary/
   ssh secretary-pc "powershell -NoProfile -ExecutionPolicy Bypass -File C:\secretary\remote-bootstrap.ps1"
   ```

   This clones the public repo over HTTPS. To deploy your own private fork instead, add
   `-RepoUrl git@github.com:<your-account>/tg-secretary.git`: the first run then prints a deploy key
   and stops; add it on GitHub (fork -> Settings -> Deploy keys, **read-only**) and run the command again.
2. Copy your config and start: `.\scripts\deploy.ps1 -RemoteHost secretary-pc -CopyConfig`
3. Check: `.\scripts\status.ps1 -RemoteHost secretary-pc`

## Troubleshooting

| Symptom | Fix |
|---|---|
| `Connection timed out` | sshd not running (`Get-Service sshd`), firewall rule missing, wrong IP, PC asleep, Tailscale down on one side |
| `Permission denied (publickey)` | key in the wrong file (admin vs. standard user, step 5), wrong ACL on `administrators_authorized_keys` (re-run the `icacls` line), wrong `User` in the alias. On the remote, `Get-WinEvent -LogName OpenSSH/Operational -MaxEvents 20` shows the reason |
| `Bad owner or permissions` / config errors locally | `~/.ssh/config` saved with a BOM or wrong ACL; re-save as UTF-8 without BOM |
| `winget` fails over ssh in bootstrap | run `remote-bootstrap.ps1` once from an RDP/console session, or install Python 3.12 and Git manually |
| Scheduled task "Ready" but bot not running | default task mode needs a logged-on user; use `install-task.ps1 -S4U` (or `-RunAsSystem`) from an admin ssh session |
