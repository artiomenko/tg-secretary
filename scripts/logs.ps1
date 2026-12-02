<#
.SYNOPSIS
    Shows (or follows) the bot log on the remote PC.

.DESCRIPTION
    Runs LOCALLY. Prints the last -Lines lines of <DataDir>\logs\secretary.log on the remote via ssh.
    With -Follow it keeps streaming new lines (Get-Content -Wait) until you press Ctrl+C.

    Note: the bot rotates the log at 1 MB (secretary.log -> secretary.log.1). After a rotation a running
    -Follow keeps watching the old handle; just restart logs.ps1 -Follow.

.PARAMETER RemoteHost
    ssh host or alias (e.g. secretary-pc). Required.

.PARAMETER DataDir
    Data folder on the remote. Default C:\secretary\data.

.PARAMETER Lines
    Number of trailing lines to show. Default 100.

.PARAMETER Follow
    Keep streaming new lines (Ctrl+C to stop).

.PARAMETER LogFile
    Log file name inside DataDir\logs. Default secretary.log.

.EXAMPLE
    .\scripts\logs.ps1 -RemoteHost secretary-pc

.EXAMPLE
    .\scripts\logs.ps1 -RemoteHost secretary-pc -Lines 20 -Follow
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [string]$RemoteHost,
    [string]$DataDir = 'C:\secretary\data',
    [ValidateRange(1, 100000)]
    [int]$Lines = 100,
    [switch]$Follow,
    [string]$LogFile = 'secretary.log'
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
    # 130 / 0xC000013A / 255 are normal when -Follow is interrupted with Ctrl+C
    if ($LASTEXITCODE -ne 0 -and -not $Tty) { throw "Remote command on '$HostName' failed (exit code $LASTEXITCODE)." }
}

$followLiteral = '$false'
if ($Follow) { $followLiteral = '$true' }
# plain string concat: Join-Path would require the remote drive letter to exist locally
$logPath = $DataDir.TrimEnd('\', '/') + '\logs\' + $LogFile
$vars = "`$Log=$(ConvertTo-PSLiteral $logPath);`$Lines=$Lines;`$Follow=$followLiteral`n"
$remote = $vars + @'
if(-not(Test-Path -LiteralPath $Log)){Write-Host "No log file at $Log (bot not started yet, or different DataDir)" -ForegroundColor Yellow;exit 1}
if($Follow){Get-Content -LiteralPath $Log -Tail $Lines -Encoding UTF8 -Wait}else{Get-Content -LiteralPath $Log -Tail $Lines -Encoding UTF8}
exit 0
'@

$oldEncoding = [Console]::OutputEncoding
try {
    try { [Console]::OutputEncoding = [Text.Encoding]::UTF8 } catch { }
    if ($Follow) {
        # -t gives the remote a terminal so Ctrl+C also stops Get-Content -Wait on the remote side
        Invoke-Remote -HostName $RemoteHost -Script $remote -Tty
    }
    else {
        Invoke-Remote -HostName $RemoteHost -Script $remote
    }
}
finally {
    try { [Console]::OutputEncoding = $oldEncoding } catch { }
}
