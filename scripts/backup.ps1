<#
.SYNOPSIS
    Zips the bot's data folder (without logs) into a dated archive and keeps the newest N archives.

.DESCRIPTION
    Runs ON the remote PC. Safe to run while the bot and the KB agent are running:
      * state\bot.db is copied with SQLite's online backup API (via the app's venv python) so the copy is
        consistent; if that is not possible it falls back to a plain copy and warns.
      * other files are read with shared access, so files open in the bot/agent do not block the backup.
      * logs\, *.tmp, SQLite -wal/-shm files and the bot.lock file are skipped.
    The archive is written as <name>.zip.partial and renamed when complete, so a half-written backup
    never looks valid. Archives are named secretary-data-YYYYMMDD-HHMMSS.zip; only the newest -Keep
    archives of that pattern in -Dest are kept.

    -Register creates/replaces a daily scheduled task "SecretaryBackup" that runs this script (from its
    current location, normally <AppDir>\scripts, so git updates apply automatically) with the same
    parameters. Principal choices are the same as in install-task.ps1: Interactive current user
    (default; runs only while logged on, missed runs catch up thanks to StartWhenAvailable), -S4U or
    -RunAsSystem (both need an elevated shell).

    Copy archives off the machine from your local computer, e.g.:
        scp "secretary-pc:C:/secretary/backups/secretary-data-*.zip" .\backups\

.PARAMETER DataDir
    Data folder to back up. Default C:\secretary\data.

.PARAMETER Dest
    Folder for the archives (must be outside DataDir). Default C:\secretary\backups.

.PARAMETER Keep
    Number of newest archives to keep. Default 14.

.PARAMETER AppDir
    App folder; its .venv python is used for the consistent SQLite snapshot. Default C:\secretary\app.

.PARAMETER Register
    Register a daily scheduled task for this script instead of running a backup now.

.PARAMETER At
    Time of day for the daily task (with -Register). Default 03:30.

.PARAMETER TaskName
    Name of the backup task (with -Register). Default SecretaryBackup.

.PARAMETER RunAsSystem
    With -Register: run the task as SYSTEM.

.PARAMETER S4U
    With -Register: run as the current user whether logged on or not.

.EXAMPLE
    powershell -NoProfile -ExecutionPolicy Bypass -File C:\secretary\app\scripts\backup.ps1

.EXAMPLE
    .\backup.ps1 -Dest D:\backups\secretary -Keep 30

.EXAMPLE
    # from the local computer: register the nightly backup on the remote
    ssh secretary-pc "powershell -NoProfile -ExecutionPolicy Bypass -File C:\secretary\app\scripts\backup.ps1 -Register -At 04:00 -S4U"
#>
[CmdletBinding()]
param(
    [string]$DataDir = 'C:\secretary\data',
    [string]$Dest = 'C:\secretary\backups',
    [ValidateRange(1, 10000)]
    [int]$Keep = 14,
    [string]$AppDir = 'C:\secretary\app',
    [switch]$Register,
    [string]$At = '03:30',
    [string]$TaskName = 'SecretaryBackup',
    [switch]$RunAsSystem,
    [switch]$S4U
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

$DataDir = [IO.Path]::GetFullPath($DataDir).TrimEnd('\')
$Dest = [IO.Path]::GetFullPath($Dest).TrimEnd('\')
$AppDir = [IO.Path]::GetFullPath($AppDir).TrimEnd('\')

if (($Dest + '\').StartsWith($DataDir + '\', [StringComparison]::OrdinalIgnoreCase)) {
    throw "Dest ($Dest) must not be inside DataDir ($DataDir)."
}

# ===================================================================== register
if ($Register) {
    if ($RunAsSystem -and $S4U) { throw 'Use either -RunAsSystem or -S4U, not both.' }
    $id = [Security.Principal.WindowsIdentity]::GetCurrent()
    $isAdmin = (New-Object Security.Principal.WindowsPrincipal($id)).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
    if (($RunAsSystem -or $S4U) -and -not $isAdmin) { throw '-RunAsSystem / -S4U need an elevated shell.' }

    $time = [datetime]::ParseExact($At, 'HH:mm', [Globalization.CultureInfo]::InvariantCulture)
    $scriptPath = $PSCommandPath
    $argLine = '-NoProfile -NonInteractive -ExecutionPolicy Bypass -File "{0}" -DataDir "{1}" -Dest "{2}" -Keep {3} -AppDir "{4}"' -f `
        $scriptPath, $DataDir, $Dest, $Keep, $AppDir
    $psExe = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
    $action = New-ScheduledTaskAction -Execute $psExe -Argument $argLine -WorkingDirectory (Split-Path -Parent $scriptPath)
    $trigger = New-ScheduledTaskTrigger -Daily -At $time
    if ($RunAsSystem) {
        $principal = New-ScheduledTaskPrincipal -UserId 'SYSTEM' -LogonType ServiceAccount -RunLevel Highest
    }
    elseif ($S4U) {
        $principal = New-ScheduledTaskPrincipal -UserId $id.Name -LogonType S4U -RunLevel Limited
    }
    else {
        $principal = New-ScheduledTaskPrincipal -UserId $id.Name -LogonType Interactive -RunLevel Limited
    }
    $settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
        -ExecutionTimeLimit (New-TimeSpan -Hours 2) -MultipleInstances IgnoreNew
    if (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue) {
        Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
    }
    $task = New-ScheduledTask -Action $action -Trigger $trigger -Principal $principal -Settings $settings `
        -Description 'Daily zip backup of the tg-secretary data folder. Managed by scripts/backup.ps1 -Register.'
    Register-ScheduledTask -TaskName $TaskName -InputObject $task | Out-Null
    Write-Host "Registered '$TaskName' daily at $At ($($principal.UserId), $($principal.LogonType))"
    Write-Host "  $psExe $argLine"
    return
}

# ===================================================================== backup
if (-not (Test-Path -LiteralPath $DataDir)) { throw "DataDir not found: $DataDir" }
if (-not (Test-Path -LiteralPath $Dest)) { New-Item -ItemType Directory -Path $Dest | Out-Null }

Add-Type -AssemblyName System.IO.Compression
Add-Type -AssemblyName System.IO.Compression.FileSystem

$stamp = Get-Date -Format 'yyyyMMdd-HHmmss'
$zipPath = Join-Path $Dest "secretary-data-$stamp.zip"
$partial = "$zipPath.partial"

# --- consistent snapshot of the bot database ---------------------------------
$dbRel = 'state\bot.db'
$dbPath = Join-Path $DataDir $dbRel
$dbSnapshot = $null
if (Test-Path -LiteralPath $dbPath) {
    $venvPy = Join-Path $AppDir '.venv\Scripts\python.exe'
    if (Test-Path -LiteralPath $venvPy) {
        $snap = Join-Path ([IO.Path]::GetTempPath()) "secretary-botdb-$stamp.db"
        $code = 'import sqlite3,sys; s=sqlite3.connect(sys.argv[1], timeout=30); d=sqlite3.connect(sys.argv[2]); s.backup(d); d.close(); s.close()'
        $old = $ErrorActionPreference
        $ErrorActionPreference = 'Continue'
        try { & $venvPy -c $code $dbPath $snap 2>&1 | ForEach-Object { Write-Host "  $_" } } finally { $ErrorActionPreference = $old }
        if ($LASTEXITCODE -eq 0 -and (Test-Path -LiteralPath $snap)) {
            $dbSnapshot = $snap
        }
        else {
            Write-Warning 'SQLite online backup failed; bot.db will be copied as-is (may be inconsistent if the bot was writing).'
            if (Test-Path -LiteralPath $snap) { Remove-Item -LiteralPath $snap -Force }
        }
    }
    else {
        Write-Warning "No venv python at $venvPy; bot.db will be copied as-is."
    }
}

# --- write the archive --------------------------------------------------------
$skipped = 0
$failed = 0
$added = 0
$fs = [IO.File]::Open($partial, [IO.FileMode]::Create, [IO.FileAccess]::ReadWrite, [IO.FileShare]::None)
try {
    $zip = New-Object IO.Compression.ZipArchive($fs, [IO.Compression.ZipArchiveMode]::Create)
    try {
        foreach ($file in @(Get-ChildItem -LiteralPath $DataDir -Recurse -File -Force -ErrorAction SilentlyContinue)) {
            $rel = $file.FullName.Substring($DataDir.Length + 1)
            $first = ($rel -split '\\')[0]
            if ($first -ieq 'logs' -or $file.Name -like '*.tmp' -or $file.Name -like '*.partial' -or
                $file.Name -like '*-wal' -or $file.Name -like '*-shm' -or $file.Name -like '*-journal' -or $file.Name -ieq 'bot.lock') {
                $skipped++
                continue
            }
            $source = $file.FullName
            if ($null -ne $dbSnapshot -and $rel -ieq $dbRel) { $source = $dbSnapshot }
            try {
                $in = [IO.File]::Open($source, [IO.FileMode]::Open, [IO.FileAccess]::Read,
                    ([IO.FileShare]::ReadWrite -bor [IO.FileShare]::Delete))
                try {
                    $entry = $zip.CreateEntry(($rel -replace '\\', '/'), [IO.Compression.CompressionLevel]::Optimal)
                    $entry.LastWriteTime = [DateTimeOffset]$file.LastWriteTime
                    $out = $entry.Open()
                    try { $in.CopyTo($out) } finally { $out.Dispose() }
                    $added++
                }
                finally { $in.Dispose() }
            }
            catch {
                Write-Warning "Could not back up ${rel}: $($_.Exception.Message)"
                $failed++
            }
        }
    }
    finally { $zip.Dispose() }
}
finally {
    $fs.Dispose()
    if ($null -ne $dbSnapshot -and (Test-Path -LiteralPath $dbSnapshot)) { Remove-Item -LiteralPath $dbSnapshot -Force }
}

Move-Item -LiteralPath $partial -Destination $zipPath -Force
$sizeMb = (Get-Item -LiteralPath $zipPath).Length / 1MB
Write-Host ("Backup: {0} ({1:N1} MB, {2} files, {3} skipped, {4} failed)" -f $zipPath, $sizeMb, $added, $skipped, $failed)

# --- retention ----------------------------------------------------------------
$old = @(Get-ChildItem -LiteralPath $Dest -File -Filter 'secretary-data-*.zip' |
        Where-Object { $_.Name -match '^secretary-data-\d{8}-\d{6}\.zip$' } |
        Sort-Object Name -Descending | Select-Object -Skip $Keep)
foreach ($f in $old) {
    Remove-Item -LiteralPath $f.FullName -Force
    Write-Host "Removed old backup $($f.Name)"
}
# stale partial archives from interrupted runs
Get-ChildItem -LiteralPath $Dest -File -Filter 'secretary-data-*.zip.partial' |
    Where-Object { $_.FullName -ne $partial -and $_.LastWriteTime -lt (Get-Date).AddHours(-6) } |
    ForEach-Object { Remove-Item -LiteralPath $_.FullName -Force }

if ($failed -gt 0) { exit 1 }
