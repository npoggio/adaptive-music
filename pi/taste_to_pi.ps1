# Put the music taste board on the Raspberry Pi, so your phone can open it.
# Run on the laptop, from the project folder:
#   powershell -ExecutionPolicy Bypass -File pi\taste_to_pi.ps1 -PiHost npoggio02@nicos-pi.local
#
# Copies only the board's files (taste\, events.py, history.py, workout_songs.py)
# and the Spotify history in taste\inbox\, and starts it as a service on the Pi.
# The Pi's data and settings are not touched, apart
# from adding TASTE_KEY to its .env. Run it again after changing the board.
# It asks for the Pi password twice (copy, start).
param([Parameter(Mandatory = $true)][string]$PiHost)

$ErrorActionPreference = "Stop"
Set-Location (Split-Path $PSScriptRoot -Parent)

$files = @("taste\taste.py", "taste\covers.py", "taste\previews.py", "taste\live.html", "taste\board.html", "taste\README.md",
           "events.py", "history.py", "workout_songs.py", "pi\taste_service.sh")
$missing = @($files | Where-Object { -not (Test-Path $_) })
if ($missing.Count) { Write-Host "Missing: $($missing -join ', ')"; exit 1 }

$files += @(Get-ChildItem "taste\inbox" -File -ErrorAction SilentlyContinue |
    Where-Object { $_.Extension -in ".zip", ".json" } | ForEach-Object { "taste\inbox\$($_.Name)" })

$bundle = Join-Path $env:TEMP "adaptive-music-taste.tgz"
& "$env:SystemRoot\System32\tar.exe" -czf $bundle @($files | ForEach-Object { $_ -replace '\\', '/' })
if ($LASTEXITCODE -ne 0) { Write-Host "Could not pack the files."; exit 1 }

Write-Host "1/2 Copying the board to the Pi"
scp $bundle "${PiHost}:adaptive-music-taste.tgz"
if ($LASTEXITCODE -ne 0) { Remove-Item $bundle; Write-Host "Copying failed. Nothing was changed."; exit 1 }
Remove-Item $bundle

Write-Host "2/2 Starting it"
ssh -t $PiHost "tar -xzf adaptive-music-taste.tgz -C adaptive-music && rm adaptive-music-taste.tgz && sed -i 's/\r$//' adaptive-music/pi/taste_service.sh && bash adaptive-music/pi/taste_service.sh"
if ($LASTEXITCODE -ne 0) { Write-Host "Starting it on the Pi failed (see above)."; exit 1 }
