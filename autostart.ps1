# Start the Spotify logger and check-ins automatically at logon.
#
#   powershell -ExecutionPolicy Bypass -File autostart.ps1              logger + phone check-ins
#   powershell -ExecutionPolicy Bypass -File autostart.ps1 -Popup       logger + PC popup check-ins
#   powershell -ExecutionPolicy Bypass -File autostart.ps1 -Uninstall   remove everything
#
# Phone check-ins go to the ntfy app on your iPhone (and Apple Watch). The
# first run adds a random NTFY_TOPIC to .env and prints it so you can
# subscribe in the app.
#
# Everything runs with pythonw.exe from .venv, so no console window appears.
# Logs: data\logger.log, data\phone_checkin.log, data\checkin.log.
# If a script crashes, Task Scheduler restarts it after one minute.
param([switch]$Uninstall, [switch]$Popup)

$root = $PSScriptRoot
$pythonw = Join-Path $root ".venv\Scripts\pythonw.exe"
$allTasks = @("AdaptiveMusic-Logger", "AdaptiveMusic-Checkin", "AdaptiveMusic-PhoneCheckin")

foreach ($name in $allTasks) {
    if (Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue) {
        Stop-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue
        Unregister-ScheduledTask -TaskName $name -Confirm:$false
    }
}
if ($Uninstall) { Write-Host "Removed all Adaptive Music tasks."; exit }

if (-not (Test-Path $pythonw)) {
    Write-Error "Not found: $pythonw. Create the venv first (python -m venv .venv)."
    exit 1
}

$tasks = [ordered]@{ "AdaptiveMusic-Logger" = "logger.py" }
if ($Popup) {
    $tasks["AdaptiveMusic-Checkin"] = "checkin.py"
} else {
    $tasks["AdaptiveMusic-PhoneCheckin"] = "phone_checkin.py"
    # Make sure .env has a phone topic. Random, because anyone who knows a
    # ntfy topic name can read it.
    $envFile = Join-Path $root ".env"
    $topicLine = Select-String -Path $envFile -Pattern '^NTFY_TOPIC=' -ErrorAction SilentlyContinue
    if (-not $topicLine) {
        $chars = (48..57) + (97..122)
        $suffix = -join (1..20 | ForEach-Object { [char]($chars | Get-Random) })
        Add-Content -Path $envFile -Value "`nNTFY_TOPIC=adaptive-music-$suffix"
        $topicLine = Select-String -Path $envFile -Pattern '^NTFY_TOPIC='
    }
    $topic = $topicLine.Line.Split("=", 2)[1].Trim()
}

foreach ($name in $tasks.Keys) {
    $script = Join-Path $root $tasks[$name]
    $action = New-ScheduledTaskAction -Execute $pythonw -Argument "`"$script`"" -WorkingDirectory $root
    $trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
    $settings = New-ScheduledTaskSettingsSet `
        -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable `
        -ExecutionTimeLimit ([TimeSpan]::Zero) `
        -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) `
        -MultipleInstances IgnoreNew
    Register-ScheduledTask -TaskName $name -Action $action -Trigger $trigger `
        -Settings $settings -Description "Adaptive Music: $($tasks[$name])" | Out-Null
    Start-ScheduledTask -TaskName $name
    Write-Host "Installed and started $name"
}

if (-not $Popup) {
    Write-Host ""
    Write-Host "In the ntfy iPhone app, subscribe to this topic:"
    Write-Host ""
    Write-Host "    $topic"
    Write-Host ""
    Write-Host "Then test:  .venv\Scripts\python phone_checkin.py --test"
}
