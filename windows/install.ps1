[CmdletBinding()]
param([string]$HomeDir='E:\ComfyBridge', [string]$Python='python.exe', [string]$Uv='uv.exe',
      [switch]$Offline)
$ErrorActionPreference='Stop'
# Deploy only to a fresh, dedicated Bridge directory; never repurpose a drive root.
$HomeDir=[IO.Path]::GetFullPath($HomeDir).TrimEnd('\')
if ((Split-Path $HomeDir -Leaf) -ne 'ComfyBridge' -or $HomeDir -eq ([IO.Path]::GetPathRoot($HomeDir)).TrimEnd('\')) {
    throw 'Choose a dedicated directory named ComfyBridge, never a shared data directory.'
}
$App=Split-Path $PSScriptRoot -Parent
if ([IO.Path]::GetFullPath($App) -ne (Join-Path $HomeDir 'app')) {throw 'Put the project under <HomeDir>\app before running install'}
$dirItem=Get-Item -LiteralPath $HomeDir
if ($dirItem.Attributes -band [IO.FileAttributes]::ReparsePoint) {throw 'Do not use a reparse point for the deployment root'}
$expected=@('app','tools','.venv','config','data','logs','secrets')
if ((Get-ChildItem -Force $HomeDir | Where-Object {$_.Name -notin $expected}).Count) {throw 'Unexpected entries; refusing to change permissions on a non-dedicated directory'}
foreach ($item in (Get-ChildItem -Force $HomeDir)) {
    if ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) {throw 'Unexpected reparse point in the deployment directory'}
}
$ver=(& $Python -c "import sys; print('%d.%d' % sys.version_info[:2])")
if ($LASTEXITCODE -ne 0 -or $ver -ne '3.12') {throw 'Supply an existing CPython 3.12 interpreter with -Python'}
$account=[Security.Principal.WindowsIdentity]::GetCurrent().User.Value
& icacls.exe $HomeDir /inheritance:r /grant:r ("*${account}:(OI)(CI)F") '*S-1-5-18:(OI)(CI)F' '*S-1-5-32-544:(OI)(CI)F' | Out-Null
if ($LASTEXITCODE) {throw 'Unable to restrict access to Bridge root'}
foreach ($name in @('config','data','logs','secrets','tools')) { New-Item -Force -ItemType Directory (Join-Path $HomeDir $name)|Out-Null }
$env:UV_PROJECT_ENVIRONMENT=Join-Path $HomeDir '.venv'; $env:UV_CACHE_DIR=Join-Path $HomeDir 'tools\uv-cache'
$options=@('sync','--project',(Join-Path $App 'ubuntu'),'--python',$Python,'--locked','--extra','mcp','--no-install-project','--no-python-downloads')
if($Offline){$options+='--offline'}
& $Uv @options
if($LASTEXITCODE){throw 'Failed to provision locked environment'}
$cfg=Join-Path $HomeDir 'config\windows.toml'
if (!(Test-Path -LiteralPath $cfg)) {
    $text=[IO.File]::ReadAllText((Join-Path $PSScriptRoot 'settings.example.toml'))
    [IO.File]::WriteAllText($cfg, $text.Replace('E:/ComfyBridge',$HomeDir.Replace('\','/')))
}
$token=Join-Path $HomeDir 'secrets\local.token'
if (!(Test-Path -LiteralPath $token)) {
    $data=New-Object byte[] 32
    $rng=[Security.Cryptography.RandomNumberGenerator]::Create();try{$rng.GetBytes($data)}finally{$rng.Dispose()}
    $encoded=[BitConverter]::ToString($data).Replace('-','').ToLowerInvariant()
    $stream=[IO.File]::Open($token,[IO.FileMode]::CreateNew,[IO.FileAccess]::Write,[IO.FileShare]::None)
    try {$bytes=[Text.Encoding]::ASCII.GetBytes($encoded);$stream.Write($bytes,0,$bytes.Length)} finally {$stream.Dispose()}
}
Write-Output "Ready to configure: $cfg. The backend and gateway were NOT started."
