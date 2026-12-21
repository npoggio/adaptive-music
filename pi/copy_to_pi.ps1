# Copy the code, your .env, the Spotify token (.cache) and the data so far to the Pi.
# Run on the PC from the project folder:
#     powershell -ExecutionPolicy Bypass -File pi\copy_to_pi.ps1 -PiHost nico@raspberrypi.local
# Use the user name and host name you chose in Raspberry Pi Imager.
# The Pi takes over logging, so this stops the PC's background tasks first.
param([Parameter(Mandatory = $true)][string]$PiHost)

$root = Split-Path $PSScriptRoot -Parent
Set-Location $root

# Stop the PC logger/check-ins so the database isn't being written while copied.
& powershell -ExecutionPolicy Bypass -File (Join-Path $root "autostart.ps1") -Uninstall

$files = @("common.py", "logger.py", "events.py", "checkin.py", "phone_checkin.py",
           "check_auth.py", "requirements.txt", "README.md", "CLAUDE.md")
foreach ($f in $files + @(".env", ".cache")) { if (-not (Test-Path $f)) { Write-Error "Missing $f"; exit 1 } }

ssh $PiHost "mkdir -p ~/adaptive-music/pi ~/adaptive-music/data"
if ($LASTEXITCODE -ne 0) { Write-Error "Could not reach $PiHost over SSH."; exit 1 }
scp $files "${PiHost}:adaptive-music/"
scp "pi\setup.sh" "${PiHost}:adaptive-music/pi/"

# Secrets: only on the first copy. The Pi's .env gains NTFY_TOPIC and its
# .cache holds a refreshed token, so later copies must leave them alone.
ssh $PiHost "test -e ~/adaptive-music/.env"
if ($LASTEXITCODE -ne 0) {
    scp ".env" ".cache" "${PiHost}:adaptive-music/"
    Write-Host "Copied .env and the Spotify token."
}
# Data: only on the first copy. Later copies (code updates) must not
# overwrite what the Pi has logged since.
ssh $PiHost "test -e ~/adaptive-music/data/listening.db"
$piHasData = ($LASTEXITCODE -eq 0)
if ((Test-Path "data\listening.db") -and -not $piHasData) {
    $db = @("data\listening.db", "data\listening.db-wal", "data\listening.db-shm") | Where-Object { Test-Path $_ }
    scp $db "${PiHost}:adaptive-music/data/"
    Write-Host "Copied the data logged on the PC so far."
}
Write-Host ""
Write-Host "Copied. Now run:  ssh $PiHost"
Write-Host "then:             cd adaptive-music && bash pi/setup.sh"
