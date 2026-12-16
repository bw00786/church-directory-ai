<#
.SYNOPSIS
    Rebuild (or build from scratch) the native ATEM bridge on a Windows 11 PC,
    restart it and verify it.

.DESCRIPTION
    Runs on any Windows 11 PC with this repository checked out. Steps:

      1. Finds Visual Studio 2022+ (or Build Tools) with the C++ tools and
         loads its developer environment, so cl.exe and midl.exe are on PATH.
         Missing tools are installed with winget when -InstallPrereqs is set.
      2. Checks Git (CMake downloads cpp-httplib and nlohmann/json with it)
         and the installed Blackmagic ATEM Switchers software version, which
         must match the SDK the bridge is compiled against.
      3. Stops a running atem-bridge.exe. If the ATEM is on air it asks first:
         the stream itself keeps going, but livestream alerts fire while the
         bridge is down.
      4. Configures and builds the Release bridge with CMake.
      5. Starts the bridge in its own window and checks /health and
         /stream/diagnostics (livestream telemetry).

    The backend reconnects to the bridge by itself once it is back; it does
    not need restarting. A transcript is written to logs\.

.PARAMETER Clean
    Delete atem-bridge\build first and rebuild from scratch. Use after a
    Visual Studio upgrade, or when CMake reports a generator or cache error.

.PARAMETER InstallPrereqs
    Install missing Visual Studio Build Tools (C++ workload), CMake or Git with
    winget. Needs an internet connection; Windows asks for administrator
    approval.

.PARAMETER NoRestart
    Build only; do not start or verify the bridge.

.PARAMETER Force
    Do not ask before stopping the bridge while the ATEM is on air.

.PARAMETER ExpectedAtemVersion
    The ATEM Switchers software version the vendored SDK interface matches
    (see atem-bridge\README.md). A mismatch is reported as a warning.

.EXAMPLE
    .\scripts\rebuild-atem-bridge.ps1
    Rebuild, restart and verify.

.EXAMPLE
    .\scripts\rebuild-atem-bridge.ps1 -Clean -InstallPrereqs
    First-time setup on a new PC: install tools, build from scratch.
#>

[CmdletBinding()]
param(
    [switch]$Clean,
    [switch]$InstallPrereqs,
    [switch]$NoRestart,
    [switch]$Force,
    [string]$ExpectedAtemVersion = "10.4"
)

$ErrorActionPreference = "Stop"
Set-StrictMode -Version Latest

$repoRoot = Split-Path -Parent $PSScriptRoot
$bridgeDir = Join-Path $repoRoot "atem-bridge"
$buildDir = Join-Path $bridgeDir "build"
$bridgeExe = Join-Path $buildDir "bin\Release\atem-bridge.exe"
$startScript = Join-Path $PSScriptRoot "start-atem-bridge.ps1"
$port = if ($env:ATEM_BRIDGE_PORT) { [int]$env:ATEM_BRIDGE_PORT } else { 8090 }
$bridgeUrl = "http://127.0.0.1:$port"

$logDir = Join-Path $repoRoot "logs"
New-Item -ItemType Directory -Force -Path $logDir | Out-Null
$logFile = Join-Path $logDir ("rebuild-atem-bridge-{0}.log" -f (Get-Date -Format "yyyyMMdd-HHmmss"))
Start-Transcript -Path $logFile | Out-Null

$script:warnings = New-Object System.Collections.Generic.List[string]

function Write-Step([string]$text) { Write-Host ""; Write-Host "==> $text" -ForegroundColor Cyan }
function Write-Ok([string]$text) { Write-Host "    OK   $text" -ForegroundColor Green }
function Write-Warn([string]$text) { Write-Host "    WARN $text" -ForegroundColor Yellow; $script:warnings.Add($text) }
function Stop-WithError([string]$text) {
    Write-Host ""
    Write-Host "FAILED: $text" -ForegroundColor Red
    Write-Host "Log: $logFile" -ForegroundColor Gray
    Stop-Transcript | Out-Null
    exit 1
}

function Test-Winget { return [bool](Get-Command winget -ErrorAction SilentlyContinue) }

function Install-WithWinget([string]$id, [string]$override = "") {
    if (-not (Test-Winget)) {
        Stop-WithError "winget is not available. Install 'App Installer' from the Microsoft Store, or install $id manually."
    }
    Write-Host "    Installing $id with winget (Windows may ask for administrator approval)..." -ForegroundColor Gray
    $wingetArgs = @("install", "--id", $id, "-e", "--accept-package-agreements", "--accept-source-agreements")
    if ($override) { $wingetArgs += @("--override", $override) }
    & winget @wingetArgs
    if ($LASTEXITCODE -ne 0) { Stop-WithError "winget could not install $id (exit code $LASTEXITCODE)." }
}

function Update-PathFromRegistry {
    # Pick up tools installed during this run without opening a new window.
    $machine = [Environment]::GetEnvironmentVariable("Path", "Machine")
    $user = [Environment]::GetEnvironmentVariable("Path", "User")
    $env:Path = "$machine;$user"
}

function Find-VisualStudio {
    $vswhere = Join-Path ${env:ProgramFiles(x86)} "Microsoft Visual Studio\Installer\vswhere.exe"
    if (-not (Test-Path $vswhere)) { return $null }
    $path = & $vswhere -latest -products * -requires Microsoft.VisualStudio.Component.VC.Tools.x86.x64 -property installationPath
    if ($path) { return ($path | Select-Object -First 1).Trim() }
    return $null
}

function Enter-DevEnvironment([string]$vsPath) {
    $devShell = Join-Path $vsPath "Common7\Tools\Microsoft.VisualStudio.DevShell.dll"
    if (Test-Path $devShell) {
        Import-Module $devShell
        Enter-VsDevShell -VsInstallPath $vsPath -SkipAutomaticLocation -DevCmdArguments "-arch=x64 -host_arch=x64 -no_logo" | Out-Null
        return
    }
    # Fallback: run VsDevCmd.bat and copy its environment into this session.
    $devCmd = Join-Path $vsPath "Common7\Tools\VsDevCmd.bat"
    if (-not (Test-Path $devCmd)) { Stop-WithError "VsDevCmd.bat not found under $vsPath." }
    $dump = cmd /c "`"$devCmd`" -arch=x64 -host_arch=x64 -no_logo && set"
    foreach ($line in $dump) {
        if ($line -match '^([^=]+)=(.*)$') { Set-Item -Path "Env:$($Matches[1])" -Value $Matches[2] }
    }
}

function Get-AtemSwitchersVersion {
    $keys = @(
        "HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\*",
        "HKLM:\SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall\*"
    )
    $entry = Get-ItemProperty $keys -ErrorAction SilentlyContinue |
        Where-Object { $_.PSObject.Properties["DisplayName"] -and $_.DisplayName -like "*ATEM*Switcher*" } |
        Select-Object -First 1
    if ($entry -and $entry.PSObject.Properties["DisplayVersion"]) { return [string]$entry.DisplayVersion }
    return $null
}

function Invoke-BridgeJson([string]$path, [int]$timeoutSec = 3) {
    try {
        return Invoke-RestMethod -Uri "$bridgeUrl$path" -TimeoutSec $timeoutSec -UseBasicParsing
    } catch {
        return $null
    }
}

Write-Host "ATEM bridge rebuild" -ForegroundColor White
Write-Host "  Repository: $repoRoot"
Write-Host "  PC:         $env:COMPUTERNAME"
Write-Host "  Log:        $logFile"

if (-not (Test-Path (Join-Path $bridgeDir "CMakeLists.txt"))) {
    Stop-WithError "atem-bridge\CMakeLists.txt not found. Run this script from the repository's scripts folder."
}

# --- 1. Visual Studio C++ tools ---------------------------------------------
Write-Step "Visual Studio C++ build tools"
$vsPath = Find-VisualStudio
if (-not $vsPath) {
    if ($InstallPrereqs) {
        Install-WithWinget "Microsoft.VisualStudio.2022.BuildTools" `
            "--wait --passive --add Microsoft.VisualStudio.Workload.VCTools --includeRecommended"
        $vsPath = Find-VisualStudio
    }
    if (-not $vsPath) {
        Stop-WithError ("Visual Studio 2022 or later with 'Desktop development with C++' (or Build Tools with the " +
            "C++ workload) was not found. Re-run with -InstallPrereqs, or install it from " +
            "https://visualstudio.microsoft.com/downloads/.")
    }
}
Write-Ok "Found $vsPath"
Enter-DevEnvironment $vsPath
foreach ($tool in @("cl.exe", "midl.exe")) {
    if (-not (Get-Command $tool -ErrorAction SilentlyContinue)) {
        Stop-WithError ("$tool is not available after loading the Visual Studio environment. Open Visual Studio " +
            "Installer, Modify, and add 'Desktop development with C++' including a Windows 11 SDK.")
    }
}
Write-Ok "cl.exe and midl.exe available"

# --- 2. CMake, Git, ATEM software --------------------------------------------
Write-Step "CMake, Git and ATEM software"
$cmake = Join-Path $vsPath "Common7\IDE\CommonExtensions\Microsoft\CMake\CMake\bin\cmake.exe"
if (-not (Test-Path $cmake)) {
    $found = Get-Command cmake -ErrorAction SilentlyContinue
    if (-not $found -and $InstallPrereqs) {
        Install-WithWinget "Kitware.CMake"
        Update-PathFromRegistry
        $found = Get-Command cmake -ErrorAction SilentlyContinue
    }
    if (-not $found) { Stop-WithError "CMake 3.20+ not found. Re-run with -InstallPrereqs or install it from https://cmake.org/download/." }
    $cmake = $found.Source
}
Write-Ok ("CMake: " + ((& $cmake --version | Select-Object -First 1) -replace "cmake version ", ""))

$depsCached = Test-Path (Join-Path $buildDir "_deps")
if (-not (Get-Command git -ErrorAction SilentlyContinue)) {
    if ($InstallPrereqs) {
        Install-WithWinget "Git.Git"
        Update-PathFromRegistry
        Enter-DevEnvironment $vsPath
    }
    if (-not (Get-Command git -ErrorAction SilentlyContinue)) {
        if ($depsCached -and -not $Clean) {
            Write-Warn "Git not found; using the dependencies already downloaded in atem-bridge\build\_deps."
        } else {
            Stop-WithError "Git is required to download the bridge's dependencies. Re-run with -InstallPrereqs or install Git for Windows."
        }
    }
} else {
    Write-Ok "Git available"
}

$atemVersion = Get-AtemSwitchersVersion
if (-not $atemVersion) {
    Write-Warn ("Blackmagic ATEM Switchers software not found. The bridge builds without it but cannot connect " +
        "to the ATEM until it is installed (version $ExpectedAtemVersion).")
} elseif ($atemVersion -notlike "$ExpectedAtemVersion*") {
    Write-Warn ("ATEM Switchers software is $atemVersion but the bridge's SDK interface matches $ExpectedAtemVersion. " +
        "Connecting may fail with 'Failed to create switcher discovery instance' (see atem-bridge\README.md).")
} else {
    Write-Ok "ATEM Switchers software $atemVersion"
}

# --- 3. Stop the running bridge ---------------------------------------------
Write-Step "Stopping the running bridge"
$running = @(Get-Process -Name "atem-bridge" -ErrorAction SilentlyContinue)
if ($running.Count -gt 0) {
    $diag = Invoke-BridgeJson "/stream/diagnostics"
    $onAir = $diag -and $diag.PSObject.Properties["is_streaming"] -and $diag.is_streaming
    if ($onAir -and -not $Force) {
        Write-Host ""
        Write-Host "    The ATEM is ON AIR. The stream keeps running while the bridge is down, but camera" -ForegroundColor Yellow
        Write-Host "    switching from this system stops and livestream alerts will fire until it is back." -ForegroundColor Yellow
        $answer = Read-Host "    Stop the bridge and rebuild now? (y/N)"
        if ($answer -notmatch '^(y|yes)$') { Stop-WithError "Cancelled; the bridge was left running." }
    }
    $running | Stop-Process -Force
    $running | ForEach-Object { $_.WaitForExit(10000) | Out-Null }
    Write-Ok "Stopped atem-bridge.exe (PID $(($running | ForEach-Object { $_.Id }) -join ', '))"
} else {
    Write-Ok "Bridge was not running"
}

# --- 4. Configure and build --------------------------------------------------
Write-Step "Building the bridge (Release)"
if ($Clean -and (Test-Path $buildDir)) {
    Remove-Item -Recurse -Force $buildDir
    Write-Ok "Removed atem-bridge\build"
}
$configureArgs = @("-S", $bridgeDir, "-B", $buildDir)
if (-not (Test-Path (Join-Path $buildDir "CMakeCache.txt"))) { $configureArgs += @("-A", "x64") }
& $cmake @configureArgs
if ($LASTEXITCODE -ne 0) {
    Stop-WithError "CMake configure failed. If it mentions a generator or cache mismatch, re-run with -Clean."
}
& $cmake --build $buildDir --config Release --parallel
if ($LASTEXITCODE -ne 0) { Stop-WithError "Build failed; see the compiler errors above." }
if (-not (Test-Path $bridgeExe)) { Stop-WithError "Build finished but $bridgeExe was not produced." }
$exeInfo = Get-Item $bridgeExe
Write-Ok ("Built {0} ({1:N0} KB, {2})" -f $bridgeExe, ($exeInfo.Length / 1KB), $exeInfo.LastWriteTime)

if ($NoRestart) {
    Write-Step "Done (not restarted: -NoRestart)"
    Write-Host "    Start it with: .\scripts\start-atem-bridge.ps1"
    Stop-Transcript | Out-Null
    exit 0
}

# --- 5. Start and verify -----------------------------------------------------
Write-Step "Starting and verifying the bridge"
Start-Process powershell -WorkingDirectory $repoRoot -ArgumentList @(
    "-NoExit", "-ExecutionPolicy", "Bypass", "-File", "`"$startScript`""
) | Out-Null

$health = $null
$deadline = (Get-Date).AddSeconds(20)
while ((Get-Date) -lt $deadline -and -not $health) {
    Start-Sleep -Milliseconds 500
    $health = Invoke-BridgeJson "/health" 2
}
if (-not $health) { Stop-WithError "The bridge did not answer $bridgeUrl/health within 20 s. Check the bridge window for errors." }
Write-Ok "Bridge answering at $bridgeUrl"

$diag = Invoke-BridgeJson "/stream/diagnostics"
if ($diag -and $diag.PSObject.Properties["supported"]) {
    Write-Ok "Livestream telemetry endpoint present (/stream/diagnostics)"
} else {
    Write-Warn "/stream/diagnostics did not respond: this build may predate livestream telemetry. Pull the latest code and re-run."
}

# The backend calls POST /connect on its own; give it a moment if it is running.
$status = $null
$deadline = (Get-Date).AddSeconds(15)
while ((Get-Date) -lt $deadline) {
    $status = Invoke-BridgeJson "/status" 2
    if ($status -and $status.connected) { break }
    Start-Sleep -Seconds 1
}
if ($status -and $status.connected) {
    Write-Ok "Connected to the ATEM (the backend reconnected it)"
    $diag = Invoke-BridgeJson "/stream/diagnostics"
    if ($diag -and $diag.supported) {
        $key = if ($diag.key_configured) { "stream key set" } else { "NO STREAM KEY" }
        Write-Ok ("Stream: {0}, {1}, service '{2}'" -f $diag.state, $key, $diag.service_name)
        if (-not $diag.key_configured) { Write-Warn "The ATEM has no stream key. Paste it in ATEM Software Control, then File > Save Startup State." }
    }
} else {
    Write-Warn ("The bridge is not connected to the ATEM yet. That is expected if the backend is not running " +
        "(start it with .\scripts\start-all.ps1). Otherwise run 'Troubleshoot ATEM' in the operator UI.")
}

Write-Host ""
if ($script:warnings.Count -gt 0) {
    Write-Host "Finished with $($script:warnings.Count) warning(s):" -ForegroundColor Yellow
    $script:warnings | ForEach-Object { Write-Host "  - $_" -ForegroundColor Yellow }
} else {
    Write-Host "ATEM bridge rebuilt and running." -ForegroundColor Green
}
Write-Host "Log: $logFile" -ForegroundColor Gray
Stop-Transcript | Out-Null
exit 0
