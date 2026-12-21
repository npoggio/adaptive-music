# Copy the Pi's data back to the laptop, so the boards and scripts here
# (taste, fitness, pairs.py, boost.py, events.py) see everything it logged.
#   powershell -ExecutionPolicy Bypass -File pi\pull_data.ps1 -PiHost nico@adaptive-pi.local
# Replaces data\listening.db. The laptop's version from before the first pull
# is kept as data\listening.before-pi.db. Asks for the Pi password twice.
param([Parameter(Mandatory = $true)][string]$PiHost)

$ErrorActionPreference = "Stop"
Set-Location (Split-Path $PSScriptRoot -Parent)
$python = ".venv\Scripts\python.exe"
$copy = "import sqlite3,sys; a=sqlite3.connect(sys.argv[1]); b=sqlite3.connect(sys.argv[2]); a.backup(b); b.close(); a.close()"

$on = @(Get-ScheduledTask -TaskName "AdaptiveMusic-*" -ErrorAction SilentlyContinue | Where-Object { $_.State -ne "Disabled" })
if ($on.Count) {
    Write-Host "The laptop is still logging itself ($($on.TaskName -join ', ')). Pulling would erase that, so nothing was changed."
    exit 1
}

ssh $PiHost "bash adaptive-music/pi/snapshot.sh"
if ($LASTEXITCODE -ne 0) { Write-Host "Could not make a copy on the Pi."; exit 1 }
scp "${PiHost}:adaptive-music/data/snapshot.db" "data\from-pi.db"
if ($LASTEXITCODE -ne 0) { Write-Host "Copying failed."; exit 1 }

if ((Test-Path "data\listening.db") -and -not (Test-Path "data\listening.before-pi.db")) {
    & $python -c $copy "data\listening.db" "data\listening.before-pi.db"
    if ($LASTEXITCODE -ne 0) { Write-Host "Could not back up the laptop's data."; exit 1 }
}
& $python -c $copy "data\from-pi.db" "data\listening.db"
if ($LASTEXITCODE -ne 0) { Write-Host "Could not update data\listening.db."; exit 1 }
Remove-Item "data\from-pi.db"
Write-Host "Done. data\listening.db now has everything from the Pi."
