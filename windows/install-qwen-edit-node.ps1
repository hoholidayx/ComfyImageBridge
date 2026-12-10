[CmdletBinding()]
param([Parameter(Mandatory=$true)][string]$ComfyDir)
$ErrorActionPreference='Stop'
$ComfyDir=(Resolve-Path -LiteralPath $ComfyDir).Path
if (!(Test-Path -LiteralPath (Join-Path $ComfyDir 'comfy_extras\nodes_qwen.py') -PathType Leaf)) {
    throw 'Specify the root of the existing ComfyUI checkout'
}
$Name='bridge_qwen_edit_miopen'
$Target=Join-Path (Join-Path $ComfyDir 'custom_nodes') $Name
if (Test-Path -LiteralPath $Target) {
    if ((Get-Item -LiteralPath $Target).Attributes -band [IO.FileAttributes]::ReparsePoint) {
        throw 'Refusing to write through a reparse point'
    }
} else {
    New-Item -ItemType Directory -Path $Target | Out-Null
}
$Dest=Join-Path $Target '__init__.py'
if ((Test-Path -LiteralPath $Dest) -and ((Get-Item -LiteralPath $Dest).Attributes -band [IO.FileAttributes]::ReparsePoint)) {
    throw 'Refusing to replace a reparse point'
}
Copy-Item -LiteralPath (Join-Path $PSScriptRoot "comfy_nodes\$Name\__init__.py") -Destination $Dest -Force
Write-Output 'Node installed. Follow docs/windows-qwen-edit-miopen.md to activate it.'
