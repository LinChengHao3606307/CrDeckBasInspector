@echo off
cd /d "%~dp0"
echo Force-killing all CrDeckBasInspector processes...
powershell -NoProfile -ExecutionPolicy Bypass -Command "$procs = Get-CimInstance Win32_Process | Where-Object { ($_.CommandLine -match 'CrDeckBasInspector' -or $_.ExecutablePath -match 'CrDeckBasInspector') -and $_.Name -in @('python.exe','pythonw.exe','QtWebEngineProcess.exe','chrome.exe','chromium.exe') }; $ids = @($procs | ForEach-Object { $_.ProcessId }); $kids = Get-CimInstance Win32_Process | Where-Object { $ids -contains $_.ParentProcessId -and $_.Name -in @('python.exe','pythonw.exe') }; $all = @($procs) + @($kids) | Sort-Object ProcessId -Unique; $all | ForEach-Object { Write-Host ('[kill] PID' + $_.ProcessId + '  ' + $_.Name); Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }; Write-Host 'Done.'"
echo Done.
pause
