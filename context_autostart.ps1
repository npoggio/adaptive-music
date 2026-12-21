# Collect place/activity events from the iPhone Shortcuts automatically at logon.
#
#   powershell -ExecutionPolicy Bypass -File context_autostart.ps1              install + start
#   powershell -ExecutionPolicy Bypass -File context_autostart.ps1 -Uninstall   remove
#
# Runs "context.py --watch" with pythonw from .venv (no window). It reads the
# Shortcut events from ntfy once a minute (ntfy keeps them 12 hours, so the
# laptop can be off for a while) and stores them in data\listening.db.
# Log: data\context.log. Needs NTFY_TOPIC in .env (autostart.ps1 adds it).
# No firewall rule needed: the laptop only talks out to ntfy.
param([switch]$Uninstall)

$root = $PSScriptRoot
$name = "AdaptiveMusic-Context"
$pythonw = Join-Path $root ".venv\Scripts\pythonw.exe"

if (Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue) {
    Stop-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue
    Unregister-ScheduledTask -TaskName $name -Confirm:$false
}
if ($Uninstall) { Write-Host "Removed $name."; exit }

if (-not (Test-Path $pythonw)) {
    Write-Error "Not found: $pythonw. Create the venv first (python -m venv .venv)."
    exit 1
}

$script = Join-Path $root "context.py"
$action = New-ScheduledTaskAction -Execute $pythonw -Argument "`"$script`" --watch" -WorkingDirectory $root
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
$settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable `
    -ExecutionTimeLimit ([TimeSpan]::Zero) `
    -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) `
    -MultipleInstances IgnoreNew
Register-ScheduledTask -TaskName $name -Action $action -Trigger $trigger `
    -Settings $settings -Description "Adaptive Music: context.py --watch" | Out-Null
Start-ScheduledTask -TaskName $name
Write-Host "Installed and started $name. Log: data\context.log"
