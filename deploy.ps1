# 把插件部署到 Blender 的 addons 目录
# 用法：pwsh -File deploy.ps1 [-Version 5.3]
# 不指定 -Version 时自动挑 %APPDATA%\Blender Foundation\Blender\ 下版本号最大的目录

param([string]$Version)

$ErrorActionPreference = "Stop"

$src = Join-Path $PSScriptRoot "tablet_touch"
if (-not (Test-Path -LiteralPath $src)) {
    throw "找不到源码目录: $src"
}

$base = Join-Path $env:APPDATA "Blender Foundation\Blender"
if (-not (Test-Path -LiteralPath $base)) {
    throw "没有找到 Blender 的用户配置目录: $base（至少启动过一次 Blender）"
}

if (-not $Version) {
    $Version = Get-ChildItem -LiteralPath $base -Directory |
        Where-Object { $_.Name -match '^\d+\.\d+$' } |
        Sort-Object { [version]$_.Name } -Descending |
        Select-Object -First 1 -ExpandProperty Name
}
if (-not $Version) {
    throw "$base 下没有形如 5.3 的版本目录"
}

$dstRoot = Join-Path $base "$Version\scripts\addons"
$dst = Join-Path $dstRoot "tablet_touch"

New-Item -ItemType Directory -Force -Path $dstRoot | Out-Null
if (Test-Path -LiteralPath $dst) {
    Remove-Item -LiteralPath $dst -Recurse -Force
}
Copy-Item -LiteralPath $src -Destination $dst -Recurse -Force

# 清掉 pycache，避免拿到旧的字节码
Get-ChildItem -LiteralPath $dst -Recurse -Directory -Filter "__pycache__" -ErrorAction SilentlyContinue |
    Remove-Item -Recurse -Force

Write-Host "已部署到: $dst"
Write-Host "在 Blender 里执行：编辑 > 偏好设置 > 插件，搜索 Tablet Touch 启用；已启用的话点「重新挂钩」。"
