# ChainVerifier - resident verification service for the Surface.
#
# The PC's app calls /check after turning the proxy chain ON. This service
# makes sure the Surface's exit node points at the PC, then really browses
# a list of common external sites. Only when every request succeeds does
# the PC's pill turn green. Deployed once by deploy_surface_verifier.ps1;
# runs at boot as SYSTEM.
#
# Architecture note: every endpoint answers INSTANTLY. The actual browsing
# runs in a background runspace and lands in last_result.json, fetched via
# /result. A single-threaded listener that browses inside the request
# handler wedges /ping behind a slow /check - never do that.
#
# Endpoints (bound to the Tailscale IP only, so tailnet-only):
#   GET /ping          -> {"ok":true,"service":"ChainVerifier"} liveness
#   GET /check?rounds=N-> {"started":true} or {"started":false,"busy":true}
#                         N = 1..5 (default 1); kicks off the background run
#   GET /result        -> {"ok":bool|null,"epoch":unixtime,"results":[...]}
#                         ok=null means no finished run yet

$ErrorActionPreference = 'Continue'
$TailscaleIp = '100.86.130.121'      # this machine's Tailscale IP
$ExitNodeIp = '100.95.223.59'        # the PC (dualv100gpuwindowsworkstation)
$Port = 8442
$Dir = 'C:\chain-verifier'
$ResultPath = Join-Path $Dir 'last_result.json'
$RunningPath = Join-Path $Dir 'running.flg'
$Sites = @(
    'https://www.google.com',
    'https://www.youtube.com',
    'https://github.com',
    'https://x.com',
    'https://www.facebook.com',
    'https://www.wikipedia.org',
    'https://chatgpt.com',
    'https://www.cloudflare.com',
    'https://www.apple.com',
    'https://www.microsoft.com',
    'https://www.amazon.com',
    'https://www.reddit.com'
)

$tsCli = 'C:\Program Files\Tailscale\tailscale.exe'
if (-not (Test-Path $tsCli)) {
    $cmd = Get-Command tailscale.exe -ErrorAction SilentlyContinue
    if ($cmd) { $tsCli = $cmd.Source } else { $tsCli = '' }
}
$curlExe = 'C:\Windows\System32\curl.exe'
if (-not (Test-Path $curlExe)) {
    $cmd2 = Get-Command curl.exe -ErrorAction SilentlyContinue
    if ($cmd2) { $curlExe = $cmd2.Source } else { $curlExe = '' }
}

# The exit-node preference persists; re-assert it once per boot and wait
# for the tunnel to settle so the first measurement is honest.
if ($tsCli) {
    $null = & $tsCli set "--exit-node=$ExitNodeIp" 2>$null
    $deadline = (Get-Date).AddSeconds(20)
    while ((Get-Date) -lt $deadline) {
        $null = & $tsCli ping --c 1 --timeout 2s $ExitNodeIp 2>$null
        if ($LASTEXITCODE -eq 0) { break }
        Start-Sleep -Seconds 2
    }
}

# Background worker body (runs in its own runspace; never blocks /ping).
# Requests go through curl.exe, NOT Invoke-WebRequest: PS 5.1's cmdlet
# hangs forever past -TimeoutSec on some sites under SYSTEM (observed on
# youtube.com); curl's --max-time bounds DNS+connect+TLS+transfer whole.
$checkBody = {
    param($rounds, $sites, $resultPath, $runningPath, $tsCli, $exitNodeIp,
          $curlExe)
    $null = & $tsCli set "--exit-node=$exitNodeIp" 2>$null
    $deadline = (Get-Date).AddSeconds(20)
    while ((Get-Date) -lt $deadline) {
        $null = & $tsCli ping --c 1 --timeout 2s $exitNodeIp 2>$null
        if ($LASTEXITCODE -eq 0) { break }
        Start-Sleep -Seconds 2
    }
    Start-Sleep -Seconds 3
    $results = @()
    $allOk = $true
    for ($r = 1; $r -le $rounds; $r++) {
        foreach ($site in $sites) {
            $sw = [System.Diagnostics.Stopwatch]::StartNew()
            $ok = $false; $status = 0; $err = ''
            $attempts = 0
            # One retry per site: the exit node drops connections
            # occasionally (observed flapping); a transient reset that
            # succeeds on the second try is how a human "it works"
            # experience behaves. Two fails = genuinely unreachable.
            while (-not $ok -and $attempts -lt 2) {
                $attempts++
                if ($attempts -gt 1) { Start-Sleep -Seconds 1 }
                $code = ''
                try {
                    $code = & $curlExe -s -o NUL -w '%{http_code}' `
                        --max-time 12 --max-redirs 5 -L $site 2>$null
                    $rc = $LASTEXITCODE
                    if ($rc -eq 0 -and $code -match '^\d{3}$') {
                        $status = [int]$code
                        # Got an HTTP status through the chain =
                        # connectivity proven. A 4xx/5xx is the SITE
                        # refusing the node's shared IP (bot shields),
                        # not a chain failure.
                        $ok = $true
                        $err = ''
                    } else {
                        $err = 'curl exit ' + $rc
                    }
                } catch {
                    $err = $_.Exception.Message
                }
            }
            $sw.Stop()
            if (-not $ok) { $allOk = $false }
            $results += @{
                round = $r; site = $site; ok = $ok; status = $status
                ms = $sw.ElapsedMilliseconds; error = $err; attempts = $attempts
            }
        }
    }
    $json = @{
        ok = $allOk; total = $results.Count; rounds = $rounds
        epoch = [DateTimeOffset]::UtcNow.ToUnixTimeSeconds()
        results = $results
    } | ConvertTo-Json -Depth 4 -Compress
    Set-Content -Path ($resultPath + '.tmp') -Value $json -Encoding UTF8
    Move-Item -Force ($resultPath + '.tmp') $resultPath
    Remove-Item $runningPath -Force -ErrorAction SilentlyContinue
}
$checkBodyString = $checkBody.ToString()

function Send-Json($ctx, [int]$code, [string]$json) {
    $bytes = [Text.Encoding]::UTF8.GetBytes($json)
    $ctx.Response.StatusCode = $code
    $ctx.Response.ContentType = 'application/json'
    $ctx.Response.ContentLength64 = $bytes.Length
    try {
        $ctx.Response.OutputStream.Write($bytes, 0, $bytes.Length)
        $ctx.Response.OutputStream.Close()
    } catch { }
}

$listener = New-Object System.Net.HttpListener
$listener.Prefixes.Add("http://$TailscaleIp`:$Port/")
$listener.Start()

while ($listener.IsListening) {
    $ctx = $listener.GetContext()
    try {
        $path = $ctx.Request.Url.AbsolutePath
        if ($path -eq '/ping' -or $path -like '/ping/*') {
            Send-Json $ctx 200 '{"ok":true,"service":"ChainVerifier"}'
            continue
        }
        if ($path -eq '/result' -or $path -like '/result/*') {
            if (Test-Path $ResultPath) {
                Send-Json $ctx 200 (Get-Content $ResultPath -Raw)
            } else {
                Send-Json $ctx 200 '{"ok":null,"state":"idle","epoch":0}'
            }
            continue
        }
        if ($path -eq '/check' -or $path -like '/check/*') {
            $busy = $false
            if (Test-Path $RunningPath) {
                $startedAt = 0
                try { $startedAt = [long](Get-Content $RunningPath -Raw) } catch { }
                $age = [DateTimeOffset]::UtcNow.ToUnixTimeSeconds() - $startedAt
                if ($age -lt 600) { $busy = $true }
                else {
                    Remove-Item $RunningPath -Force -ErrorAction SilentlyContinue
                }
            }
            if ($busy) {
                Send-Json $ctx 200 '{"started":false,"busy":true}'
                continue
            }
            $rounds = 1
            $rq = $ctx.Request.QueryString['rounds']
            if ($rq -match '^\d+$') { $rounds = [Math]::Min(5, [int]$rq) }
            Set-Content -Path $RunningPath `
                -Value ([string][DateTimeOffset]::UtcNow.ToUnixTimeSeconds()) `
                -Encoding ASCII
            $rs = [runspacefactory]::CreateRunspace()
            $rs.Open()
            $worker = [powershell]::Create()
            $worker.Runspace = $rs
            [void]$worker.AddScript($checkBodyString)
            [void]$worker.AddArgument($rounds)
            [void]$worker.AddArgument($Sites)
            [void]$worker.AddArgument($ResultPath)
            [void]$worker.AddArgument($RunningPath)
            [void]$worker.AddArgument($tsCli)
            [void]$worker.AddArgument($ExitNodeIp)
            [void]$worker.AddArgument($curlExe)
            [void]$worker.BeginInvoke()
            Send-Json $ctx 200 '{"started":true}'
            continue
        }
        Send-Json $ctx 404 '{"ok":false,"error":"not found"}'
    } catch {
        try {
            Send-Json $ctx 500 ('{"ok":false,"error":' +
                ($_.Exception.Message | ConvertTo-Json) + '}')
        } catch { }
    }
}
