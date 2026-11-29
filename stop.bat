@echo off
cd /d "%~dp0"
echo Force-killing all CrDeckBasInspector processes...
powershell -NoProfile -ExecutionPolicy Bypass -Command "$me=$PID; Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -match 'CrDeckBasInspector' -and $_.ProcessId -ne $me -and $_.Name -in @('python.exe','pythonw.exe','QtWebEngineProcess.exe','chrome.exe','chromium.exe') } | ForEach-Object { Write-Host ('[kill] PID' + $_.ProcessId + '  ' + $_.Name); Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }"
echo Done.
pause
