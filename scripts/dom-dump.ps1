$ErrorActionPreference = "Continue"
$chrome = "C:\Program Files\Google\Chrome\Application\chrome.exe"
$root = "F:\框架\后端\loop-Harness"
$out = Join-Path $root "chrome-dom.html"
$err = Join-Path $root "chrome-err.log"
$profile = Join-Path $root ".chrome-headless"

if (Test-Path $out) { Remove-Item $out -Force }
if (Test-Path $err) { Remove-Item $err -Force }

$chromeArgs = @(
  "--headless=new",
  "--disable-gpu",
  "--no-first-run",
  "--no-default-browser-check",
  "--disable-extensions",
  "--user-data-dir=$profile",
  "--virtual-time-budget=10000",
  "--dump-dom",
  "http://127.0.0.1:3000/"
)

$p = Start-Process -FilePath $chrome -ArgumentList $chromeArgs -RedirectStandardOutput $out -RedirectStandardError $err -PassThru -Wait
Write-Host "chrome exit=$($p.ExitCode)"
if (Test-Path $out) { Write-Host "dom bytes: $((Get-Item $out).Length)" } else { Write-Host "no dom file" }
if (Test-Path $err) { Write-Host "err bytes: $((Get-Item $err).Length)" }
