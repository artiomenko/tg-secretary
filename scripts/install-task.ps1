<#
.SYNOPSIS
    Registers (or replaces) the "SecretaryBot" scheduled task on the machine that runs the bot, then starts it.

.DESCRIPTION
    Runs ON the remote PC (normally called by remote-bootstrap.ps1). The task runs

        <AppDir>\.venv\Scripts\pythonw.exe -m secretary -c <AppDir>\config.toml

    with AppDir as the working directory.

    Triggers:
      * AtStartup          - only registered when the shell is elevated, and only useful for principals that
                             can run without an interactive logon (-RunAsSystem or -S4U).
      * AtLogOn            - fallback for the default "Interactive" principal.
      * Watchdog           - repeats every -WatchdogMinutes. With MultipleInstances=IgnoreNew it does nothing
                             while the bot runs and restarts it if it exited (Task Scheduler's own
                             "restart on failure" only fires when the task fails to *launch*, not when
                             the program exits with an error). The bot also holds a single-instance lock.

    Settings: RestartCount 999, RestartInterval 1 min, no execution time limit, StartWhenAvailable,
    runs on battery, never more than one instance.

    Principal choices (trade-offs):
      * default (Interactive, current user)
            + no password stored, no elevation needed to register
            + bot runs with your user profile (same files/permissions you see over ssh)
            - runs ONLY while that user is logged on (console or RDP session, can be locked).
              For an unattended PC, enable auto-logon (Sysinternals Autologon) or keep a session open.
            - Start-ScheduledTask from an ssh session does nothing visible if nobody is logged on.
      * -S4U (current user, "run whether user is logged on or not", no password)
            + survives reboots without anyone logging in, keeps your user profile
            - needs an elevated shell to register; no access to network shares / credential-protected
              resources (plain internet access to Telegram/LLM endpoints is fine)
      * -RunAsSystem (NT AUTHORITY\SYSTEM)
            + always runs, survives reboots, nothing to log on
            - very powerful account; any bug in the bot runs as SYSTEM. Files it creates in DataDir are
              owned by SYSTEM (you can still read them as an admin). Needs an elevated shell.

.PARAMETER AppDir
    Folder with the git checkout, the .venv and config.toml. Default C:\secretary\app.

.PARAMETER TaskName
    Scheduled task name. Default SecretaryBot.

.PARAMETER Module
    Python module the task runs (`-m <Module>`). Default secretary (the bot); use
    secretary.llm_router with -TaskName SecretaryLLMRouter for the LLM router.

.PARAMETER RunAsSystem
    Run as SYSTEM (see trade-offs above).

.PARAMETER S4U
    Run as the current user whether logged on or not, without storing a password.

.PARAMETER WatchdogMinutes
    Interval of the watchdog trigger. 0 disables it. Default 5.

.PARAMETER NoStart
    Register only; do not start the task (used by bootstrap when config.toml is missing).

.EXAMPLE
    powershell -NoProfile -ExecutionPolicy Bypass -File C:\secretary\app\scripts\install-task.ps1

.EXAMPLE
    # elevated shell: run at boot without anyone logged on
    .\install-task.ps1 -AppDir D:\bots\secretary -S4U

.EXAMPLE
    .\install-task.ps1 -RunAsSystem -NoStart

.EXAMPLE
    # the LLM router ([router] in config.toml), same triggers and restart behaviour as the bot
    .\install-task.ps1 -TaskName SecretaryLLMRouter -Module secretary.llm_router -S4U
#>
[CmdletBinding()]
param(
    [string]$AppDir = 'C:\secretary\app',
    [string]$TaskName = 'SecretaryBot',
    [ValidatePattern('^[A-Za-z_][A-Za-z0-9_.]*$')]
    [string]$Module = 'secretary',
    [switch]$RunAsSystem,
    [switch]$S4U,
    [ValidateRange(0, 1440)]
    [int]$WatchdogMinutes = 5,
    [switch]$NoStart
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

function Test-IsAdmin {
    $id = [Security.Principal.WindowsIdentity]::GetCurrent()
    $p = New-Object Security.Principal.WindowsPrincipal($id)
    return $p.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
}

if ($RunAsSystem -and $S4U) {
    throw 'Use either -RunAsSystem or -S4U, not both.'
}

$AppDir = [IO.Path]::GetFullPath($AppDir)
$pythonw = Join-Path $AppDir '.venv\Scripts\pythonw.exe'
$config = Join-Path $AppDir 'config.toml'

if (-not (Test-Path -LiteralPath $pythonw)) {
    throw "pythonw.exe not found at $pythonw. Run remote-bootstrap.ps1 first (it creates the venv)."
}
if (-not (Test-Path -LiteralPath $config)) {
    Write-Warning "config.toml not found at $config. The task will be registered but the bot will exit until you copy it (deploy.ps1 -CopyConfig)."
}

$isAdmin = Test-IsAdmin
$currentUser = [Security.Principal.WindowsIdentity]::GetCurrent().Name

if (($RunAsSystem -or $S4U) -and -not $isAdmin) {
    throw 'Registering a SYSTEM or S4U task requires an elevated shell (an administrator ssh session is elevated).'
}

# --- action ---------------------------------------------------------------
$argLine = '-m {0} -c "{1}"' -f $Module, $config
$action = New-ScheduledTaskAction -Execute $pythonw -Argument $argLine -WorkingDirectory $AppDir

# --- principal ------------------------------------------------------------
if ($RunAsSystem) {
    $principal = New-ScheduledTaskPrincipal -UserId 'SYSTEM' -LogonType ServiceAccount -RunLevel Highest
    $mode = 'SYSTEM'
}
elseif ($S4U) {
    $principal = New-ScheduledTaskPrincipal -UserId $currentUser -LogonType S4U -RunLevel Limited
    $mode = "S4U ($currentUser, runs whether logged on or not)"
}
else {
    $principal = New-ScheduledTaskPrincipal -UserId $currentUser -LogonType Interactive -RunLevel Limited
    $mode = "Interactive ($currentUser, runs only while logged on)"
}

# --- triggers -------------------------------------------------------------
$triggers = @()
if ($isAdmin) {
    $triggers += New-ScheduledTaskTrigger -AtStartup
}
else {
    Write-Warning 'Not elevated: skipping the AtStartup trigger (AtLogOn and watchdog triggers are still registered).'
}
if ($RunAsSystem) {
    $triggers += New-ScheduledTaskTrigger -AtLogOn
}
else {
    $triggers += New-ScheduledTaskTrigger -AtLogOn -User $currentUser
}
if ($WatchdogMinutes -gt 0) {
    # -Once + RepetitionInterval without RepetitionDuration = repeat indefinitely (Windows 10+).
    $triggers += New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) `
        -RepetitionInterval (New-TimeSpan -Minutes $WatchdogMinutes)
}

# --- settings -------------------------------------------------------------
$settings = New-ScheduledTaskSettingsSet `
    -RestartCount 999 `
    -RestartInterval (New-TimeSpan -Minutes 1) `
    -ExecutionTimeLimit ([TimeSpan]::Zero) `
    -StartWhenAvailable `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -MultipleInstances IgnoreNew

# --- register (replace) ---------------------------------------------------
$existing = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
if ($null -ne $existing) {
    Write-Host "Replacing existing task '$TaskName'"
    if ($existing.State -eq 'Running') {
        Stop-ScheduledTask -TaskName $TaskName
    }
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
}

$task = New-ScheduledTask -Action $action -Principal $principal -Trigger $triggers -Settings $settings `
    -Description "tg-secretary: python -m $Module. Managed by scripts/install-task.ps1."
Register-ScheduledTask -TaskName $TaskName -InputObject $task | Out-Null
Write-Host "Registered task '$TaskName' as $mode"
Write-Host "  $pythonw $argLine"

if ($NoStart) {
    Write-Host 'Not starting (-NoStart).'
    return
}

Start-ScheduledTask -TaskName $TaskName
Start-Sleep -Seconds 3
$t = Get-ScheduledTask -TaskName $TaskName
$info = Get-ScheduledTaskInfo -TaskName $TaskName
Write-Host ("State: {0}  LastRun: {1}  LastResult: 0x{2:X}" -f $t.State, $info.LastRunTime, $info.LastTaskResult)
if (-not $RunAsSystem -and -not $S4U -and $t.State -ne 'Running') {
    Write-Warning 'Interactive tasks only run while the user is logged on. Log on (console/RDP) or re-run with -S4U / -RunAsSystem.'
}
