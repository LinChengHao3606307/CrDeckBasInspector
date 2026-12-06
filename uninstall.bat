@echo off
REM Uninstalls the app: stops it, tears down the virtual adapter and the
REM exit-node leftovers it wrote, removes installed parts.
REM Kept (user data): config.json, recordings/, profile/, tools\mediamtx.
setlocal
cd /d "%~dp0"

echo [1/4] Stopping the app and receiver...
call stop.bat

echo [2/4] Tearing down the virtual adapter (a UAC prompt will appear)...
if exist ".venv\Scripts\python.exe" (
    ".venv\Scripts\python.exe" -c "import vpn_tun; ok, msg = vpn_tun.teardown(); print(msg)"
)

echo [3/4] Removing DNS firewall rules (a UAC prompt will appear)...
if exist ".venv\Scripts\python.exe" (
    ".venv\Scripts\python.exe" -c "import vpn_tun; print(vpn_tun.write_firewall_cleanup_script() or 'cannot write script')"
)
if exist "remove_dns_firewall.ps1" (
    powershell -NoProfile -Command "Start-Process powershell -Verb RunAs -Wait -ArgumentList '-NoProfile','-ExecutionPolicy','Bypass','-File','%~dp0remove_dns_firewall.ps1'"
)

echo [4/4] Removing installed parts...
if exist "tools\tun2socks" rmdir /s /q "tools\tun2socks"
if exist "tools\conductor" rmdir /s /q "tools\conductor"
if exist "vpn_tun_state.json" del /q "vpn_tun_state.json"
if exist "vpn_tun_escape_ips.txt" del /q "vpn_tun_escape_ips.txt"
if exist "vpn_tun_escape_history.txt" del /q "vpn_tun_escape_history.txt"
if exist "conductor.log" del /q "conductor.log"
if exist "setup_vpn_tun_result.txt" del /q "setup_vpn_tun_result.txt"
if exist "force_clean_result.txt" del /q "force_clean_result.txt"
if exist "dns_forwarder.log" del /q "dns_forwarder.log"
if exist "dns_forwarder_status.json" del /q "dns_forwarder_status.json"
if exist "setup_vpn_tun.ps1" del /q "setup_vpn_tun.ps1"
if exist "teardown_vpn_tun.ps1" del /q "teardown_vpn_tun.ps1"
if exist "vpn_tun_watcher.ps1" del /q "vpn_tun_watcher.ps1"
if exist "enable_ts_forwarding.ps1" del /q "enable_ts_forwarding.ps1"
if exist "remove_dns_firewall.ps1" del /q "remove_dns_firewall.ps1"
if exist ".venv" rmdir /s /q ".venv"
if exist "__pycache__" rmdir /s /q "__pycache__"

echo.
echo Uninstall finished. Kept user data: config.json, recordings, profile, tools\mediamtx.
echo Note: stop.bat already cleared this machine's exit-node advertisement and the
echo   tailnet split-DNS entries pointing at this PC (token-based). A split-DNS
echo   nameserver added manually in the admin console is left; remove it there.
echo Note: declining a UAC above leaves the pill chain running; toggle OFF in the
echo   app (or re-run this uninstall) to tear it down.
pause
exit /b 0
