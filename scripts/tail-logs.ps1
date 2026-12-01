$ErrorActionPreference = "Continue"
$root = Join-Path (Split-Path $PSScriptRoot -Parent) "logs"
foreach ($n in @("worker.log", "api.log", "vite.log")) {
  $p = Join-Path $root $n
  Write-Host "===== $n ====="
  if (Test-Path $p) {
    Get-Content $p -Encoding Default -Tail 16 | Write-Host
  } else {
    Write-Host "(missing)"
  }
  Write-Host ""
}
