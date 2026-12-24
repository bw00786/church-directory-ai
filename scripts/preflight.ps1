# Read-only pre-service check of the Church Production Director.
#
# Asks the running backend what is working and prints it. It moves no camera,
# makes no cut, does not start or stop the stream, and changes no mixer
# setting or slide. Run it about 20 minutes before the service.
#
#   .\scripts\preflight.ps1            # the backend on this PC
#   .\scripts\preflight.ps1 -Deep      # also one short test inference
#   .\scripts\preflight.ps1 -Json      # raw answers, for a file
#
# The API key is read from the API_KEY environment variable of this window.
# Set it without showing it on the screen:
#   $env:API_KEY = [System.Net.NetworkCredential]::new('', (Read-Host "API key" -AsSecureString)).Password
# It is not taken as a parameter, so it does not end up in the command history.
#
# Exit code: 0 passed, 1 warnings, 2 a required check failed, 3 no answer.

param(
    [string]$Url = "http://127.0.0.1:8000",
    [switch]$Deep,
    [switch]$Json
)

$repoRoot = Split-Path -Parent $PSScriptRoot
$python = Join-Path $repoRoot "backend\venv\Scripts\python.exe"
if (-not (Test-Path $python)) {
    $python = Join-Path $repoRoot ".venv\Scripts\python.exe"
}
if (-not (Test-Path $python)) {
    throw "Backend Python virtual environment not found."
}

$arguments = @((Join-Path $repoRoot "backend\scripts\preflight.py"), "--url", $Url)
if ($Deep) { $arguments += "--deep" }
if ($Json) { $arguments += "--json" }

& $python @arguments
exit $LASTEXITCODE
