@echo off
REM Installs the runtime environment and the virtual-adapter tool set.
REM Safe to re-run: existing parts are detected and skipped.
setlocal
cd /d "%~dp0"

echo [1/5] Checking prerequisites...
where tailscale >nul 2>nul
if errorlevel 1 (
    echo   WARNING: tailscale CLI not found in PATH. Install Tailscale and log in
    echo   first; the app still installs, but phone-over-tailnet features need it.
) else (
    echo   Tailscale CLI found.
)

echo [2/5] Checking Python venv...
if exist ".venv\Scripts\python.exe" (
    echo   .venv already present.
) else (
    echo   Creating .venv with system Python...
    py -3 -m venv .venv 2>nul || python -m venv .venv
    if not exist ".venv\Scripts\python.exe" (
        echo   FAILED: no usable Python 3 found. Install python.org 3.x first.
        goto :fail
    )
)

echo [3/5] Installing Python dependencies...
".venv\Scripts\python.exe" -m pip install -r requirements.txt
if errorlevel 1 goto :fail

echo [4/5] Installing virtual adapter tools (mihomo conductor, mirrors + fallback)...
".venv\Scripts\python.exe" -c "import sys, vpn_tun; ok, msg = vpn_tun.install_tools(); print(msg); sys.exit(0 if ok else 1)"
if errorlevel 1 goto :fail

echo [5/5] Firewall rule for RTMP 1935 (a UAC prompt will appear)...
powershell -NoProfile -Command "Start-Process powershell -Verb RunAs -Wait -ArgumentList '-NoProfile','-ExecutionPolicy','Bypass','-File','%~dp0allow_firewall.ps1'"

echo.
echo Install finished. Run run.bat to start the app.
echo.
echo Before using the network-proxy pill you also need:
echo   1. Tailscale installed and logged in (tailscale up).
echo   2. A local SOCKS5-capable proxy running (clash / mihomo / v2ray / sing-box
echo      ...). The app auto-detects ports 7890, 7897, 1080, 10808, 2080; any
echo      other port can be typed into the VPN port box.
echo   3. Optional but recommended: put a Tailscale API token into config.json
echo      as "tailscale_api_token" so the app approves the exit node and writes
echo      the tailnet split-DNS automatically. Without it, follow the one-time
echo      admin-console steps in DNS_SETUP.md.
pause
exit /b 0

:fail
echo.
echo Install FAILED - see messages above.
pause
exit /b 1
