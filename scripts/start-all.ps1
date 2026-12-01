$ErrorActionPreference = "Continue"
$root = Split-Path $PSScriptRoot -Parent
$logs = Join-Path $root "logs"
if (-not (Test-Path $logs)) { New-Item -ItemType Directory -Path $logs | Out-Null }

function Start-Bg($name, $bat) {
  $cmd = 'cmd.exe /c "' + $bat + '"'
  $res = Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments @{ CommandLine = $cmd }
  Write-Host ("{0}: rc={1} pid={2}" -f $name, $res.ReturnValue, $res.ProcessId)
}

Start-Bg "API"    (Join-Path $PSScriptRoot "run-api.cmd")
Start-Bg "Worker" (Join-Path $PSScriptRoot "run-worker.cmd")
Start-Bg "Web"    (Join-Path $PSScriptRoot "run-web.cmd")

$wx = "C:\Program Files\Tencent\Weixin\Weixin.exe"
if (Test-Path $wx) {
  $r2 = Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments @{ CommandLine = ('"' + $wx + '"') }
  Write-Host ("WeChat: rc={0} pid={1}" -f $r2.ReturnValue, $r2.ProcessId)
} else {
  Write-Host "WeChat exe not found at $wx"
}
