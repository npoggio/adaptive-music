# Import Apple Watch heart data automatically at logon.
#
#   powershell -ExecutionPolicy Bypass -File heart_autostart.ps1              install + start
#   powershell -ExecutionPolicy Bypass -File heart_autostart.ps1 -Uninstall   remove
#
# Runs "heart_import.py --watch" with pythonw from .venv (no window). It
# receives Health Auto Export uploads over home Wi-Fi on port 8771 and also
# checks the iCloud Drive export folder every 15 minutes. New samples go to
# data\listening.db. Log: data\heart_import.log.
#
# The first run adds a random HEALTH_TOKEN to .env and prints the URL to put
# in Health Auto Export. Run it once from an admin PowerShell, or run the
# printed firewall command as admin, so the phone can reach the laptop.
# Separate from autostart.ps1 so the two can be installed independently.
param([switch]$Uninstall)

$root = $PSScriptRoot
$name = "AdaptiveMusic-HeartImport"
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

# A random token, so other devices on the network can't add data.
$envFile = Join-Path $root ".env"
if (-not (Select-String -Path $envFile -Pattern '^HEALTH_TOKEN=' -ErrorAction SilentlyContinue)) {
    $chars = (48..57) + (97..122)
    $token = -join (1..24 | ForEach-Object { [char]($chars | Get-Random) })
    Add-Content -Path $envFile -Value "`nHEALTH_TOKEN=$token"
}

# Let the phone reach port 8771 on private (home) networks.
$ruleName = "Adaptive Music heart import"
$firewallCmd = "New-NetFirewallRule -DisplayName `"$ruleName`" -Direction Inbound -Protocol TCP -LocalPort 8771 -Action Allow -Profile Private"
$isAdmin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole(
    [Security.Principal.WindowsBuiltInRole]::Administrator)
$hasRule = Get-NetFirewallRule -DisplayName $ruleName -ErrorAction SilentlyContinue
if (-not $hasRule -and $isAdmin) {
    Invoke-Expression $firewallCmd | Out-Null
    Write-Host "Added firewall rule '$ruleName'."
    $hasRule = $true
}

$script = Join-Path $root "heart_import.py"
$action = New-ScheduledTaskAction -Execute $pythonw -Argument "`"$script`" --watch" -WorkingDirectory $root
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
$settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable `
    -ExecutionTimeLimit ([TimeSpan]::Zero) `
    -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) `
    -MultipleInstances IgnoreNew
Register-ScheduledTask -TaskName $name -Action $action -Trigger $trigger `
    -Settings $settings -Description "Adaptive Music: heart_import.py --watch" | Out-Null
Start-ScheduledTask -TaskName $name
Write-Host "Installed and started $name. Log: data\heart_import.log"
Write-Host ""
Write-Host "In Health Auto Export > Automations > REST API, use this URL:"
Write-Host ""
Write-Host ("    " + (& (Join-Path $root ".venv\Scripts\python.exe") $script --url))
Write-Host ""
if (-not $hasRule) {
    Write-Host "One more step, in an admin PowerShell (so the phone can reach the laptop):"
    Write-Host "    $firewallCmd"
}
