<#
.SYNOPSIS
    One-shot, idempotent setup of the secretary bot on the remote Windows PC.

.DESCRIPTION
    Runs ON the remote PC (over ssh or in a local PowerShell window). Safe to re-run at any time.

      1. Installs Python 3.12 and Git with winget if they are missing.
      2. Only for an SSH RepoUrl (git@github.com:... - e.g. your own private fork): ensures an ed25519
         deploy key exists at ~/.ssh/secretary_deploy and that ~/.ssh/config uses it for github.com.
         The public HTTPS URL needs no key and skips this step.
      3. Checks that the repository is reachable (git ls-remote). For an SSH URL that is not reachable
         yet, prints the public key with instructions (add it as a read-only Deploy key on GitHub) and
         stops. Re-run afterwards.
      4. Clones the repo into AppDir (works even if config.toml was already copied there) or fetches,
         then checks out the requested version: by default the LATEST RELEASE (highest v* tag), so
         users only ever get released versions. -Version main follows the development branch instead.
      5. Stops a running bot, creates AppDir\.venv and installs requirements.txt.
      6. Creates DataDir and checks config.toml against the new version (python -m secretary --check).
         If an UPDATE does not accept the existing config.toml, it is rolled back: the previous
         version is checked out again and restarted, and the script exits with code 1.
      7. Scheduled task: on a first install, calls install-task.ps1 to register "SecretaryBot".
         On an update the existing task is KEPT as it is (same mode: Interactive / S4U / SYSTEM) and
         only restarted. -S4U, -RunAsSystem or -ReinstallTask re-register it.

    Updating = running this script again. The copy inside the app is always the newest:

        powershell -NoProfile -ExecutionPolicy Bypass -File C:\secretary\app\scripts\remote-bootstrap.ps1

    Getting the script onto a fresh PC (from the local repo checkout):

        ssh secretary-pc "mkdir C:\secretary -Force"
        scp scripts/remote-bootstrap.ps1 scripts/install-task.ps1 secretary-pc:C:/secretary/
        ssh secretary-pc "powershell -NoProfile -ExecutionPolicy Bypass -File C:\secretary\remote-bootstrap.ps1"

.PARAMETER AppDir
    Checkout folder. Default C:\secretary\app.

.PARAMETER DataDir
    Runtime data folder (must match [paths] data_dir in config.toml). Default C:\secretary\data.

.PARAMETER RepoUrl
    Repository to deploy. Default: the public repo https://github.com/artiomenko/tg-secretary.git
    (no key needed). For your own private fork pass its SSH URL, e.g.
    git@github.com:<your-account>/tg-secretary.git; a read-only deploy key is then set up.

.PARAMETER Version
    What to install: "latest" (default) = the newest published release (highest v* tag; falls back to
    the development branch while no release exists), a release tag such as "v0.2.0" (also to go
    back to an older release), or "main" = the newest development code on -Branch (for testers).

.PARAMETER Branch
    Branch followed by -Version main. Default main.

.PARAMETER RunAsSystem
    Passed to install-task.ps1 (run the bot as SYSTEM).

.PARAMETER S4U
    Passed to install-task.ps1 (run as current user whether logged on or not).

.PARAMETER SkipTask
    Do not register or re-register the scheduled task (an existing task is still restarted).

.PARAMETER ReinstallTask
    Re-register an existing task (e.g. after install-task.ps1 changed), keeping its current mode
    unless -S4U or -RunAsSystem is given.

.EXAMPLE
    .\remote-bootstrap.ps1
    First install, or update to the latest release.

.EXAMPLE
    .\remote-bootstrap.ps1 -Version v0.1.0
    Go back to (or stay on) a specific release.

.EXAMPLE
    .\remote-bootstrap.ps1 -S4U

.EXAMPLE
    .\remote-bootstrap.ps1 -RepoUrl git@github.com:alice/tg-secretary.git -Version main -Branch dev -S4U
#>
[CmdletBinding()]
param(
    [string]$AppDir = 'C:\secretary\app',
    [string]$DataDir = 'C:\secretary\data',
    [string]$RepoUrl = 'https://github.com/artiomenko/tg-secretary.git',
    [string]$Version = 'latest',
    [string]$Branch = 'main',
    [switch]$RunAsSystem,
    [switch]$S4U,
    [switch]$SkipTask,
    [switch]$ReinstallTask
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
try { [Console]::OutputEncoding = [Text.Encoding]::UTF8 } catch { }

function Write-Step([string]$Text) {
    Write-Host ''
    Write-Host "==> $Text" -ForegroundColor Cyan
}

# Runs a native command without letting stderr output turn into terminating errors (PS 5.1 quirk).
# Output is echoed to the host; returns the exit code.
function Invoke-Native {
    param([string]$Exe, [string[]]$ArgList, [switch]$Quiet)
    $old = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        if ($Quiet) {
            & $Exe @ArgList 2>&1 | Out-Null
        }
        else {
            & $Exe @ArgList 2>&1 | ForEach-Object { Write-Host "    $_" }
        }
        return $LASTEXITCODE
    }
    finally {
        $ErrorActionPreference = $old
    }
}

function Assert-Native {
    param([string]$Exe, [string[]]$ArgList)
    $code = Invoke-Native -Exe $Exe -ArgList $ArgList
    if ($code -ne 0) {
        throw "'$Exe $($ArgList -join ' ')' failed with exit code $code"
    }
}

function Update-PathFromRegistry {
    $machine = [Environment]::GetEnvironmentVariable('Path', 'Machine')
    $user = [Environment]::GetEnvironmentVariable('Path', 'User')
    $env:Path = (@($machine, $user) | Where-Object { $_ }) -join ';'
}

# Returns @(exe, prefixArgs) for a Python >= 3.11 that is not the Microsoft Store stub, or $null.
function Find-Python {
    $candidates = @()
    if (Get-Command py -ErrorAction SilentlyContinue) {
        $candidates += , @('py', @('-3.12'))
        $candidates += , @('py', @('-3.13'))
        $candidates += , @('py', @('-3.11'))
        $candidates += , @('py', @('-3'))
    }
    foreach ($cmd in @(Get-Command python -All -ErrorAction SilentlyContinue)) {
        if ($cmd.Source -notlike '*WindowsApps*') {
            $candidates += , @($cmd.Source, @())
        }
    }
    foreach ($localRoot in @("$env:LOCALAPPDATA\Programs\Python", "$env:ProgramFiles")) {
        foreach ($dir in @(Get-ChildItem -LiteralPath $localRoot -Directory -Filter 'Python3*' -ErrorAction SilentlyContinue)) {
            $exe = Join-Path $dir.FullName 'python.exe'
            if (Test-Path -LiteralPath $exe) { $candidates += , @($exe, @()) }
        }
    }
    foreach ($c in $candidates) {
        $exe = $c[0]
        $pre = [string[]]$c[1]
        $old = $ErrorActionPreference
        $ErrorActionPreference = 'Continue'
        try {
            $out = & $exe @pre -c 'import sys; print(1 if sys.version_info >= (3, 11) else 0)' 2>$null
            $ok = ($LASTEXITCODE -eq 0) -and ("$out".Trim() -eq '1')
        }
        catch { $ok = $false }
        finally { $ErrorActionPreference = $old }
        if ($ok) { return , @($exe, $pre) }
    }
    return $null
}

function Install-WithWinget([string]$Id) {
    if (-not (Get-Command winget -ErrorAction SilentlyContinue)) {
        throw "winget is not available. Install '$Id' manually (or install 'App Installer' from the Microsoft Store), then re-run."
    }
    Write-Host "    winget install $Id"
    $code = Invoke-Native -Exe 'winget' -ArgList @('install', '--id', $Id, '-e', '--silent',
        '--accept-source-agreements', '--accept-package-agreements')
    # 0 = installed; -1978335189 (0x8A15002B) = already installed / no upgrade available
    if ($code -ne 0 -and $code -ne -1978335189) {
        throw "winget install $Id failed with exit code $code. If winget does not work over ssh, run this script once in an RDP/console session."
    }
    Update-PathFromRegistry
}

$AppDir = [IO.Path]::GetFullPath($AppDir)
$DataDir = [IO.Path]::GetFullPath($DataDir)

# ---------------------------------------------------------------- 1. tools
Write-Step 'Checking Python and Git'
$py = Find-Python
if ($null -eq $py) {
    Install-WithWinget 'Python.Python.3.12'
    $py = Find-Python
    if ($null -eq $py) { throw 'Python 3.12 was installed but cannot be found. Open a new ssh session and re-run.' }
}
$pyExe = [string]$py[0]
$pyPre = [string[]]$py[1]
Write-Host "    Python: $pyExe $($pyPre -join ' ')"

if (-not (Get-Command git -ErrorAction SilentlyContinue)) {
    Install-WithWinget 'Git.Git'
    if (-not (Get-Command git -ErrorAction SilentlyContinue)) {
        $gitCmd = Join-Path $env:ProgramFiles 'Git\cmd'
        if (Test-Path -LiteralPath (Join-Path $gitCmd 'git.exe')) { $env:Path = "$env:Path;$gitCmd" }
    }
    if (-not (Get-Command git -ErrorAction SilentlyContinue)) { throw 'Git was installed but cannot be found. Open a new ssh session and re-run.' }
}
Write-Host "    Git:    $((Get-Command git).Source)"

# ---------------------------------------------------------------- 2. deploy key (SSH URLs only)
$useSsh = $RepoUrl -match '^(git@|ssh://)'
if (-not $useSsh) {
    Write-Step 'GitHub deploy key'
    Write-Host "    Not needed for $RepoUrl"
}
else {
Write-Step 'Checking GitHub deploy key'
$sshDir = Join-Path $HOME '.ssh'
$keyPath = Join-Path $sshDir 'secretary_deploy'
if (-not (Test-Path -LiteralPath $sshDir)) { New-Item -ItemType Directory -Path $sshDir | Out-Null }
if (-not (Test-Path -LiteralPath $keyPath)) {
    $sshKeygen = (Get-Command ssh-keygen -ErrorAction SilentlyContinue)
    if ($null -eq $sshKeygen) {
        $gitKeygen = Join-Path $env:ProgramFiles 'Git\usr\bin\ssh-keygen.exe'
        if (Test-Path -LiteralPath $gitKeygen) { $sshKeygen = $gitKeygen } else { throw 'ssh-keygen not found (install the OpenSSH client).' }
    }
    else { $sshKeygen = $sshKeygen.Source }
    # '""' = empty passphrase in Windows PowerShell 5.1 native argument passing
    Assert-Native -Exe $sshKeygen -ArgList @('-q', '-t', 'ed25519', '-N', '""', '-C', "secretary-deploy@$env:COMPUTERNAME", '-f', $keyPath)
    Write-Host "    Created $keyPath"
}
else {
    Write-Host "    Key exists: $keyPath"
}

$sshConfig = Join-Path $sshDir 'config'
$marker = '# secretary-bot deploy key'
$cfgText = ''
if (Test-Path -LiteralPath $sshConfig) { $cfgText = [IO.File]::ReadAllText($sshConfig) }
if ($cfgText -notmatch [regex]::Escape($marker)) {
    if ($cfgText -match '(?im)^\s*Host\s+.*\bgithub\.com\b') {
        Write-Warning "$sshConfig already has a 'Host github.com' entry; appending the deploy key block (IdentityFile entries accumulate)."
    }
    $block = @(
        '',
        $marker,
        'Host github.com',
        '    HostName github.com',
        '    User git',
        '    IdentityFile ~/.ssh/secretary_deploy',
        '    IdentitiesOnly yes',
        '    StrictHostKeyChecking accept-new',
        ''
    ) -join "`n"
    # ssh config must not have a BOM
    [IO.File]::AppendAllText($sshConfig, $block, (New-Object Text.UTF8Encoding($false)))
    Write-Host "    Added github.com entry to $sshConfig"
}
else {
    Write-Host "    $sshConfig already configured"
}
}

# ---------------------------------------------------------------- 3. reachability
Write-Step "Checking access to $RepoUrl"
if ($RepoUrl -match 'OWNER/') {
    throw 'Pass -RepoUrl https://github.com/artiomenko/tg-secretary.git or the SSH URL of your fork'
}
$code = Invoke-Native -Exe 'git' -ArgList @('ls-remote', '--heads', $RepoUrl, $Branch) -Quiet
if ($code -ne 0 -and -not $useSsh) {
    throw "Cannot reach $RepoUrl (branch $Branch). Check the URL and the network."
}
if ($code -ne 0) {
    Write-Host ''
    Write-Host 'The repository is not reachable with the deploy key yet.' -ForegroundColor Yellow
    Write-Host 'Add this public key on GitHub: repo -> Settings -> Deploy keys -> Add deploy key'
    Write-Host '(title e.g. "secretary-pc", leave "Allow write access" UNCHECKED):'
    Write-Host ''
    Write-Host ([IO.File]::ReadAllText("$keyPath.pub").Trim()) -ForegroundColor Green
    Write-Host ''
    Write-Host 'Then re-run this script with the same arguments.'
    exit 2
}
Write-Host '    OK'

# ---------------------------------------------------------------- helpers for 4-7
$TaskName = 'SecretaryBot'
$RouterTaskName = 'SecretaryLLMRouter'

# Output lines of a git command in AppDir, $null on failure.
function Get-GitLines([string[]]$ArgList) {
    $old = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        $out = @(& git -C $AppDir @ArgList 2>$null)
        if ($LASTEXITCODE -ne 0) { return $null }
        return , $out
    }
    finally { $ErrorActionPreference = $old }
}
function Get-GitText([string[]]$ArgList) {
    $lines = Get-GitLines $ArgList
    if ($null -eq $lines) { return $null }
    return (($lines -join "`n").Trim())
}

# Web page of the repository (for release-notes links), or $null for non-GitHub URLs.
$repoWeb = $null
if ($RepoUrl -match 'github\.com[:/]+([^/]+/[^/]+?)(\.git)?/?$') { $repoWeb = "https://github.com/$($Matches[1])" }

function Get-BotProcesses {
    $cfgPat = '*' + [Management.Automation.WildcardPattern]::Escape((Join-Path $AppDir 'config.toml')) + '*'
    @(Get-CimInstance Win32_Process -Filter "Name='python.exe' or Name='pythonw.exe'" -ErrorAction SilentlyContinue |
        Where-Object { $_.CommandLine -and $_.CommandLine -like '*-m secretary*' -and $_.CommandLine -like $cfgPat })
}

function Get-TaskMode($Task) {
    if ($Task.Principal.LogonType -eq 'S4U') { return 'S4U' }
    if ($Task.Principal.LogonType -eq 'ServiceAccount' -or "$($Task.Principal.UserId)" -match 'SYSTEM') { return 'SYSTEM' }
    return 'Interactive'
}

# Stop the bot (and the LLM router) before files in the venv are replaced.
function Stop-Bot {
    foreach ($n in @($TaskName, $RouterTaskName)) {
        $t = Get-ScheduledTask -TaskName $n -ErrorAction SilentlyContinue
        if ($null -ne $t -and $t.State -eq 'Running') {
            Write-Host "    stopping task $n"
            Stop-ScheduledTask -TaskName $n -ErrorAction SilentlyContinue
        }
    }
    foreach ($p in Get-BotProcesses) { Stop-Process -Id $p.ProcessId -Force -ErrorAction SilentlyContinue }
    for ($i = 0; $i -lt 20 -and @(Get-BotProcesses).Count -gt 0; $i++) { Start-Sleep -Milliseconds 500 }
    if (@(Get-BotProcesses).Count -gt 0) {
        Write-Warning 'The bot is still running (started in another window or by another user?). Close it if the next step fails.'
    }
}

# Start the existing tasks again (the router first: the bot uses it).
function Start-Bot {
    $rt = Get-ScheduledTask -TaskName $RouterTaskName -ErrorAction SilentlyContinue
    if ($null -ne $rt) { Start-ScheduledTask -TaskName $RouterTaskName; Start-Sleep -Seconds 2 }
    Start-ScheduledTask -TaskName $TaskName
    Start-Sleep -Seconds 4
    $t = Get-ScheduledTask -TaskName $TaskName
    $info = Get-ScheduledTaskInfo -TaskName $TaskName
    Write-Host ("    State: {0}  LastResult: 0x{1:X}  Mode: {2}" -f $t.State, $info.LastTaskResult, (Get-TaskMode $t))
    if ($t.State -ne 'Running' -and (Get-TaskMode $t) -eq 'Interactive') {
        Write-Warning 'Interactive tasks only run while you are logged on to Windows.'
    }
}

function Install-Requirements {
    Assert-Native -Exe $venvPy -ArgList @('-m', 'pip', 'install', '-q', '--disable-pip-version-check', '--upgrade', 'pip')
    Assert-Native -Exe $venvPy -ArgList @('-m', 'pip', 'install', '-q', '--disable-pip-version-check', '-r', (Join-Path $AppDir 'requirements.txt'))
}

# ---------------------------------------------------------------- 4. clone / update
Write-Step "Getting version '$Version' into $AppDir"
if (-not (Test-Path -LiteralPath $AppDir)) { New-Item -ItemType Directory -Path $AppDir | Out-Null }
$fresh = -not (Test-Path -LiteralPath (Join-Path $AppDir '.git'))
$prevHead = $null
$prevName = $null
if ($fresh) {
    # init + fetch instead of clone so a pre-copied config.toml in AppDir does not block the checkout
    Assert-Native -Exe 'git' -ArgList @('-C', $AppDir, 'init', '-q')
    Assert-Native -Exe 'git' -ArgList @('-C', $AppDir, 'remote', 'add', 'origin', $RepoUrl)
}
else {
    $currentUrl = Get-GitText @('remote', 'get-url', 'origin')
    if ("$currentUrl" -ne $RepoUrl) {
        Assert-Native -Exe 'git' -ArgList @('-C', $AppDir, 'remote', 'set-url', 'origin', $RepoUrl)
    }
    $prevHead = Get-GitText @('rev-parse', '-q', '--verify', 'HEAD')
    if ($prevHead) { $prevName = Get-GitText @('describe', '--tags', '--always', 'HEAD') }
}
Assert-Native -Exe 'git' -ArgList @('-C', $AppDir, 'fetch', '-q', '--prune', '--tags', '--force', 'origin')

$target = $null
if ($Version -eq 'latest') {
    $tags = Get-GitLines @('tag', '-l', 'v*', '--sort=-v:refname')
    if ($null -ne $tags -and $tags.Count -gt 0) { $target = [string]$tags[0] }
    else { Write-Warning "No release has been published yet; installing the newest development version ($Branch)." }
}
elseif ($Version -ne 'main') {
    if (-not (Get-GitText @('rev-parse', '-q', '--verify', "refs/tags/$Version"))) {
        $known = Get-GitLines @('tag', '-l', 'v*', '--sort=-v:refname')
        throw "Version '$Version' not found. Available: $(@($known) -join ', ') (or 'latest' / 'main')."
    }
    $target = $Version
}

if (-not $fresh) {
    $dirty = Get-GitLines @('status', '--porcelain', '--untracked-files=no')
    if ($null -ne $dirty -and $dirty.Count -gt 0) {
        throw "Files of the app in $AppDir were changed by hand ($($dirty.Count) file(s)); updating would overwrite them. Undo the changes (git -C $AppDir checkout -- .) and run again."
    }
}
if ($null -ne $target) {
    Assert-Native -Exe 'git' -ArgList @('-C', $AppDir, 'checkout', '-q', '--detach', "refs/tags/$target")
}
else {
    # The app folder never has commits of its own: make the local branch exactly the remote one.
    # (A plain fast-forward would fail when the remote history was replaced, e.g. after moving
    # from a private repo to the public one.)
    Assert-Native -Exe 'git' -ArgList @('-C', $AppDir, 'checkout', '-q', '-B', $Branch, '--track', "origin/$Branch")
}
$newHead = Get-GitText @('rev-parse', 'HEAD')
$newName = Get-GitText @('describe', '--tags', '--always', 'HEAD')
$updated = ($null -ne $prevHead) -and ($prevHead -ne $newHead)
if ($null -eq $prevHead) { Write-Host "    Installed $newName" -ForegroundColor Green }
elseif ($updated) { Write-Host "    Updated $prevName -> $newName" -ForegroundColor Green }
else { Write-Host "    Already up to date: $newName" }
Assert-Native -Exe 'git' -ArgList @('-C', $AppDir, 'log', '-1', '--format=%h %s (%cr)')

# ---------------------------------------------------------------- 5. venv
Write-Step 'Python virtual environment'
$venvPy = Join-Path $AppDir '.venv\Scripts\python.exe'
if (-not $fresh) { Stop-Bot }
if (-not (Test-Path -LiteralPath $venvPy)) {
    Assert-Native -Exe $pyExe -ArgList ($pyPre + @('-m', 'venv', (Join-Path $AppDir '.venv')))
}
Install-Requirements
$fts = Invoke-Native -Exe $venvPy -ArgList @('-c', "import sqlite3; sqlite3.connect(':memory:').execute('create virtual table t using fts5(x)')") -Quiet
if ($fts -ne 0) {
    Write-Warning 'This Python build has no SQLite FTS5, so KB search (/find, Q&A) is degraded. Use the python.org build of Python 3.12 (winget Python.Python.3.12).'
}
else {
    Write-Host '    venv OK (SQLite FTS5 available)'
}

# ---------------------------------------------------------------- 6. data + config
Write-Step 'Data folder and config'
if (-not (Test-Path -LiteralPath $DataDir)) {
    New-Item -ItemType Directory -Path $DataDir | Out-Null
    Write-Host "    Created $DataDir"
}
else {
    Write-Host "    $DataDir exists"
}
$configPath = Join-Path $AppDir 'config.toml'
$haveConfig = Test-Path -LiteralPath $configPath
$configOk = $haveConfig
if (-not $haveConfig) {
    Write-Warning "config.toml is missing in $AppDir. Create it on this PC from the template:"
    Write-Host ("        Copy-Item {0}\config.example.toml {0}\config.toml; notepad {0}\config.toml" -f $AppDir)
    Write-Host '    or, when you manage this PC from another computer, run there:'
    Write-Host '        .\scripts\deploy.ps1 -RemoteHost <host> -CopyConfig'
    Write-Host ("    and make sure [paths] data_dir = ""{0}"" in it." -f ($DataDir -replace '\\', '/'))
}
else {
    # versions from before the --check flag cannot check their config: skip instead of failing
    Push-Location -LiteralPath $AppDir
    try {
        $old = $ErrorActionPreference; $ErrorActionPreference = 'Continue'
        $help = (& $venvPy -m secretary --help 2>&1) -join "`n"
        $ErrorActionPreference = $old
        if ($help -match '--check') {
            $check = Invoke-Native -Exe $venvPy -ArgList @('-m', 'secretary', '-c', $configPath, '--check')
            $configOk = ($check -eq 0)
        }
    }
    finally { Pop-Location }

    if (-not $configOk) {
        $notes = Join-Path $AppDir 'CHANGELOG.md'
        if ($repoWeb -and $newName -match '^v\d') { $notes = "$repoWeb/releases/tag/$newName" }
        if ($updated) {
            Write-Host ''
            Write-Host "Version $newName does not accept your config.toml (problems listed above)." -ForegroundColor Red
            Write-Host "What to change: $notes" -ForegroundColor Red
            Write-Step "Rolling back to $prevName"
            Assert-Native -Exe 'git' -ArgList @('-C', $AppDir, 'checkout', '-q', '--detach', $prevHead)
            Install-Requirements
            if (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue) { Start-Bot }
            Write-Host ''
            Write-Host "Update NOT applied: the secretary keeps running $prevName." -ForegroundColor Yellow
            Write-Host 'Change config.toml as described in the release notes, then run this script again.'
            exit 1
        }
        Write-Warning "config.toml has problems (listed above); the bot will not start until you fix them. Notes: $notes"
    }
}

# ---------------------------------------------------------------- 7. scheduled task
Write-Step 'Scheduled task'
$existing = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
$register = (-not $SkipTask) -and (($null -eq $existing) -or $S4U -or $RunAsSystem -or $ReinstallTask)
if ($register) {
    $installTask = Join-Path $AppDir 'scripts\install-task.ps1'
    if (-not (Test-Path -LiteralPath $installTask)) { $installTask = Join-Path $PSScriptRoot 'install-task.ps1' }
    $taskArgs = @{ AppDir = $AppDir }
    $useSystem = [bool]$RunAsSystem
    $useS4U = [bool]$S4U
    if ($null -ne $existing -and -not $useSystem -and -not $useS4U) {
        # -ReinstallTask alone: keep the mode the task has now
        $mode = Get-TaskMode $existing
        $useSystem = ($mode -eq 'SYSTEM')
        $useS4U = ($mode -eq 'S4U')
        Write-Host "    keeping mode $mode"
    }
    if ($useSystem) { $taskArgs['RunAsSystem'] = $true }
    if ($useS4U) { $taskArgs['S4U'] = $true }
    if (-not $configOk) { $taskArgs['NoStart'] = $true }
    & $installTask @taskArgs
}
elseif ($null -ne $existing) {
    Write-Host "    Keeping task '$TaskName' as it is (mode $(Get-TaskMode $existing))."
    if ($configOk) { Start-Bot } else { Write-Host '    Not starting it until config.toml is fixed.' }
}
else {
    Write-Host 'Skipping scheduled task (-SkipTask).'
}

Write-Host ''
Write-Host "Bootstrap finished: $newName" -ForegroundColor Green
