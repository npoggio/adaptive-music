# Move Adaptive Music to the Raspberry Pi, or update the code there later.
# Run on the laptop:
#   powershell -ExecutionPolicy Bypass -File pi\copy_to_pi.ps1 -PiHost nico@adaptive-pi.local
#
# First run: pauses the laptop's background tasks, then copies code, .env, the
# Spotify token and all data. Only one machine may log and send check-ins.
# Later runs: only copy code. The Pi's own data and settings are never touched.
#
#   ... -ReplaceData   overwrite the Pi's data with the laptop's (the Pi keeps a backup)
#   ... -LaptopOn      go back: switch the laptop's tasks on again (no -PiHost needed)
#
# The laptop tasks are disabled, not removed, so going back is one command.
# It asks for the Pi password three times (check, copy, unpack).
param([string]$PiHost, [switch]$ReplaceData, [switch]$LaptopOn)

$ErrorActionPreference = "Stop"
$root = Split-Path $PSScriptRoot -Parent
Set-Location $root
$python = Join-Path $root ".venv\Scripts\python.exe"

function Get-MusicTasks { @(Get-ScheduledTask -TaskName "AdaptiveMusic-*" -ErrorAction SilentlyContinue) }

function Enable-Laptop {
    foreach ($t in Get-MusicTasks) {
        Enable-ScheduledTask -TaskName $t.TaskName | Out-Null
        Start-ScheduledTask -TaskName $t.TaskName
        Write-Host "Laptop: started $($t.TaskName)"
    }
}

function Disable-Laptop {
    foreach ($t in Get-MusicTasks) {
        Stop-ScheduledTask -TaskName $t.TaskName
        Disable-ScheduledTask -TaskName $t.TaskName | Out-Null
        Write-Host "Laptop: paused $($t.TaskName)"
    }
    Start-Sleep -Seconds 2
    # Nothing may still be writing to the database while we copy it.
    # Only this project's own background scripts are stopped.
    $mine = { @(Get-CimInstance Win32_Process -Filter "Name='pythonw.exe'" |
        Where-Object { $_.CommandLine -like "*$root*" }) }
    & $mine | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
    Start-Sleep -Seconds 1
    $left = @(& $mine)
    if ($left.Count) { throw "Still running: $($left.ProcessId -join ', '). Close it and try again." }
}

if ($LaptopOn) {
    Enable-Laptop
    Write-Host "If the Pi is still running, stop it there: sudo systemctl disable --now adaptive-music-logger adaptive-music-checkin adaptive-music-heart adaptive-music-context"
    exit
}
if (-not $PiHost) { Write-Host "Add: -PiHost nico@adaptive-pi.local"; exit 1 }

$code = @("common.py", "logger.py", "events.py", "checkin.py", "phone_checkin.py", "wanted.py",
          "boost.py", "pairs.py", "history.py", "context.py", "heart_import.py", "check_auth.py",
          "requirements.txt", "README.md", "CLAUDE.md", "docs\checkin.html",
          "pi\setup.sh", "pi\receive.sh", "pi\snapshot.sh")
$missing = @($code + ".env" + ".cache" | Where-Object { -not (Test-Path $_) })
if ($missing.Count) { Write-Host "Missing: $($missing -join ', ')"; exit 1 }

Write-Host "1/3 Checking the Pi"
$answer = ssh $PiHost "test -e adaptive-music/data/listening.db && echo has-data || echo no-data"
if ($LASTEXITCODE -ne 0) { Write-Host "Could not reach $PiHost. Nothing was changed."; exit 1 }
$moving = $ReplaceData -or ("$answer" -match "no-data")

$stage = Join-Path $env:TEMP "adaptive-music-stage"
$bundle = Join-Path $env:TEMP "adaptive-music-bundle.tgz"
$paused = $false
try {
    if (Test-Path $stage) { Remove-Item $stage -Recurse -Force }
    foreach ($f in $code) {
        $to = Join-Path "$stage\code" $f
        New-Item -ItemType Directory -Force (Split-Path $to) | Out-Null
        Copy-Item $f $to
    }
    if ($moving) {
        $paused = $true
        Disable-Laptop
        New-Item -ItemType Directory -Force "$stage\first\data" | Out-Null
        Copy-Item ".env", ".cache" "$stage\first\"
        # Settings and "where was I" markers, not the laptop's logs.
        Get-ChildItem "data" -Filter "*.txt" -File | Copy-Item -Destination "$stage\first\data\"
        if (Test-Path "data\health_inbox") { Copy-Item "data\health_inbox" "$stage\first\data\" -Recurse }
        # SQLite's own backup gives one complete file (including the -wal part).
        & $python -c "import sqlite3,sys; a=sqlite3.connect(sys.argv[1]); b=sqlite3.connect(sys.argv[2]); a.backup(b); b.close(); a.close()" "data\listening.db" "$stage\first\data\listening.db"
        if ($LASTEXITCODE -ne 0) { throw "Could not copy the database." }
    }
    & "$env:SystemRoot\System32\tar.exe" -czf $bundle -C $stage .
    if ($LASTEXITCODE -ne 0) { throw "Could not pack the files." }

    Write-Host "2/3 Copying"
    scp $bundle "${PiHost}:adaptive-music-bundle.tgz"
    if ($LASTEXITCODE -ne 0) { throw "Copying failed." }

    Write-Host "3/3 Unpacking"
    $flag = if ($ReplaceData) { "replace-data" } else { "keep-data" }
    ssh -t $PiHost "umask 077; rm -rf .am-stage; mkdir .am-stage && tar -xzf adaptive-music-bundle.tgz -C .am-stage && rm adaptive-music-bundle.tgz && sed -i 's/\r$//' .am-stage/code/pi/*.sh && bash .am-stage/code/pi/receive.sh $flag"
    if ($LASTEXITCODE -ne 0) { throw "Unpacking on the Pi failed." }
} catch {
    Write-Host "FAILED: $_"
    if ($paused) { Write-Host "Switching the laptop back on."; Enable-Laptop }
    exit 1
} finally {
    # These temporary copies contain your keys.
    Remove-Item $stage -Recurse -Force -ErrorAction SilentlyContinue
    Remove-Item $bundle -Force -ErrorAction SilentlyContinue
}

Write-Host ""
Write-Host "Copied. Now start it on the Pi:"
Write-Host "    ssh -t $PiHost 'bash adaptive-music/pi/setup.sh'"
if ($moving) { Write-Host "Nothing is logging until you do. To go back: pi\copy_to_pi.ps1 -LaptopOn" }
