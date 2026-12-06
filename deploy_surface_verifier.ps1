# Deploys ChainVerifier to the Surface. One-time setup; afterwards the
# Surface runs the verifier at every boot and the PC's app calls it for
# the ON gate. Run from the repo root:
#   powershell -ExecutionPolicy Bypass -File .\deploy_surface_verifier.ps1
# The account password is asked interactively and is never written to disk.

param(
    [string]$ComputerName = '100.86.130.121',
    [string]$User = '',
    [string]$LocalIp = '100.86.130.121',
    [int]$Port = 8442
)
$ErrorActionPreference = 'Stop'
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
$verifier = Join-Path $here 'surface_verifier.ps1'
if (-not (Test-Path $verifier)) {
    throw 'surface_verifier.ps1 not found next to this script'
}

# Username can be prefilled via -User 'MicrosoftAccount\<account>'; when
# omitted the credential dialog starts blank. The password is asked
# interactively and is never written to disk.
if ($User) {
    $cred = Get-Credential -UserName $User -Message 'Surface account password'
} else {
    $cred = Get-Credential -Message 'Surface account (user name and password)'
}
$s = New-PSSession -ComputerName $ComputerName -Credential $cred

# 1) Copy the verifier script.
$dest = 'C:\chain-verifier'
Invoke-Command -Session $s -ScriptBlock {
    param($d) New-Item -ItemType Directory -Force -Path $d | Out-Null
} -ArgumentList $dest
Copy-Item -ToSession $s -Path $verifier `
    -Destination (Join-Path $dest 'surface_verifier.ps1') -Force

# 2) Firewall rule + boot task + start now.
Invoke-Command -Session $s -ScriptBlock {
    param($d, $p)
    $script = Join-Path $d 'surface_verifier.ps1'
    if (-not (Get-NetFirewallRule -DisplayName 'ChainVerifier 8442' `
            -ErrorAction SilentlyContinue)) {
        New-NetFirewallRule -DisplayName 'ChainVerifier 8442' `
            -Direction Inbound -Action Allow -Protocol TCP `
            -LocalPort $p | Out-Null
    }
    $action = New-ScheduledTaskAction -Execute 'powershell.exe' `
        -Argument "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$script`""
    $trigger = New-ScheduledTaskTrigger -AtStartup
    $trigger.Delay = 'PT20S'
    $principal = New-ScheduledTaskPrincipal -UserId 'SYSTEM' `
        -LogonType ServiceAccount -RunLevel Highest
    $settings = New-ScheduledTaskSettingsSet `
        -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
        -StartWhenAvailable -RestartCount 3 `
        -RestartInterval (New-TimeSpan -Minutes 1)
    Register-ScheduledTask -TaskName 'ChainVerifier' -Action $action `
        -Trigger $trigger -Principal $principal -Settings $settings `
        -Force | Out-Null
    Start-ScheduledTask -TaskName 'ChainVerifier'
} -ArgumentList $dest, $Port

Remove-PSSession $s

# 3) Wait for the service to answer from the PC.
$base = "http://$LocalIp`:$Port"
$deadline = (Get-Date).AddSeconds(60)
while ((Get-Date) -lt $deadline) {
    try {
        $r = Invoke-RestMethod -Uri "$base/ping" -TimeoutSec 4
        if ($r.ok) {
            Write-Host "DEPLOY-OK: verifier answering at $base/ping"
            exit 0
        }
    } catch { }
    Start-Sleep -Seconds 3
}
Write-Host 'DEPLOY-TIMEOUT: verifier did not answer within 60s'
exit 1
