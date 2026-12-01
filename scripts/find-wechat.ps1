$ErrorActionPreference = "Continue"
$weixin = [string]([char]0x5FAE) + [string]([char]0x4FE1)   # "WeChat" in Chinese
$pattern = "WeChat|Weixin|$weixin"

Write-Host "== 1) already running? =="
$running = Get-Process -Name WeChat,Weixin,WeChatAppEx,WeChatApp -ErrorAction SilentlyContinue
if ($running) { $running | Select-Object Id, ProcessName, StartTime | Format-Table -AutoSize | Out-String -Width 100 | Write-Host } else { Write-Host "not running" }

Write-Host "== 2) candidate exe paths =="
$cands = @(
  "C:\Program Files (x86)\Tencent\WeChat\WeChat.exe",
  "C:\Program Files\Tencent\WeChat\WeChat.exe",
  "C:\Program Files\Tencent\Weixin\Weixin.exe",
  "C:\Program Files (x86)\Tencent\Weixin\Weixin.exe",
  "$env:LOCALAPPDATA\Tencent\WeChat\WeChat.exe"
)
$found = @()
foreach ($c in $cands) { if (Test-Path $c) { Write-Host "FOUND: $c"; $found += $c } }
if (-not $found) { Write-Host "none of the default paths exist" }

Write-Host "== 3) registry uninstall entries =="
$keys = @(
  "HKLM:\SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall\*",
  "HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\*",
  "HKCU:\SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\*"
)
Get-ItemProperty $keys -ErrorAction SilentlyContinue |
  Where-Object { $_.DisplayName -match $pattern } |
  ForEach-Object { Write-Host ("  {0} | Install={1} | Icon={2}" -f $_.DisplayName, $_.InstallLocation, $_.DisplayIcon) }

Write-Host "== 4) start menu shortcuts =="
$menus = @(
  (Join-Path $env:APPDATA "Microsoft\Windows\Start Menu\Programs"),
  "C:\ProgramData\Microsoft\Windows\Start Menu\Programs"
)
Get-ChildItem $menus -Recurse -Filter *.lnk -ErrorAction SilentlyContinue |
  Where-Object { $_.Name -match $pattern } |
  ForEach-Object { Write-Host ("  " + $_.FullName) }
