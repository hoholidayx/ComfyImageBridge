[CmdletBinding()]
param([ValidateSet('start','status','stop','restart')][string]$Action='status',
      [string]$HomeDir='E:\ComfyBridge')
$ErrorActionPreference='Stop'
$Exe=Join-Path $HomeDir '.venv\Scripts\python.exe'
$Config=Join-Path $HomeDir 'config\windows.toml'
$State=Join-Path $HomeDir 'data\windows-server.json'
$Stop=Join-Path $HomeDir 'data\windows-stop.json'
$Log=Join-Path $HomeDir 'logs\bridge.log'
$Entry=Join-Path $PSScriptRoot 'serve.py'
function Get-VerifiedInstance {
    if (!(Test-Path -LiteralPath $State)) {return}
    $r=Get-Content -Raw -LiteralPath $State | ConvertFrom-Json
    $ip = $null
    if (!([Net.IPAddress]::TryParse([string]$r.host, [ref]$ip)) -or
        $ip.AddressFamily -ne [Net.Sockets.AddressFamily]::InterNetwork -or
        [int]$r.port -lt 1 -or [int]$r.port -gt 65535) {throw 'Refusing an unexpected listener'}
    $p=Get-CimInstance Win32_Process -Filter ("ProcessId=" + [int]$r.pid)
    if (!$p -or !$p.CommandLine -or !$p.CommandLine.Contains($Entry) -or !$p.CommandLine.Contains($Config)) {return}
    return $r
}
function Get-Health($r) {
    if (!$r) {return $false}
    try {
        $h=Invoke-RestMethod -TimeoutSec 3 ("http://" + $r.host + ":" + [int]$r.port + "/healthz")
        return ($h.service -eq 'comfy-image-mcp' -and $h.status -eq 'ok' -and $h.pid -eq $r.pid)
    } catch {return $false}
}
if ($Action -in @('stop','restart')) {
    $r=Get-VerifiedInstance
    if ($r) {
        $tmp=$Stop + '.' + [guid]::NewGuid().ToString('N')
        [IO.File]::WriteAllText($tmp,($r|ConvertTo-Json -Compress))
        Move-Item -Force -LiteralPath $tmp -Destination $Stop
        for ($i=0; $i -lt 80 -and (Get-VerifiedInstance); $i++) {Start-Sleep -Milliseconds 250}
        if (Get-VerifiedInstance) {throw 'Bridge did not drain yet; no process was forcibly stopped'}
    }
    if ($Action -eq 'stop') {Write-Output 'Bridge stopped; ComfyUI untouched.'; return}
}
if ($Action -in @('start','restart')) {
    if (!(Get-VerifiedInstance)) {
        if (!(Test-Path -LiteralPath $Exe) -or !(Test-Path -LiteralPath $Config)) {throw 'Install the locked environment and configuration first'}
        foreach ($s in @($Exe,$Entry,$Config,$Log)) {if ($s.Contains('"')) {throw 'Unsupported path'}}
        $cmd='"'+$Exe+'" -B -X utf8 "'+$Entry+'" --config "'+$Config+'" --log "'+$Log+'"'
        $start=Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments @{CommandLine=$cmd;CurrentDirectory=$HomeDir}
        if ($start.ReturnValue -ne 0) {throw "Windows rejected Bridge launch: $($start.ReturnValue)"}
    }
    for ($i=0; $i -lt 60; $i++) { $r=Get-VerifiedInstance; if (Get-Health $r) {break}; Start-Sleep -Milliseconds 500 }
}
$r=Get-VerifiedInstance
if (Get-Health $r) { Write-Output ("Bridge ready pid=" + $r.pid + " http://" + $r.host + ":" + $r.port + "/mcp"); exit 0 }
Write-Output ("Bridge stopped or not ready; log: " + $Log); exit 1
