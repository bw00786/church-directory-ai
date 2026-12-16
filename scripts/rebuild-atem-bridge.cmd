@echo off
rem Double-click launcher for rebuild-atem-bridge.ps1 (bypasses the PowerShell
rem execution policy for this one script). Arguments pass through, e.g.
rem   rebuild-atem-bridge.cmd -Clean -InstallPrereqs
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0rebuild-atem-bridge.ps1" %*
echo.
pause
