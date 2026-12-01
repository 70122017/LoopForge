$ErrorActionPreference = "Continue"
$chrome = "C:\Program Files\Google\Chrome\Application\chrome.exe"
$root = "F:\框架\后端\loop-Harness"
$shot = Join-Path $root "page.png"
$err = Join-Path $root "chrome-err.log"
$profile = Join-Path $root ".chrome-headless2"

if (Test-Path $shot) { Remove-Item $shot -Force }
if (Test-Path $err) { Remove-Item $err -Force }

$chromeArgs = @(
  "--headless=new",
  "--disable-gpu",
  "--hide-scrollbars",
  "--no-first-run",
  "--no-default-browser-check",
  "--user-data-dir=$profile",
  "--window-size=1600,1000",
  "--virtual-time-budget=12000",
  "--screenshot=$shot",
  "http://127.0.0.1:3000/"
)

$p = Start-Process -FilePath $chrome -ArgumentList $chromeArgs -RedirectStandardError $err -PassThru -Wait
Write-Host "chrome exit=$($p.ExitCode)"
if (Test-Path $shot) { Write-Host "screenshot bytes: $((Get-Item $shot).Length)" } else { Write-Host "no screenshot" }
if (Test-Path $err) { Write-Host "err bytes: $((Get-Item $err).Length)"; Get-Content $err -TotalCount 15 }
