@echo off
cd /d "%~dp0"
echo Force-killing all CrDeckBasInspector processes...
powershell -NoProfile -ExecutionPolicy Bypass -Command "$procs = Get-CimInstance Win32_Process | Where-Object { ($_.CommandLine -match 'CrDeckBasInspector' -or $_.ExecutablePath -match 'CrDeckBasInspector') -and $_.Name -in @('python.exe','pythonw.exe','QtWebEngineProcess.exe','chrome.exe','chromium.exe','mediamtx.exe') }; $ids = @($procs | ForEach-Object { $_.ProcessId }); $kids = Get-CimInstance Win32_Process | Where-Object { $ids -contains $_.ParentProcessId -and $_.Name -in @('python.exe','pythonw.exe') }; $all = @($procs) + @($kids) | Sort-Object ProcessId -Unique; $all | ForEach-Object { Write-Host ('[kill] PID' + $_.ProcessId + '  ' + $_.Name); Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }; Write-Host 'Done.'"
rem A stop without OFF (pill still on, app killed or machine rebooted) leaves
rem the exit-node route in Tailscale's saved prefs: this PC keeps offering
rem itself as an exit node while it no longer forwards. Clear it here, so
rem nothing of the chain stays advertised while the project is stopped.
echo Clearing the Tailscale exit-node route (0.0.0.0/0, ::/0)...
powershell -NoProfile -ExecutionPolicy Bypass -Command "$ts = 'C:\Program Files\Tailscale\tailscale.exe'; $onPath = Get-Command tailscale -ErrorAction SilentlyContinue; if ($onPath) { $ts = $onPath.Source }; if (-not (Test-Path -LiteralPath $ts)) { Write-Host '[ts-route] tailscale CLI not found: exit-node route NOT cleared'; exit 0 }; function Get-ExitRoutes { param($ts) $raw = ''; try { $raw = (& $ts debug prefs 2>$null | Out-String); if ($LASTEXITCODE -ne 0 -or [string]::IsNullOrWhiteSpace($raw)) { return $null }; $list = ($raw | ConvertFrom-Json -ErrorAction Stop).AdvertiseRoutes } catch { return $null }; return ,@($list | ForEach-Object { if ($_ -is [string]) { $_ } elseif ($_.Route) { [string]$_.Route } }) }; $before = Get-ExitRoutes $ts; if ($before -eq $null) { Write-Host '[ts-route] tailscale did not answer: exit-node route NOT cleared'; exit 0 }; if (($before -contains '0.0.0.0/0') -or ($before -contains '::/0')) { $msg = (& $ts set --advertise-exit-node=false 2>&1 | Out-String).Trim(); $after = Get-ExitRoutes $ts; if ($after -eq $null) { Write-Host ('[ts-route] run but UNVERIFIED (tailscale did not answer afterwards). ' + $msg) } elseif (($after -contains '0.0.0.0/0') -or ($after -contains '::/0')) { Write-Host ('[ts-route] FAILED: exit-node route still advertised. ' + $msg) } else { Write-Host '[ts-route] exit-node route cleared' } } else { Write-Host '[ts-route] nothing to clear: no exit-node route advertised' }"
rem The same unclean exit leaves the tailnet's restricted resolvers pointing
rem at this PC, while the DoH forwarder that answered them is gone with the
rem app. Only entries pointing at this PC's Tailscale address are removed.
echo Clearing the Tailscale split-DNS entries that point at this PC...
set "PY=python"
if exist ".venv\Scripts\python.exe" set "PY=.venv\Scripts\python.exe"
"%PY%" clear_ts_split_dns.py
echo Done.
pause
