# Register or unregister the Windows Scheduled Task for zhs_daily.
# Supports both standalone zhs-daily.exe (no Python needed) and source daily.py.
# Kept 100% pure ASCII so Windows PowerShell 5.1 (GBK default) never
# misinterprets UTF-8 byte sequences as smart quotes.
#
# Usage (normal PowerShell, no Admin required):
#   powershell -ExecutionPolicy Bypass -File .\install_task.ps1
#   powershell -ExecutionPolicy Bypass -File .\install_task.ps1 -Time 09:00 -PerCourseMinutes 26
#   powershell -ExecutionPolicy Bypass -File .\install_task.ps1 -RunNow
#   powershell -ExecutionPolicy Bypass -File .\install_task.ps1 -Uninstall

param(
    [string]$TaskName = "ZhihuishuDaily25Min",
    [Alias("At")]
    [string]$Time = "09:00",
    [int]$PerCourseMinutes = 0,
    [int]$RandomDelayMinutes = 15,
    [switch]$RunNow,
    [switch]$Uninstall
)

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $Root

if ($Uninstall) {
    $existing = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    if ($existing) {
        Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
        Write-Host "[OK] Unregistered scheduled task: $TaskName"
    } else {
        Write-Host "[INFO] Scheduled task not found: $TaskName"
    }
    exit 0
}

New-Item -ItemType Directory -Force -Path (Join-Path $Root "logs"), (Join-Path $Root "state") | Out-Null
$configPath = Join-Path $Root "config.yaml"

$exeFull = Join-Path $Root "zhs-daily.exe"
$exeLite = Join-Path $Root "zhs-daily-lite.exe"

$extraArgs = ""
if ($PerCourseMinutes -gt 0) {
    $extraArgs = " --per-course-minutes $PerCourseMinutes"
}

if (Test-Path $exeFull) {
    $exePath = $exeFull
    $argLine = "--config `"$configPath`"$extraArgs --unattended"
} elseif (Test-Path $exeLite) {
    $exePath = $exeLite
    $argLine = "--config `"$configPath`"$extraArgs --unattended"
} else {
    $python = Join-Path $Root ".venv\Scripts\python.exe"
    if (-not (Test-Path $python)) {
        $cmd = Get-Command python -ErrorAction SilentlyContinue
        if (-not $cmd) {
            throw "Neither zhs-daily.exe nor Python was found. Please download the Release .zip (with zhs-daily.exe) or install Python 3.10+."
        }
        $python = $cmd.Source
    }
    $daily = Join-Path $Root "daily.py"
    if (-not (Test-Path $daily)) {
        throw "daily.py not found: $daily"
    }
    $exePath = $python
    $argLine = "`"$daily`" --config `"$configPath`"$extraArgs --unattended"
}

$action = New-ScheduledTaskAction -Execute $exePath -Argument $argLine -WorkingDirectory $Root

if ($RandomDelayMinutes -gt 0) {
    $trigger = New-ScheduledTaskTrigger -Daily -At $Time -RandomDelay (New-TimeSpan -Minutes $RandomDelayMinutes)
} else {
    $trigger = New-ScheduledTaskTrigger -Daily -At $Time
}

$settings = New-ScheduledTaskSettingsSet `
    -StartWhenAvailable `
    -WakeToRun `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -MultipleInstances IgnoreNew `
    -ExecutionTimeLimit (New-TimeSpan -Hours 4) `
    -RestartCount 2 `
    -RestartInterval (New-TimeSpan -Minutes 10)

$userId = if ($env:USERDOMAIN) { "$env:USERDOMAIN\$env:USERNAME" } else { $env:USERNAME }
$principal = New-ScheduledTaskPrincipal -UserId $userId `
    -LogonType Interactive -RunLevel Limited

Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger `
    -Settings $settings -Principal $principal -Force | Out-Null

$targetDesc = if ($PerCourseMinutes -gt 0) { "$PerCourseMinutes min per enabled course" } else { "from config.yaml (default 26 min per enabled course)" }
Write-Host "============================================================"
Write-Host "[OK] Scheduled task registered: $TaskName"
Write-Host "  Schedule Time : Daily at $Time (+ 0~$RandomDelayMinutes min random delay)"
Write-Host "  Daily Target  : $targetDesc"
Write-Host "  Time Limit    : 4 hours"
Write-Host "  Executable    : $exePath"
Write-Host "  Arguments     : $argLine"
Write-Host "  Working Dir   : $Root"
Write-Host "============================================================"
Write-Host ""
Write-Host "Note: Make sure you have logged in via QR code at least once (double-click run_login.bat)."
Write-Host ""
Write-Host "Useful commands:"
Write-Host "  Run now   : Start-ScheduledTask -TaskName `"$TaskName`""
Write-Host "  Check info: Get-ScheduledTaskInfo -TaskName `"$TaskName`""
Write-Host "  Uninstall : powershell -ExecutionPolicy Bypass -File .\install_task.ps1 -Uninstall"

if ($RunNow) {
    Start-ScheduledTask -TaskName $TaskName
    Write-Host "[OK] Task started immediately."
}
