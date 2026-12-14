# Registers and runs weekly cleanup of stale Church Production Director logs.

$ErrorActionPreference = "Stop"

$repoRoot = Split-Path -Parent $PSScriptRoot
$backend = Join-Path $repoRoot "backend"
$python = Join-Path $backend "venv\Scripts\python.exe"
$purgeScript = Join-Path $backend "scripts\purge_logs.py"

if (-not (Test-Path $python)) {
    throw "Backend Python virtual environment not found at $python."
}
if (-not (Test-Path $purgeScript)) {
    throw "Log cleanup script not found at $purgeScript."
}

$taskName = "ChurchDirectoryLogPurge"
if (Get-Command Register-ScheduledTask -ErrorAction SilentlyContinue) {
    $action = New-ScheduledTaskAction `
        -Execute $python `
        -Argument "-B `"$purgeScript`"" `
        -WorkingDirectory $backend
    $trigger = New-ScheduledTaskTrigger -Weekly -DaysOfWeek Sunday -At "3:00AM"
    $settings = New-ScheduledTaskSettingsSet `
        -StartWhenAvailable `
        -ExecutionTimeLimit (New-TimeSpan -Minutes 15) `
        -MultipleInstances IgnoreNew
    $principal = New-ScheduledTaskPrincipal `
        -UserId "$env:USERDOMAIN\$env:USERNAME" `
        -LogonType Interactive `
        -RunLevel Limited

    Register-ScheduledTask `
        -TaskName $taskName `
        -Action $action `
        -Trigger $trigger `
        -Settings $settings `
        -Principal $principal `
        -Description "Retain seven days of Church Production Director logs." `
        -Force | Out-Null
} else {
    $scheduler = Get-Command schtasks.exe -ErrorAction Stop
    $taskCommand = '"{0}" -B "{1}"' -f $python, $purgeScript
    & $scheduler.Source /Create /SC WEEKLY /D SUN /ST 03:00 `
        /TN $taskName /TR $taskCommand /F
    if ($LASTEXITCODE -ne 0) {
        throw "Failed to register '$taskName' with schtasks.exe."
    }
}

& $python -B $purgeScript
if ($LASTEXITCODE -ne 0) {
    throw "Initial log cleanup failed with exit code $LASTEXITCODE."
}
Write-Host "Registered '$taskName' for Sundays at 3:00 AM; retained logs are limited to seven days." -ForegroundColor Green
