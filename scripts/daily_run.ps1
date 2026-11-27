# Entry point for the Windows Scheduled Task ("JobAgentDailyRun").
#
# Chrome runs non-headless (config: browser.headless: false) so this needs an
# interactive desktop session - it launches the dedicated automation Chrome
# window (reusing the logged-in LinkedIn/Naukri/Gmail profile), gives it time
# to come up, then runs the full pipeline unattended. Nobody is watching a
# scheduled run, so everything goes to a timestamped log under logs/ instead
# of the console.

$ErrorActionPreference = "Continue"
$root = Split-Path $PSScriptRoot -Parent
Set-Location $root

$timestamp = Get-Date -Format "yyyyMMdd_HHmmss"
$logDir = Join-Path $root "logs"
New-Item -ItemType Directory -Force -Path $logDir | Out-Null
$logFile = Join-Path $logDir "scheduled_run_$timestamp.log"

$python = Join-Path $root ".venv\Scripts\python.exe"

"=== Scheduled run started $(Get-Date -Format o) ===" | Out-File -FilePath $logFile -Encoding utf8

& $python -m scripts.launch_chrome *>> $logFile

# launch_chrome returns as soon as the process is spawned - give the window
# and the profile's saved logins time to actually come up before agents start
# reading pages through it.
Start-Sleep -Seconds 25

& $python -m agents.run_all --yes *>> $logFile

"=== Scheduled run finished $(Get-Date -Format o) ===" | Out-File -FilePath $logFile -Append -Encoding utf8
