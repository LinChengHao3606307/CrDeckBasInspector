# Run as administrator: firewall rules used by the app.
#   - inbound TCP 1935 for the phone stream
#   - inbound UDP/TCP 53 for the DoH forwarder (pythonw.exe) serving the
#     phone's split-DNS queries over the tailnet
$identity = [Security.Principal.WindowsIdentity]::GetCurrent()
$principal = New-Object Security.Principal.WindowsPrincipal($identity)
if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    Write-Host "Please right-click this script and choose 'Run as administrator'." -ForegroundColor Yellow
    pause
    exit 1
}

$ruleName = "CrDeckInspector RTMP 1935"
if (Get-NetFirewallRule -DisplayName $ruleName -ErrorAction SilentlyContinue) {
    Write-Host "Firewall rule already exists: $ruleName" -ForegroundColor Green
} else {
    New-NetFirewallRule -DisplayName $ruleName -Direction Inbound -Action Allow `
        -Protocol TCP -LocalPort 1935 -Profile Any | Out-Null
    Write-Host "Allowed inbound TCP 1935 ($ruleName)" -ForegroundColor Green
}

$pythonw = Join-Path $PSScriptRoot ".venv\Scripts\pythonw.exe"
foreach ($proto in "UDP", "TCP") {
    $dnsRule = "CrDeckInspector DNS 53 $proto"
    if (Get-NetFirewallRule -DisplayName $dnsRule -ErrorAction SilentlyContinue) {
        Write-Host "Firewall rule already exists: $dnsRule" -ForegroundColor Green
    } elseif (Test-Path $pythonw) {
        New-NetFirewallRule -DisplayName $dnsRule -Direction Inbound -Action Allow `
            -Program $pythonw -Protocol $proto -LocalPort 53 -Profile Any | Out-Null
        Write-Host "Allowed inbound $proto 53 for pythonw ($dnsRule)" -ForegroundColor Green
    } else {
        Write-Host "Skipped $dnsRule (pythonw not found at $pythonw)" -ForegroundColor Yellow
    }
}

pause
