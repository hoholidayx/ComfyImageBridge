[CmdletBinding()]
param([string]$HomeDir='E:\ComfyBridge', [string]$ListenHost='lan')
$ErrorActionPreference='Stop'
$cfg=Join-Path $HomeDir 'config\windows.toml'
if (Test-Path -LiteralPath $cfg) {
    Write-Output "Existing configuration preserved: $cfg"
    return
}

function Test-PrivateIPv4([string]$Address) {
    return $Address -match '^(10\.|172\.(1[6-9]|2[0-9]|3[01])\.|192\.168\.)'
}

if ($ListenHost -eq 'lan') {
    $routes = foreach ($route in (Get-NetRoute -AddressFamily IPv4 -DestinationPrefix '0.0.0.0/0')) {
        $iface = Get-NetIPInterface -AddressFamily IPv4 -InterfaceIndex $route.InterfaceIndex
        if ($iface.ConnectionState -eq 'Connected') {
            [pscustomobject]@{ Index=$route.InterfaceIndex; Metric=([int]$route.RouteMetric + [int]$iface.InterfaceMetric) }
        }
    }
    $address = foreach ($route in ($routes | Sort-Object Metric, Index)) {
        Get-NetIPAddress -AddressFamily IPv4 -InterfaceIndex $route.Index |
            Where-Object { $_.AddressState -eq 'Preferred' -and !$_.SkipAsSource -and (Test-PrivateIPv4 $_.IPAddress) } |
            Select-Object -ExpandProperty IPAddress
    }
    $ListenHost = $address | Select-Object -First 1
    if (!$ListenHost) {
        throw 'No private IPv4 address on a connected default route. Set -ListenHost explicitly.'
    }
}

$ip = $null
if (!([Net.IPAddress]::TryParse($ListenHost, [ref]$ip)) -or
    $ip.AddressFamily -ne [Net.Sockets.AddressFamily]::InterNetwork -or
    $ip.ToString() -ne $ListenHost -or
    !( (Test-PrivateIPv4 $ListenHost) -or [Net.IPAddress]::IsLoopback($ip) )) {
    throw 'ListenHost must be lan, a private LAN IPv4 address, or a loopback IPv4 address.'
}

New-Item -Force -ItemType Directory (Split-Path $cfg -Parent) | Out-Null
$template = [IO.File]::ReadAllText((Join-Path $PSScriptRoot 'settings.example.toml'))
$text = $template.Replace('E:/ComfyBridge', $HomeDir.Replace('\','/')).Replace('host = "lan"', ('host = "' + $ListenHost + '"'))
[IO.File]::WriteAllText($cfg, $text)
Write-Output "Configured Bridge at http://${ListenHost}:8787/mcp"
