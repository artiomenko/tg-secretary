<#
.SYNOPSIS
    Deploys the latest pushed commit of a branch to the remote PC and restarts the bot.

.DESCRIPTION
    Runs LOCALLY (in your checkout). The remote pulls from GitHub (public HTTPS, or a read-only deploy key for a fork), so only
    commits you have PUSHED are deployed - the script warns about unpushed or uncommitted local work.

    Steps:
      1. Local checks: `git status -sb` (ahead of upstream / no upstream / dirty tree / other branch).
      2. Optional: scp the local config.toml to <AppDir>\config.toml (-CopyConfig).
      3. On the remote (one ssh call, PowerShell -EncodedCommand, so no quoting problems):
         git fetch, reset the local <Branch> to origin/<Branch> (refused if files were edited), stop the SecretaryBot task (and any
         leftover bot process), pip install -r requirements.txt (unless -SkipPip), start the task,
         print task state and the last 20 log lines.

    Requires the one-time setup from scripts/ssh-setup.md and a remote bootstrapped with
    scripts/remote-bootstrap.ps1.

.PARAMETER RemoteHost
    ssh host or alias from ~/.ssh/config (e.g. secretary-pc). Required.

.PARAMETER AppDir
    App folder on the remote. Default C:\secretary\app.

.PARAMETER DataDir
    Data folder on the remote (only used to show the log tail). Default C:\secretary\data.

.PARAMETER Branch
    Branch to deploy. Default main.

.PARAMETER SkipPip
    Do not run pip install (faster when requirements.txt did not change).

.PARAMETER CopyConfig
    Copy the local config.toml (see -ConfigPath) to the remote AppDir before restarting.

.PARAMETER ConfigPath
    Local config file used with -CopyConfig. Default: config.toml in the repo root.

.PARAMETER TaskName
    Scheduled task name. Default SecretaryBot.

.PARAMETER RouterTaskName
    Scheduled task of the LLM router (secretary.llm_router). If it exists on the remote it is
    stopped and restarted with the bot (started first). Default SecretaryLLMRouter.

.PARAMETER RouterHealthUrl
    Router /health URL on the remote, checked after starting it. Default http://127.0.0.1:47900/health.

.EXAMPLE
    .\scripts\deploy.ps1 -RemoteHost secretary-pc

.EXAMPLE
    .\scripts\deploy.ps1 -RemoteHost secretary-pc -CopyConfig -SkipPip

.EXAMPLE
    .\scripts\deploy.ps1 -RemoteHost secretary-pc -Branch dev -AppDir D:\bots\secretary\app
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [string]$RemoteHost,
    [string]$AppDir = 'C:\secretary\app',
    [string]$DataDir = 'C:\secretary\data',
    [string]$Branch = 'main',
    [switch]$SkipPip,
    [switch]$CopyConfig,
    [string]$ConfigPath = '',
    [string]$TaskName = 'SecretaryBot',
    [string]$RouterTaskName = 'SecretaryLLMRouter',
    [string]$RouterHealthUrl = 'http://127.0.0.1:47900/health'
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

function ConvertTo-PSLiteral([string]$Value) {
    return "'" + $Value.Replace("'", "''") + "'"
}

# Runs a PowerShell script on the remote via ssh + -EncodedCommand (base64 UTF-16LE).
function Invoke-Remote {
    param([string]$HostName, [string]$Script, [switch]$Tty)
    $prelude = "`$ErrorActionPreference='Continue';`$ProgressPreference='SilentlyContinue';try{[Console]::OutputEncoding=[Text.Encoding]::UTF8}catch{}`n"
    # gzip + base64 the script and wrap it in a tiny decoder, then -EncodedCommand (base64 UTF-16LE) that.
    # Keeps the ssh command line well below the 8191-char cmd.exe limit.
    $bytes = [Text.Encoding]::UTF8.GetBytes($prelude + $Script)
    $ms = New-Object IO.MemoryStream
    $gz = New-Object IO.Compression.GZipStream($ms, [IO.Compression.CompressionMode]::Compress)
    $gz.Write($bytes, 0, $bytes.Length)
    $gz.Close()
    $packed = [Convert]::ToBase64String($ms.ToArray())
    $decoder = "`$r=New-Object IO.StreamReader((New-Object IO.Compression.GZipStream((New-Object IO.MemoryStream(,[Convert]::FromBase64String('$packed'))),[IO.Compression.CompressionMode]::Decompress)),[Text.Encoding]::UTF8);`$c=`$r.ReadToEnd();`$r.Close();& ([ScriptBlock]::Create(`$c));exit `$LASTEXITCODE"
    $encoded = [Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes($decoder))
    $sshArgs = @()
    if ($Tty) { $sshArgs += '-t' }
    $sshArgs += $HostName
    $sshArgs += "powershell -NoProfile -NonInteractive -ExecutionPolicy Bypass -EncodedCommand $encoded"
    $old = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try { & ssh @sshArgs } finally { $ErrorActionPreference = $old }
    if ($LASTEXITCODE -ne 0) { throw "Remote command on '$HostName' failed (exit code $LASTEXITCODE)." }
}

function Get-NativeOutput([string]$Exe, [string[]]$ArgList) {
    $old = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try { $out = & $Exe @ArgList 2>$null } finally { $ErrorActionPreference = $old }
    return @($out)
}

$repoRoot = Split-Path -Parent $PSScriptRoot
$oldEncoding = [Console]::OutputEncoding
try {
    try { [Console]::OutputEncoding = [Text.Encoding]::UTF8 } catch { }

    # ------------------------------------------------------------ 1. local checks
    Write-Host '==> Local repository' -ForegroundColor Cyan
    $status = @(Get-NativeOutput 'git' @('-C', $repoRoot, 'status', '-sb'))
    if ($status.Count -eq 0) {
        Write-Warning "Could not run 'git status' in $repoRoot; skipping local checks."
    }
    else {
        $head = [string]$status[0]
        Write-Host "    $head"
        if ($head -match '\[ahead (\d+)') {
            Write-Warning "$($Matches[1]) local commit(s) are NOT pushed. The remote deploys from GitHub; run 'git push' first."
        }
        if ($head -notmatch '\.\.\.') {
            Write-Warning 'Current branch has no upstream; nothing of it can be deployed until it is pushed.'
        }
        if ($head -match '^## (?:No commits yet on )?([^ .]+)' -and $Matches[1] -ne $Branch) {
            Write-Warning "You are on '$($Matches[1])' locally but deploying '$Branch'."
        }
        if ($status.Count -gt 1) {
            Write-Warning "$($status.Count - 1) uncommitted change(s) locally; they will not be deployed."
        }
    }

    # ------------------------------------------------------------ 2. config
    if ($CopyConfig) {
        if (-not $ConfigPath) { $ConfigPath = Join-Path $repoRoot 'config.toml' }
        if (-not (Test-Path -LiteralPath $ConfigPath)) { throw "Config file not found: $ConfigPath" }
        $dest = '{0}:{1}/config.toml' -f $RemoteHost, ($AppDir -replace '\\', '/')
        Write-Host "==> Copying $ConfigPath -> $dest" -ForegroundColor Cyan
        $old = $ErrorActionPreference
        $ErrorActionPreference = 'Continue'
        try { & scp -q $ConfigPath $dest } finally { $ErrorActionPreference = $old }
        if ($LASTEXITCODE -ne 0) { throw "scp failed (exit code $LASTEXITCODE). Does $AppDir exist on the remote?" }
    }

    # ------------------------------------------------------------ 3. remote
    $skipPipLiteral = '$false'
    if ($SkipPip) { $skipPipLiteral = '$true' }
    $vars = "`$AppDir=$(ConvertTo-PSLiteral $AppDir);`$DataDir=$(ConvertTo-PSLiteral $DataDir);`$Branch=$(ConvertTo-PSLiteral $Branch);`$TaskName=$(ConvertTo-PSLiteral $TaskName);`$RouterTask=$(ConvertTo-PSLiteral $RouterTaskName);`$RouterHealth=$(ConvertTo-PSLiteral $RouterHealthUrl);`$SkipPip=$skipPipLiteral`n"
    $remote = $vars + @'
function Fail($m){Write-Host "ERROR: $m" -ForegroundColor Red;exit 1}
function Step($m){Write-Host "==> [$env:COMPUTERNAME] $m" -ForegroundColor Cyan}
if(-not(Test-Path -LiteralPath (Join-Path $AppDir '.git'))){Fail "$AppDir is not a git checkout; run scripts\remote-bootstrap.ps1 on the remote first"}
Set-Location -LiteralPath $AppDir
Step "git pull $Branch"
git fetch -q --prune origin;if($LASTEXITCODE){Fail 'git fetch failed (network / repo URL / deploy key?)'}
if(@(git status --porcelain --untracked-files=no).Count -gt 0){Fail "files in $AppDir were changed on the remote; undo them (git -C $AppDir checkout -- .) and deploy again"}
# the remote checkout has no commits of its own: make the branch exactly origin's (works after history rewrites too)
git checkout -q -B $Branch --track "origin/$Branch";if($LASTEXITCODE){Fail "git checkout origin/$Branch failed"}
Write-Host ("    " + (git log -1 --format='%h %s (%cr)'))
$t=Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
if(-not $t){Fail "Scheduled task '$TaskName' not found; run scripts\install-task.ps1 on the remote"}
$rt=Get-ScheduledTask -TaskName $RouterTask -ErrorAction SilentlyContinue
Step 'stopping bot'
Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
if($rt){Stop-ScheduledTask -TaskName $RouterTask -ErrorAction SilentlyContinue}
$cfgPat='*'+[Management.Automation.WildcardPattern]::Escape((Join-Path $AppDir 'config.toml'))+'*'
function BotProcs{@(Get-CimInstance Win32_Process -Filter "Name='python.exe' or Name='pythonw.exe'"|Where-Object{$_.CommandLine -and $_.CommandLine -like '*-m secretary*' -and $_.CommandLine -like $cfgPat})}
foreach($p in BotProcs){Stop-Process -Id $p.ProcessId -Force -ErrorAction SilentlyContinue}
for($i=0;$i -lt 20 -and (BotProcs).Count -gt 0;$i++){Start-Sleep -Milliseconds 500}
if((BotProcs).Count -gt 0){Write-Warning 'bot process still running (owned by another user? needs elevation)'}
if(-not $SkipPip){
 Step 'pip install -r requirements.txt'
 & (Join-Path $AppDir '.venv\Scripts\python.exe') -m pip install -q --disable-pip-version-check -r requirements.txt
 if($LASTEXITCODE){Fail 'pip install failed (bot left stopped)'}
}
if(-not(Test-Path -LiteralPath (Join-Path $AppDir 'config.toml'))){Write-Warning 'config.toml missing on the remote: run deploy.ps1 -CopyConfig'}
if($rt){
 Step "starting LLM router ($RouterTask)"
 Start-ScheduledTask -TaskName $RouterTask
 for($i=0;$i -lt 20;$i++){try{$h=Invoke-RestMethod -Uri $RouterHealth -TimeoutSec 2;break}catch{Start-Sleep -Milliseconds 500}}
 if($h){Write-Host ("    active upstream: {0}" -f $h.active)}else{Write-Warning "router did not answer $RouterHealth"}
}
Step 'starting bot'
Start-ScheduledTask -TaskName $TaskName
Start-Sleep -Seconds 6
$t=Get-ScheduledTask -TaskName $TaskName;$i=Get-ScheduledTaskInfo -TaskName $TaskName
Write-Host ("    State: {0}  LastRun: {1}  LastResult: 0x{2:X}  Principal: {3} ({4})" -f $t.State,$i.LastRunTime,$i.LastTaskResult,$t.Principal.UserId,$t.Principal.LogonType)
if($t.State -ne 'Running'){Write-Warning 'Task is not running. Interactive tasks need a logged-on user; see install-task.ps1 -S4U / -RunAsSystem.'}
$log=Join-Path $DataDir 'logs\secretary.log'
Step "last 20 lines of $log"
if(Test-Path -LiteralPath $log){Get-Content -LiteralPath $log -Tail 20 -Encoding UTF8}else{Write-Host '    (no log yet)'}
exit 0
'@
    Invoke-Remote -HostName $RemoteHost -Script $remote
    Write-Host 'Deploy finished.' -ForegroundColor Green
}
finally {
    try { [Console]::OutputEncoding = $oldEncoding } catch { }
}
