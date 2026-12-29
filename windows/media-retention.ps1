[CmdletBinding()]
param([ValidateSet('install','status','start','stop','restart','run')] [string]$Action='status')
$ErrorActionPreference='Stop'
$Name='ComfyBridge-MediaRetention'
$Python='E:\ComfyBridge\.venv\Scripts\python.exe'
$Script='E:\ComfyBridge\tools\media_retention.py'
$State='E:\ComfyBridge\logs\media-retention.json'
$ArgsLine='-IB "'+$Script+'" windows --apply'
$Job=Get-ScheduledTask -TaskPath '\' -TaskName $Name -ErrorAction SilentlyContinue
if ($Job -and ($Job.Actions.Execute -ne $Python -or $Job.Actions.Arguments -ne $ArgsLine)) {
    throw "Existing task belongs to another command"
}
if ($Action -eq 'install') {
    if ($Job.State -eq 'Running') { throw 'Maintenance is running' }
    if (!(Test-Path -LiteralPath $Python) -or !(Test-Path -LiteralPath $Script)) {throw 'Install script and Python first'}
    $TaskAction=New-ScheduledTaskAction -Execute $Python -Argument $ArgsLine -WorkingDirectory (Split-Path $Script)
    $Trigger=New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(15) -RepetitionInterval (New-TimeSpan -Minutes 15)
    $Settings=New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 10) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
    $Settings.WakeToRun=$false
    $Principal=New-ScheduledTaskPrincipal -UserId ([Security.Principal.WindowsIdentity]::GetCurrent().Name) -LogonType S4U -RunLevel Limited
    Register-ScheduledTask -TaskName $Name -TaskPath '\' -Action $TaskAction -Trigger $Trigger -Principal $Principal -Settings $Settings -Force |Out-Null
} elseif (!$Job) {throw 'Maintenance task not installed'}
if ($Action -in 'stop','restart') {
    if ($Job.State -eq 'Running') { throw 'Maintenance is running' }
    Disable-ScheduledTask -TaskName $Name -TaskPath '\' |Out-Null
}
if ($Action -in 'start','restart') {Enable-ScheduledTask -TaskName $Name -TaskPath '\' |Out-Null}
if ($Action -eq 'run') {Start-ScheduledTask -TaskName $Name -TaskPath '\'}
$Current=Get-ScheduledTask -TaskName $Name -TaskPath '\'
$Info=Get-ScheduledTaskInfo -TaskName $Name -TaskPath '\'
[pscustomobject]@{Task=$Name;State=$Current.State.ToString();Wake=$Current.Settings.WakeToRun;Interval=$Current.Triggers[0].Repetition.Interval;Last=$Info.LastRunTime;Next=$Info.NextRunTime;Result=$Info.LastTaskResult} | Format-List
if (Test-Path -LiteralPath $State) {Get-Content -LiteralPath $State}
