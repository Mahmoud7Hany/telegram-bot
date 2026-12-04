@echo off
cd /d "%~dp0"
if not exist "%~dp0launcher.ps1" (
  echo Please extract the whole zip first: right-click the zip, Extract All, then open Start-Bot.bat from the new folder.
  pause
  exit /b 1
)
powershell.exe -NoProfile -ExecutionPolicy Bypass -Command "Get-ChildItem -LiteralPath '%~dp0' -Recurse | Unblock-File" >nul 2>&1
start "" powershell.exe -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -STA -File "%~dp0launcher.ps1"
