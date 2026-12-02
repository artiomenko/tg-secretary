<#
.SYNOPSIS
    Shows the health of the secretary bot on the remote PC.

.DESCRIPTION
    Runs LOCALLY; executes one read-only PowerShell script on the remote over ssh (-EncodedCommand).
    Prints:
      * deployed commit (git log -1 in AppDir)
      * scheduled task state, last run time and last result
      * bot python process(es): PID, start time, memory (WorkingSet MB)
      * LLM router (if its task exists): active upstream and each upstream's health (/health)
      * KB agent lag: last seq in journal.jsonl vs journal_seq in state\agent.json
      * disk use of DataDir (total and per top-level folder) and free space on its drive
      * last 30 lines of DataDir\logs\secretary.log

.PARAMETER RemoteHost
    ssh host or alias (e.g. secretary-pc). Required.

.PARAMETER AppDir
    App folder on the remote. Default C:\secretary\app.

.PARAMETER DataDir
    Data folder on the remote. Default C:\secretary\data.

.PARAMETER TaskName
    Scheduled task name. Default SecretaryBot.

.PARAMETER RouterTaskName
    Scheduled task of the LLM router. Default SecretaryLLMRouter.

.PARAMETER RouterHealthUrl
    Router /health URL on the remote. Default http://127.0.0.1:47900/health.

.PARAMETER LogLines
    Number of log lines to show. Default 30.

.EXAMPLE
    .\scripts\status.ps1 -RemoteHost secretary-pc

.EXAMPLE
    .\scripts\status.ps1 -RemoteHost secretary-pc -DataDir D:\secretary\data -LogLines 60
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [string]$RemoteHost,
    [string]$AppDir = 'C:\secretary\app',
    [string]$DataDir = 'C:\secretary\data',
    [string]$TaskName = 'SecretaryBot',
    [string]$RouterTaskName = 'SecretaryLLMRouter',
    [string]$RouterHealthUrl = 'http://127.0.0.1:47900/health',
    [ValidateRange(1, 10000)]
    [int]$LogLines = 30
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

$vars = "`$AppDir=$(ConvertTo-PSLiteral $AppDir);`$DataDir=$(ConvertTo-PSLiteral $DataDir);`$TaskName=$(ConvertTo-PSLiteral $TaskName);`$RouterTask=$(ConvertTo-PSLiteral $RouterTaskName);`$RouterHealth=$(ConvertTo-PSLiteral $RouterHealthUrl);`$LogLines=$LogLines`n"
$remote = $vars + @'
function Section($m){Write-Host '';Write-Host "== $m" -ForegroundColor Cyan}
Write-Host ("Host {0}  {1}" -f $env:COMPUTERNAME,(Get-Date -Format 'yyyy-MM-dd HH:mm:ss'))
Section 'Deployed commit'
if(Test-Path -LiteralPath (Join-Path $AppDir '.git')){Write-Host ('  '+(git -C $AppDir log -1 --format='%h %s (%cr)' 2>$null))}else{Write-Host "  $AppDir is not a git checkout"}
Section "Task $TaskName"
$t=Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
if($t){$i=Get-ScheduledTaskInfo -TaskName $TaskName
 Write-Host ("  State: {0}  LastRun: {1}  LastResult: 0x{2:X}  NextRun: {3}" -f $t.State,$i.LastRunTime,$i.LastTaskResult,$i.NextRunTime)
 Write-Host ("  Principal: {0} ({1})" -f $t.Principal.UserId,$t.Principal.LogonType)
 Write-Host '  (0x0 = ok, 0x41301 = running, 0x2 = config invalid, 0x3 = another instance holds the lock)'
}else{Write-Host '  not registered (run scripts\install-task.ps1)'}
Section 'Bot process'
$procs=@(Get-CimInstance Win32_Process -Filter "Name='python.exe' or Name='pythonw.exe'"|Where-Object{$_.CommandLine -and $_.CommandLine -like '*-m secretary *' -and $_.CommandLine -notlike '*llm_router*'})
if($procs.Count -eq 0){Write-Host '  not running' -ForegroundColor Yellow}
$total=0
foreach($p in $procs){$mb=[math]::Round($p.WorkingSetSize/1MB,1);$total+=$mb
 Write-Host ("  PID {0,-6} {1,-12} started {2}  {3} MB" -f $p.ProcessId,$p.Name,$p.CreationDate,$mb)}
if($procs.Count -gt 1){Write-Host "  total $total MB (venv launcher + interpreter)"}
$rt=Get-ScheduledTask -TaskName $RouterTask -ErrorAction SilentlyContinue
if($rt){Section "LLM router ($RouterTask)"
 Write-Host ("  Task state: {0}" -f $rt.State)
 try{$h=Invoke-RestMethod -Uri $RouterHealth -TimeoutSec 3
  Write-Host ("  active upstream: {0}" -f $h.active) -ForegroundColor $(if($h.active -eq 'none'){'Yellow'}else{'Green'})
  foreach($u in $h.upstreams){$st=if($u.healthy){'up'}elseif($null -eq $u.healthy){'unknown'}else{'down'}
   $err='';if($u.error){$err="  ($($u.error))"}
   Write-Host ("  {0,-8} {1,-7} {2}  {3}{4}" -f $u.name,$st,$u.base_url,$u.model,$err)}
 }catch{Write-Host "  not answering at $RouterHealth" -ForegroundColor Yellow}}
Section 'KB agent lag'
$jf=Join-Path $DataDir 'journal.jsonl';$jseq=0
if(Test-Path -LiteralPath $jf){$last=Get-Content -LiteralPath $jf -Tail 3 -Encoding UTF8|Where-Object{$_.Trim()}|Select-Object -Last 1
 if($last){try{$jseq=[int]($last|ConvertFrom-Json).seq}catch{Write-Host "  cannot parse last journal line"}}}
$af=Join-Path $DataDir 'state\agent.json';$aseq=$null;$aupd=''
if(Test-Path -LiteralPath $af){try{$a=Get-Content -LiteralPath $af -Raw -Encoding UTF8|ConvertFrom-Json;$aseq=[int]$a.journal_seq;$aupd=$a.updated}catch{Write-Host '  cannot parse state\agent.json'}}
if($null -eq $aseq){Write-Host "  journal seq $jseq, agent has not run yet (no state\agent.json)"}
else{$lag=$jseq-$aseq;$c='Green';if($lag -gt 200){$c='Yellow'}
 Write-Host ("  journal seq {0}  agent seq {1}  lag {2}  agent updated {3}" -f $jseq,$aseq,$lag,$aupd) -ForegroundColor $c}
Section "Disk $DataDir"
if(Test-Path -LiteralPath $DataDir){
 $all=@(Get-ChildItem -LiteralPath $DataDir -Recurse -File -Force -ErrorAction SilentlyContinue)
 $sum=($all|Measure-Object Length -Sum).Sum;if(-not $sum){$sum=0}
 Write-Host ("  total {0:N1} MB in {1} files" -f ($sum/1MB),$all.Count)
 foreach($d in Get-ChildItem -LiteralPath $DataDir -Directory -Force){$s=(Get-ChildItem -LiteralPath $d.FullName -Recurse -File -Force -ErrorAction SilentlyContinue|Measure-Object Length -Sum).Sum;if(-not $s){$s=0}
  Write-Host ("  {0,-10} {1,10:N1} MB" -f $d.Name,($s/1MB))}
 $drv=Get-PSDrive -Name ($DataDir.Substring(0,1)) -ErrorAction SilentlyContinue
 if($drv){Write-Host ("  drive {0}: {1:N1} GB free" -f $drv.Name,($drv.Free/1GB))}
}else{Write-Host '  missing'}
$log=Join-Path $DataDir 'logs\secretary.log'
Section "Last $LogLines lines of $log"
if(Test-Path -LiteralPath $log){Get-Content -LiteralPath $log -Tail $LogLines -Encoding UTF8}else{Write-Host '  (no log yet)'}
exit 0
'@

$oldEncoding = [Console]::OutputEncoding
try {
    try { [Console]::OutputEncoding = [Text.Encoding]::UTF8 } catch { }
    Invoke-Remote -HostName $RemoteHost -Script $remote
}
finally {
    try { [Console]::OutputEncoding = $oldEncoding } catch { }
}
