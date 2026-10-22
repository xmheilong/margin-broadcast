# MarginBroadcastBackup - register the local fallback trigger (nightly.py)
# Purpose: if GitHub Actions cron is delayed/skipped, this task dispatches the
# same workflow at 22:30 Beijing time (or runs the pipeline locally as last resort).
# 22:30 chosen because: (a) exchange margin data for T+1 is published during the
# day, so by then it is always available; (b) GitHub's schedule delay often pushes
# its own run to ~22:00, so this slot complements rather than collides with it.
# The check is idempotent - already broadcast means silent exit, so re-running is safe.
# Run once, as the current user (no admin rights needed).

$ErrorActionPreference = "Stop"

$py     = "C:\Users\fores\.workbuddy\binaries\python\envs\default\Scripts\python.exe"
$script = "D:\stock\task\margin-broadcast\nightly.py"
$task   = "MarginBroadcastBackup"

if (-not (Test-Path $py))     { throw "Python not found: $py" }
if (-not (Test-Path $script)) { throw "nightly.py not found: $script" }

# /F = overwrite if the task already exists
schtasks /Create /TN $task /TR "\"$py\" \"$script\"" /SC DAILY /ST 22:30 /F
if ($LASTEXITCODE -ne 0) { throw "schtasks /Create failed with exit code $LASTEXITCODE" }

Write-Output "--- registered task ---"
schtasks /Query /TN $task /V /FO LIST

Write-Output ""
Write-Output "Manual checks:"
Write-Output "  schtasks /Run /TN $task"
Write-Output "  $py $script --check     # report only, triggers nothing"
Write-Output "Log file: D:\stock\task\margin-broadcast\nightly.log"
