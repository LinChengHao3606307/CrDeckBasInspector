"""Virtual network adapter (ProxyTun) that captures routed traffic through
a local classifier ("the conductor") which sends tailnet clients' flows to
the SOCKS5 proxy (any backend: clash / mihomo / v2ray / sing-box / ...) and
puts this PC's own flows back on the physical adapter.

The conductor is a bundled mihomo build stored under an app-owned exe name
(deckins-conductor.exe), so its process can never be confused with the
user's own proxy backend. Its rendered config is a pure L3 relay: no DNS
module, no fake-ip, no sniffing, no controller. Classification into the
SOCKS upstream (everything else goes DIRECT, bound to the physical
adapter):
- SRC-IP-CIDR rules send flows whose source sits in the tailnet ranges
  (100.64.0.0/10, fd7a:115c:a1e0::/48 - config-overridable). These fire
  only where the OS kernel forwards exit-node packets through the route
  table (Linux iptables style).
- On Windows, tailscaled forwards exit-node traffic in USERSPACE: it
  re-originates each device flow from its own process, so packets entering
  the tunnel carry the hijack source (198.18.0.1), never the device's
  tailnet IP (proven live 2026-12-06 - a Surface fetch logged as
  "198.18.0.1:53196 --> 1.12.12.12:80"). find-process-mode: strict +
  AND((PROCESS-NAME,tailscaled.exe),(NETWORK,TCP)) catches those relayed
  flows; UDP stays DIRECT so WireGuard p2p/DERP are untouched and device
  QUIC falls back to TCP.
Why classification is needed at all: a wintun reader sees bare IP packets
with no ingress metadata, so "came from a tailnet client" must be inferred
from the source address or the owning process. Loopback and LAN never
enter the adapter at all (loopback /8 and the LAN /24 outrank the /1
hijack).

Why this exists: Tailscale exit-node traffic must be steered into the
SOCKS backend (a user-mode "system proxy" cannot capture packets), so a
TUN adapter plus split default routes (0.0.0.0/1 + 128.0.0.0/1, ::/1 +
8000::/1) brings it in. Everything the PC itself sends is captured too -
and the conductor hands it right back to the physical adapter, which is
exactly how it would flow without this app; tailnet clients get the
proxy, local traffic stays native. The proxy's own dials (node servers,
its DIRECT rules for domestic destinations) enter the adapter like any
local flow and are relayed out bound - so the old "domestic dial dies at
the No-Loop block" hole is gone by construction.

Loop prevention (the critical part) - a loop needs the conductor's (or the
proxy's) own outbound to re-enter the classifier; three layers hold:
  1. Interface binding (the primary wall): mihomo's outbound on Windows
     sets IP_UNICAST_IF / IPV6_UNICAST_IF (component/dialer/
     bind_windows.go) - a bound dial routes among the physical adapter's
     routes only, where the hijack routes do not exist. Loopback
     destinations skip binding entirely, so the SOCKS upstream dial never
     touches the route table.
  2. Firewall (fail-closed fallback): an outbound BLOCK rule for the
     conductor's own executable on the ProxyTun interface. If binding
     ever failed on some machine, a re-captured DIRECT dial would die at
     the socket instead of amplifying: nothing is ever echoed back in.
     It deliberately does NOT target the proxy backend, whose dials are
     supposed to enter the adapter and be relayed out.
  3. Pin routes + the watcher (elevated): host routes keep known proxy
     server IPs off the adapter entirely (fewer hops for the backend's
     dials), and the watcher re-pins newly seen server IPs, restarts the
     DNS forwarder, probes real transit through the adapter and rebuilds
     the chain if the conductor is alive but wedged. If the proxy or the
     conductor dies it removes the hijack routes and self-cleans, so a
     crash can never black-hole the machine.

Backend independence is a hard rule: the app only ever connects to the
SOCKS port and asks the OS which process owns it. It never reads a proxy
config file and never calls a proxy's controller API. The conductor has
no controller either.

Everything is session-scoped: routes and firewall rules are ActiveStore
only and the wintun adapter lives inside the conductor process, so a
reboot clears all of it. All helpers are best-effort: they return
(ok, message) and never raise.
"""

from __future__ import annotations

import json
import re
import shutil
import socket
import subprocess
import time
import urllib.request
import zipfile
from pathlib import Path

import dns_forwarder

APP_DIR = Path(__file__).resolve().parent
TOOLS_DIR = APP_DIR / "tools" / "conductor"
# Bundled mihomo build under an app-owned name: its process can never be
# confused with the user's own proxy backend, whatever that backend is.
CONDUCTOR_EXE = TOOLS_DIR / "deckins-conductor.exe"
CONDUCTOR_IMAGE = "deckins-conductor.exe"
LEGACY_TUN2SOCKS_IMAGE = "tun2socks.exe"  # pre-conductor sessions; swept on OFF
CONDUCTOR_CONFIG = TOOLS_DIR / "config.yaml"
RUN_CONDUCTOR_CMD = TOOLS_DIR / "run-conductor.cmd"
# mihomo has no log-file config key and Start-Process redirects truncate on
# every start (a watcher repair would then erase its own evidence), so the
# conductor is started through a launcher .cmd whose >> appends.
CONDUCTOR_LOG = APP_DIR / "conductor.log"
STATE_FILE = APP_DIR / "vpn_tun_state.json"
ESCAPE_FILE = APP_DIR / "vpn_tun_escape_ips.txt"
# Every proxy-server IP ever observed (netstat only), merged into the pin
# set on the next setup: a fresh snapshot misses the nodes the proxy only
# dials later, and each unpinned dial loops through the TUN until the
# watcher pins it — a health-check burst rotating dozens of nodes once
# ballooned tun2socks to gigabytes and wedged the machine's networking.
PINS_HISTORY_FILE = APP_DIR / "vpn_tun_escape_history.txt"
PINS_HISTORY_MAX = 400
# User-configured direct-exclude pins (config.json tunnel_direct_domains):
# domains whose IPs must keep the physical adapter while the chain is ON.
# A flow that enters the tunnel loses its hostname, so the proxy matches it
# by IP and sends domestic destinations to its DIRECT rule - whose dial then
# rides the hijacked default route into the TUN adapter, where the No-Loop
# firewall block kills it (observed 2026-12-06: the local LLM gateway's
# domestic upstreams died with SSL EOF under ON while proxy-node traffic
# stayed fine). Written by the app right before setup (fresh resolution at
# click time), pinned by setup, re-checked by the watcher (~70 s), removed
# by teardown / watcher self-clean / force-clean like every session asset.
DIRECT_PINS_FILE = APP_DIR / "vpn_tun_direct_pins.txt"
# The watcher re-resolves these domains live (CDN answers rotate on the
# SAME resolver within minutes - observed 2026-12-06: ark gave .7.76 at
# click time and .13.31 one minute later; the unpinned member's dial rode
# the TUN and the No-Loop block killed it).
CONFIG_FILE = APP_DIR / "config.json"
SETUP_SCRIPT_NAME = "setup_vpn_tun.ps1"
SETUP_RESULT_FILE = APP_DIR / "setup_vpn_tun_result.txt"
TEARDOWN_SCRIPT_NAME = "teardown_vpn_tun.ps1"
WATCHER_SCRIPT_NAME = "vpn_tun_watcher.ps1"

ADAPTER_NAME = "ProxyTun"
TUN_IPV4 = "198.18.0.1"
TUN_IPV6 = "fd00:1981:8::1"
# Addresses the conductor assigns to the adapter: v4 is mihomo's built-in
# default (198.18.0.1/30 - the custom inet4-address key is gone in current
# builds), v6 is set in the rendered config. The hijack routes' next hops
# point at these two addresses.
TUN_IPV6_PREFIX = "fd00:1981:8::1/126"

# Proxy-agnostic: the local proxy is identified by the port it listens on,
# never by a process name, so any SOCKS5-capable backend works (clash /
# mihomo, v2ray, sing-box, ...). COMMON_PROXY_PORTS is only the probe order
# used when the user leaves the port box empty.
COMMON_PROXY_PORTS = (7890, 7897, 1080, 10808, 2080)

# DNS design (never touch this machine's own resolver): while the adapter is
# up, dns_forwarder.py answers queries for tailnet devices (the phone) over
# DoH through the proxy; the setup script starts it, the watcher restarts it,
# teardown and watcher cleanup kill it. See DNS_SETUP.md. HARD RULE: no
# script here may ever modify adapter DNS servers or Dnscache settings —
# that has twice broken the whole machine's name resolution.
PYTHONW_EXE = APP_DIR / ".venv" / "Scripts" / "pythonw.exe"
FORWARDER_SCRIPT_NAME = "dns_forwarder.py"
FIREWALL_RULE_PREFIX = "CrDeckInspector DNS 53"
FIREWALL_CLEANUP_SCRIPT_NAME = "remove_dns_firewall.ps1"

# Download sources: mirror first (this machine cannot always reach GitHub
# release assets directly), then the original URL. The conductor ships a
# baseline amd64 build so a lesser CPU on another machine still runs it,
# and wintun comes embedded in this build - nothing else to fetch.
CONDUCTOR_VERSION = "v1.19.34"
CONDUCTOR_ZIP_NAME = f"mihomo-windows-amd64-{CONDUCTOR_VERSION}.zip"
CONDUCTOR_URLS = [
    "https://ghproxy.net/https://github.com/MetaCubeX/mihomo/releases/"
    f"download/{CONDUCTOR_VERSION}/{CONDUCTOR_ZIP_NAME}",
    "https://ghfast.top/https://github.com/MetaCubeX/mihomo/releases/"
    f"download/{CONDUCTOR_VERSION}/{CONDUCTOR_ZIP_NAME}",
    f"https://github.com/MetaCubeX/mihomo/releases/download/"
    f"{CONDUCTOR_VERSION}/{CONDUCTOR_ZIP_NAME}",
]

DEFAULT_PROXY_PORT = 7890

# Source-classification ranges: a flow whose source address sits in one of
# these is a tailnet client using this PC as its exit node -> SOCKS backend;
# everything else is this PC's own traffic -> DIRECT on the physical
# adapter. Defaults are Tailscale's fixed ranges (the shared CGNAT block
# and Tailscale's ULA); config.json "tunnel_source_cidrs" overrides them
# for a different overlay VPN, so a backend or overlay swap is a config
# change, not a code change.
DEFAULT_SOURCE_CIDRS = ("100.64.0.0/10", "fd7a:115c:a1e0::/48")

# Windows exit-node relay: tailscaled re-originates every forwarded device
# flow from its own process (userspace forwarding), so the conductor's
# find-process-mode matches this image to steer those flows into the
# upstream SOCKS backend. TCP only - see write_conductor_config.
TAILSCALED_IMAGE = "tailscaled.exe"

_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _run_ps(command: str, timeout: float = 60.0) -> tuple[bool, str]:
    """Run a PowerShell one-liner, return (ok, combined output)."""
    try:
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-Command", command],
            capture_output=True, text=True, errors="ignore",
            timeout=timeout, creationflags=_CREATE_NO_WINDOW,
        )
    except subprocess.TimeoutExpired:
        return False, "powershell timed out"
    except Exception as exc:  # noqa: BLE001 - report anything to the UI
        return False, repr(exc)
    out = ((proc.stdout or "") + (proc.stderr or "")).strip()
    return proc.returncode == 0, out


# ---------------- Tools (the bundled conductor) ----------------

def tools_present() -> bool:
    return CONDUCTOR_EXE.is_file()


def _download(url: str, dest: Path) -> tuple[bool, str]:
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "CrDeckBasInspector"})
        with urllib.request.urlopen(req, timeout=60) as resp, \
                open(dest, "wb") as fh:
            while True:
                chunk = resp.read(65536)
                if not chunk:
                    break
                fh.write(chunk)
    except Exception as exc:  # noqa: BLE001
        try:
            dest.unlink(missing_ok=True)
        except OSError:
            pass
        return False, f"{url} -> {exc!r}"[:200]
    if dest.stat().st_size < 100_000:
        return False, f"{url} -> suspiciously small download"
    return True, str(dest)


def install_tools() -> tuple[bool, str]:
    """Download the conductor (bundled mihomo build) if missing."""
    if tools_present():
        return True, "tools already installed"
    try:
        TOOLS_DIR.mkdir(parents=True, exist_ok=True)
        tmp = TOOLS_DIR / "_download_tmp"
        tmp.mkdir(exist_ok=True)
    except OSError as exc:
        return False, f"cannot create tools dir: {exc}"

    try:
        z1 = tmp / CONDUCTOR_ZIP_NAME
        ok = False
        msg = "no mirrors tried"
        for url in CONDUCTOR_URLS:
            ok, msg = _download(url, z1)
            if not ok:
                continue
            # A size floor alone accepts mirror interstitial pages and other
            # junk; only a real zip with an exe inside counts as fetched.
            try:
                with zipfile.ZipFile(z1) as zf:
                    members = [n for n in zf.namelist()
                               if n.lower().endswith(".exe")]
                    if not members:
                        ok, msg = False, f"{url} -> conductor zip has no exe"
                        continue
                    exe_bytes = zf.read(members[0])
            except zipfile.BadZipFile as exc:
                ok, msg = False, f"{url} -> not a zip ({exc})"
                continue
            CONDUCTOR_EXE.write_bytes(exe_bytes)
            break
        if not ok:
            return False, f"conductor download failed: {msg}"
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    if not tools_present():
        return False, "tools still missing after install"
    return True, "conductor installed into tools/conductor"


# ---------------- Conductor config (rendered at every ON click) ----------------

def _conductor_source_cidrs() -> list[str]:
    """Tailnet source ranges, overridable via config.json tunnel_source_cidrs."""
    try:
        raw = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        cidrs = raw.get("tunnel_source_cidrs")
        if isinstance(cidrs, list):
            cleaned = [str(c).strip() for c in cidrs if str(c).strip()]
            if cleaned:
                return cleaned
    except (OSError, ValueError):
        pass
    return list(DEFAULT_SOURCE_CIDRS)


def _default_route_interface() -> str | None:
    """Name of the adapter owning the IPv4 default route (boot-time hint)."""
    ok, out = _run_ps(
        "(Get-NetRoute -DestinationPrefix '0.0.0.0/0' "
        "-ErrorAction SilentlyContinue | Sort-Object RouteMetric | "
        "Select-Object -First 1).InterfaceAlias", timeout=30)
    for line in (out or "").splitlines():
        line = line.strip()
        if line:
            return line
    return None


def write_conductor_config(port: int) -> str | None:
    """Render the conductor's config for this ON click; returns the path.

    A pure L3 relay: tailnet-source flows go to the SOCKS backend listening
    on this port, everything else goes DIRECT on the physical adapter.
    No DNS module, no fake-ip, no sniffing, no external controller - and no
    rule that could ever send a dial back into the tunnel.

    Binding story: auto-detect-interface re-resolves the default-route
    adapter per dial (a dock/hotspot switch needs no re-toggle), and
    interface-name is the click-time fallback. The actual wall against the
    hijack routes is mihomo's Windows binding (IP_UNICAST_IF), set by the
    same code path for any named interface; loopback destinations skip
    binding entirely, so the upstream SOCKS dial never touches routes.
    """
    try:
        TOOLS_DIR.mkdir(parents=True, exist_ok=True)
    except OSError:
        return None
    iface = _default_route_interface()
    iface_line = ""
    if iface:
        iface_line = "interface-name: '%s'\n" % iface.replace("'", "''")
    rules = ["  - SRC-IP-CIDR,%s,upstream-socks" % c
             for c in _conductor_source_cidrs()]
    # Windows tailscaled forwards exit-node traffic in USERSPACE: it
    # re-originates each device flow from its own process, so the packets
    # that enter the tunnel carry the hijack source (198.18.0.1), never
    # the device's tailnet IP (observed live 2026-12-06: the Surface's
    # fetch appeared as "198.18.0.1:53196 --> 1.12.12.12:80"; SRC-IP-CIDR
    # could never fire - that classification only works where the OS
    # kernel forwards, i.e. Linux iptables). Those relayed flows are all
    # owned by tailscaled.exe, which find-process-mode lets us match.
    # TCP -> the backend; UDP stays DIRECT so WireGuard p2p and DERP are
    # untouched and device QUIC falls back to TCP (today's behavior for
    # device UDP is DIRECT anyway, so nothing regresses).
    rules.append("  - AND,((PROCESS-NAME,%s),(NETWORK,TCP)),upstream-socks"
                 % TAILSCALED_IMAGE)
    rules.append("  - MATCH,DIRECT")
    text = (
        "# Rendered by the app at every ON click (write_conductor_config).\n"
        "# Pure L3 relay: tailnet-source flows (SRC-IP-CIDR, kernel-forward\n"
        "# environments) and tailscaled-relayed exit-node flows (Windows\n"
        "# userspace forwarding, matched by process) -> the local SOCKS\n"
        "# backend; everything else -> DIRECT on the physical adapter.\n"
        "# No DNS module, no fake-ip, no sniffing, no external controller.\n"
        "mode: rule\n"
        "log-level: info\n"
        "find-process-mode: strict\n"
        + iface_line
        + "tun:\n"
        "  enable: true\n"
        "  device: %s\n" % ADAPTER_NAME
        + "  stack: gvisor\n"
        "  auto-route: false           # the app owns the four /1 hijack routes\n"
        "  auto-detect-interface: true # re-detect the default adapter per dial\n"
        "  inet6-address: [%s]  # v4 stays mihomo's default 198.18.0.1/30\n" % TUN_IPV6_PREFIX
        + "proxies:\n"
        "  - name: upstream-socks\n"
        "    type: socks5\n"
        "    server: 127.0.0.1\n"
        "    port: %d\n" % int(port)
        + "    udp: true\n"
        "rules:\n"
        + "\n".join(rules) + "\n"
    )
    try:
        CONDUCTOR_CONFIG.write_text(text, encoding="utf-8")
        return str(CONDUCTOR_CONFIG)
    except OSError:
        return None


# Launcher for the conductor. Lives in tools\conductor (so %~dp0 is the
# tools dir) and the app dir is two levels up. cmd's >> appends, which
# Start-Process -RedirectStandardOutput cannot: a repair re-run would
# otherwise wipe the log of the conductor it just replaced.
RUN_CONDUCTOR_CMD_TEXT = "\r\n".join([
    "@echo off",
    "rem Launcher for the conductor (deckins-conductor.exe).",
    "rem GOMEMLIMIT caps the Go heap: a loop burst must cost GC thrash",
    "rem (slow but alive), not gigabytes of RSS that stall the whole",
    "rem transit (observed at 2 GB).",
    'set "GOMEMLIMIT=512MiB"',
    'cd /d "%~dp0"',
    'rem %~dp0 ends with a backslash, which would escape the closing quote',
    'rem in the argument list (observed: mihomo parsed the -d value as a',
    'rem mangled half of the whole command line and died on config open);',
    'rem a trailing dot makes the path end in "." instead of "\\".',
    '"deckins-conductor.exe" -d "%~dp0." -f "%~dp0config.yaml"'
    ' >> "%~dp0..\\..\\conductor.log" 2>&1',
]) + "\r\n"


def write_run_conductor_cmd() -> str | None:
    try:
        TOOLS_DIR.mkdir(parents=True, exist_ok=True)
        RUN_CONDUCTOR_CMD.write_text(RUN_CONDUCTOR_CMD_TEXT, encoding="ascii")
        return str(RUN_CONDUCTOR_CMD)
    except OSError:
        return None


# ---------------- Proxy process / port ----------------

def proxy_pid(port: int) -> int | None:
    """PID of the process listening on the local proxy port, or None.

    Everything (route pinning, watcher) keys off this PID, which keeps the
    whole adapter backend-agnostic: whatever process owns the port is the
    proxy whose outbound must stay direct.
    """
    ok, out = _run_ps(
        "Get-NetTCPConnection -LocalPort %d -State Listen "
        "-ErrorAction SilentlyContinue | Select-Object -First 1 "
        "-ExpandProperty OwningProcess" % int(port),
        timeout=30,
    )
    if not ok:
        return None
    for line in (out or "").splitlines():
        line = line.strip()
        if line.isdigit():
            return int(line)
    return None


def detect_proxy_port(pid: int) -> int | None:
    """Best-guess listening port of the proxy core (prefers 7890)."""
    ports: list[int] = []
    try:
        proc = subprocess.run(
            ["netstat", "-ano"],
            capture_output=True, text=True, errors="ignore", timeout=30,
            creationflags=_CREATE_NO_WINDOW,
        )
    except Exception:
        return None
    for line in (proc.stdout or "").splitlines():
        cols = line.split()
        if len(cols) < 4 or cols[0] != "TCP" or cols[3] != "LISTENING":
            continue
        if cols[-1] != str(pid):
            continue
        local = cols[1]
        if not (local.startswith("0.0.0.0:") or local.startswith("127.0.0.1:")
                or local.startswith("[::]:") or local.startswith("[::1]:")):
            continue
        try:
            port = int(local.rsplit(":", 1)[1])
        except (ValueError, IndexError):
            continue
        if 1024 <= port <= 65535:
            ports.append(port)
    if not ports:
        return None
    if DEFAULT_PROXY_PORT in ports:
        return DEFAULT_PROXY_PORT
    return min(ports)


def proxy_alive(port: int, timeout: float = 3.0) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout):
            return True
    except OSError:
        return False


def warm_request(port: int, timeout: float = 10.0) -> tuple[bool, str]:
    """One HTTP request through the proxy's mixed port.

    Serves two purposes: proves the whole proxy chain works before any
    route is touched, and forces the proxy to dial its remote server so the
    setup script can see that IP in netstat for the loop-prevention table.
    """
    handler = urllib.request.ProxyHandler({"http": f"http://127.0.0.1:{port}"})
    opener = urllib.request.build_opener(handler)
    req = urllib.request.Request("http://www.gstatic.com/generate_204")
    try:
        with opener.open(req, timeout=timeout) as resp:
            status = getattr(resp, "status", resp.getcode())
            return status in (200, 204), f"HTTP {status} via proxy"
    except Exception as exc:  # noqa: BLE001
        return False, repr(exc)[:200]


# ---------------- Adapter / route state ----------------

def is_up() -> bool:
    """True when the conductor is alive AND the adapter exists AND the
    0.0.0.0/1 hijack route is in.

    The process check is load-bearing: a wedged conductor leaves its
    adapter and routes behind, and an 'already up' verdict would then mask
    a dead transit path forever (observed live in the tun2socks era: the
    process healthy, forwarding dead, every packet through the adapter
    lost until reboot).
    """
    if not conductor_running():
        return False
    ok, out = _run_ps(
        "if (Get-NetAdapter -Name '@@ADAPTER@@' -ErrorAction SilentlyContinue) { "
        "if (Get-NetRoute -DestinationPrefix '0.0.0.0/1' "
        "-ErrorAction SilentlyContinue) { 'UP' } else { 'PARTIAL' } } "
        "else { 'DOWN' }".replace("@@ADAPTER@@", ADAPTER_NAME),
        timeout=30,
    )
    return ok and "UP" in out


def _image_running(image: str) -> bool:
    try:
        proc = subprocess.run(
            ["tasklist", "/FI", "IMAGENAME eq %s" % image, "/FO", "CSV", "/NH"],
            capture_output=True, text=True, errors="ignore", timeout=20,
            creationflags=_CREATE_NO_WINDOW,
        )
    except Exception:
        return False
    return image.lower() in (proc.stdout or "").lower()


def conductor_running() -> bool:
    """True when the conductor process (deckins-conductor.exe) is alive."""
    return _image_running(CONDUCTOR_IMAGE)


def legacy_tun2socks_running() -> bool:
    """True when a pre-conductor tun2socks.exe session is still alive.

    Only teardown / verify_down / force-clean look at this: an old build's
    leftover process must be killed by OFF, never mistaken for a healthy
    current one."""
    return _image_running(LEGACY_TUN2SOCKS_IMAGE)


def _read_text_file(path: Path) -> str:
    """Result file as text; empty when absent. Windows PowerShell writes
    ANSI by default, so a localized error message is not UTF-8."""
    try:
        raw = path.read_bytes()
    except OSError:
        return ""
    for encoding in ("utf-8-sig", "mbcs"):
        try:
            return raw.decode(encoding).strip()
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("utf-8", "ignore").strip()


# ---------------- Elevation scripts ----------------
# Plain ASCII. @@TOKENS@@ are replaced by plain-text substitution (never
# str.format, which would choke on PowerShell braces).

_NETSTAT_PARSE_PS = r"""
function Get-RemotePublicIps {
    param([int]$TargetPid)
    $ips4 = @()
    $ips6 = @()
    foreach ($line in (netstat -ano)) {
        $cols = $line.Trim() -split '\s+'
        if ($cols.Count -lt 5) { continue }
        if ($cols[-1] -ne "$TargetPid") { continue }
        if ($cols[0] -ne 'TCP' -and $cols[0] -ne 'UDP') { continue }
        $remote = $cols[2]
        if ($remote -eq '*:*') { continue }
        $ip = ($remote -replace ':[0-9]+$', '')
        $ip = $ip.Trim('[', ']')
        if ($ip -match ':') {
            if ($ip -match '^(fc|fd|fe80)') { continue }
            if ($ips6 -notcontains $ip) { $ips6 += $ip }
        } else {
            if ($ip -match '^(127\.|10\.|192\.168\.|172\.(1[6-9]|2[0-9]|3[01])\.|169\.254\.|100\.(6[4-9]|[7-9][0-9]|1[01][0-9]|12[0-7])\.|0\.0\.0\.0|224\.|255\.)') { continue }
            if ($ips4 -notcontains $ip) { $ips4 += $ip }
        }
    }
    return @($ips4) + @($ips6)
}

function Add-EscapeRoute {
    # Adds the host route and VERIFIES it landed. The old version hid every
    # failure behind -ErrorAction SilentlyContinue while callers recorded
    # the IP as pinned anyway - observed live: a whole ON window with zero
    # v6 /128 routes while the escape file listed the IPs, and no retry,
    # because the watcher trusted its list over the route table.
    # Returns $true only when the route is queryable afterwards.
    param([string]$Ip)
    if ($Ip -match ':') { $prefix = "$Ip/128"; $defPrefix = '::/0' }
    else { $prefix = "$Ip/32"; $defPrefix = '0.0.0.0/0' }
    for ($attempt = 0; $attempt -lt 2; $attempt++) {
        $def = Get-NetRoute -DestinationPrefix $defPrefix -ErrorAction SilentlyContinue |
            Sort-Object { $_.InterfaceMetric + $_.RouteMetric } | Select-Object -First 1
        if ($def) {
            if ($def.NextHop) {
                New-NetRoute -DestinationPrefix $prefix `
                    -InterfaceIndex $def.ifIndex -NextHop $def.NextHop `
                    -RouteMetric 1 -ErrorAction SilentlyContinue | Out-Null
            } else {
                New-NetRoute -DestinationPrefix $prefix `
                    -InterfaceIndex $def.ifIndex `
                    -RouteMetric 1 -ErrorAction SilentlyContinue | Out-Null
            }
        }
        if (Get-NetRoute -DestinationPrefix $prefix -ErrorAction SilentlyContinue) {
            return $true
        }
        Start-Sleep -Milliseconds 400
    }
    return $false
}

function Remove-EscapeRoute {
    param([string]$Ip)
    if ($Ip -match ':') {
        Remove-NetRoute -DestinationPrefix "$Ip/128" -Confirm:$false -ErrorAction SilentlyContinue
    } else {
        Remove-NetRoute -DestinationPrefix "$Ip/32" -Confirm:$false -ErrorAction SilentlyContinue
    }
}
"""

# param() MUST be the first statement of the rendered script: the shared
# netstat helpers may not precede it. A misplaced param parses fine (the
# PS parser accepts it) but dies AT RUNTIME with "the term 'param' is not
# recognized", and that is exactly how a hidden elevated window dies
# before writing any result file (observed 2026-12-05: every UAC approved,
# every script silently dead). Syntax checks cannot see this - only
# running the rendered script can.
SETUP_SCRIPT_TEMPLATE = (
    'param([string]$ProxyPort = "@@DEFAULT_PORT@@")\n'
    + _NETSTAT_PARSE_PS
    + r"""
# Sets up the @@ADAPTER@@ virtual adapter: the conductor (a bundled mihomo
# build) bridges it to the local SOCKS5 proxy for tailnet-source flows and
# puts the PC's own flows back on the physical adapter; split default-route
# hijack (v4+v6); escape routes keep the proxy's server dials off the
# adapter entirely. Session-scoped: a reboot clears it all. The proxy is
# whatever process listens on the given port (any backend).
$ErrorActionPreference = 'Stop'
$result = '@@RESULT_FILE@@'
# A terminating error names itself in the result file, so the caller sees
# the real cause at once instead of polling a silent script for minutes.
# $result is assigned before anything can throw, but guard anyway: a trap
# that dies on its own hides the original error completely.
trap {
    if ($result) {
        Set-Content -Path $result -Value ('SETUP-ERROR: ' + $_.Exception.Message)
    }
    Write-Host ('SETUP-ERROR: ' + $_.Exception.Message)
    exit 1
}
$repo = Split-Path -Parent $MyInvocation.MyCommand.Path
$exe = Join-Path $repo 'tools\conductor\deckins-conductor.exe'
if (-not (Test-Path $exe)) { Set-Content -Path $result -Value 'MISSING-TOOLS'; Write-Host 'MISSING-TOOLS'; exit 1 }
if (-not (Test-Path '@@CONDUCTOR_CONFIG@@')) { Set-Content -Path $result -Value 'NO-CONDUCTOR-CONFIG'; Write-Host 'NO-CONDUCTOR-CONFIG'; exit 1 }

$proxyConn = Get-NetTCPConnection -LocalPort ([int]$ProxyPort) -State Listen `
    -ErrorAction SilentlyContinue | Select-Object -First 1
if (-not $proxyConn) { Set-Content -Path $result -Value 'PROXY-NOT-LISTENING'; Write-Host 'PROXY-NOT-LISTENING'; exit 1 }
$proxyPid = $proxyConn.OwningProcess

# Exit-node forwarding on the Tailscale adapter. It reads Disabled again
# after a reboot (the adapter is re-created at boot) and this switch is
# the only thing that needs it, so set it here while already elevated:
# one UAC prompt per ON after a reboot, not two.
Set-NetIPInterface -InterfaceAlias 'Tailscale' -AddressFamily IPv4 `
    -Forwarding Enabled -ErrorAction SilentlyContinue

# Snapshot the proxy's public remote IPs BEFORE hijacking, and merge in
# every server IP ever observed (pin history). A fresh snapshot only
# covers what the proxy happens to be dialing right now; its next node
# rotation would otherwise dial an UNPINNED server through the adapter -
# harmless here (the conductor relays it out bound), but an unpinned hop
# through the classifier for no gain. In the tun2socks era bursts of real
# loops (health checks rotating dozens of nodes) ballooned the relay to
# gigabytes and wedged the machine; the pins keep that class dead.
# Observation-only history (netstat), capped; a stale direct /32 to a
# foreign server is harmless. The history counts on its own: a proxy that
# has not dialed anything yet (first ON after boot) must not be refused
# for an empty snapshot.
$ips = Get-RemotePublicIps -TargetPid $proxyPid
$history = @(Get-Content '@@HISTORY_FILE@@' -ErrorAction SilentlyContinue |
    ForEach-Object { $_.Trim() } | Where-Object { $_ })
$ips = @(($ips + $history) | Select-Object -Unique -First @@HISTORY_MAX@@)
if (-not $ips -or $ips.Count -eq 0) { Set-Content -Path $result -Value 'NO-SERVER-IPS'; Write-Host 'NO-SERVER-IPS'; exit 1 }
Write-Host ("Proxy server IPs to keep direct: " + ($ips -join ', '))

# Config-driven direct-exclude pins: the app resolves the domains listed in
# config.json right before writing this script, so these are click-time
# fresh. The conductor's DIRECT outbound is bound to the physical adapter
# anyway; a pinned /32 routes those dials out in one hop instead of first
# through the adapter, and keeps them direct even if binding ever fails
# on some machine (belt layer, not the primary wall).
$extraPins = @()
try {
    $extraPins = @(Get-Content '@@PINS_FILE@@' -ErrorAction Stop |
        ForEach-Object { $_.Trim() } | Where-Object { $_ })
} catch { }
if ($extraPins.Count -gt 0) {
    Write-Host ("Direct-exclude pins: " + ($extraPins -join ', '))
}

# Stop any watchers left over from earlier sessions first: two watchers
# racing one cleanup once let hijack routes outlive a dead tun2socks and
# black-holed the machine until reboot. A watcher driving a repair pass
# exports VTN_REPAIRER so we do not kill our own parent.
$repairerPid = 0
if ($env:VTN_REPAIRER) { try { $repairerPid = [int]$env:VTN_REPAIRER } catch { } }
Get-CimInstance Win32_Process -Filter "Name='powershell.exe'" -ErrorAction SilentlyContinue |
    Where-Object { $_.CommandLine -like '*@@WATCHER@@*' -and $_.ProcessId -ne $repairerPid } |
    ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
# ...and orphaned setup/teardown script instances. Killing the watcher
# does not kill a repair's mid-flight child scripts; an orphan races this
# script - observed 2026-12-06: one from the previous session started its
# own conductor and its own watcher while this script was starting. Skip
# our own PID (our command line matches too).
Get-CimInstance Win32_Process -Filter "Name='powershell.exe'" -ErrorAction SilentlyContinue |
    Where-Object { ($_.CommandLine -like '*@@SETUP@@*' -or $_.CommandLine -like '*@@TEARDOWN@@*') -and $_.ProcessId -ne $PID } |
    ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }

# Start the conductor (adapter must exist before routes point at it).
# The launcher .cmd appends to the log; direct Start-Process redirects
# would truncate it at every start, and a watcher repair re-runs this
# script, so the evidence of what was repaired would vanish.
# Also kill any pre-conductor tun2socks from an unclean old session: two
# relays on one adapter name would fight over wintun.
Get-Process -Name 'deckins-conductor', 'tun2socks' -ErrorAction SilentlyContinue |
    Stop-Process -Force -ErrorAction SilentlyContinue
if (-not (Test-Path '@@CONDUCTOR_LAUNCHER@@')) { Set-Content -Path $result -Value 'NO-CONDUCTOR-LAUNCHER'; Write-Host 'NO-CONDUCTOR-LAUNCHER'; exit 1 }
Start-Process -FilePath '@@CONDUCTOR_LAUNCHER@@' -WindowStyle Hidden
$deadline = (Get-Date).AddSeconds(15)
while ((Get-Date) -lt $deadline) {
    if (Get-NetAdapter -Name '@@ADAPTER@@' -ErrorAction SilentlyContinue) { break }
    Start-Sleep -Milliseconds 500
}
if (-not (Get-NetAdapter -Name '@@ADAPTER@@' -ErrorAction SilentlyContinue)) {
    Set-Content -Path $result -Value 'ADAPTER-TIMEOUT'
    Write-Host 'ADAPTER-TIMEOUT'; exit 1
}

# Addresses are assigned by the conductor itself (v4 its default
# 198.18.0.1/30, v6 from the rendered config); the hijack routes below
# point at those two addresses.

# Escape routes first: proxy server IPs stay direct via the real gateway.
# Before pinning, sweep stale host routes (metric 1, /32 or /128) on the
# physical adapter - only our escape pins look like that (OS local routes
# use metric 256+), so this recovers orphans from a crashed session.
$physIf = (Get-NetRoute -DestinationPrefix '0.0.0.0/0' -ErrorAction SilentlyContinue |
    Sort-Object RouteMetric | Select-Object -First 1).InterfaceAlias
Get-NetRoute -ErrorAction SilentlyContinue |
    Where-Object { $_.InterfaceAlias -eq $physIf -and $_.RouteMetric -eq 1 -and
                   ($_.DestinationPrefix -like '*/32' -or $_.DestinationPrefix -like '*/128') } |
    Remove-NetRoute -Confirm:$false -ErrorAction SilentlyContinue
Set-Content -Path '@@ESCAPE_FILE@@' -Value ''
foreach ($ip in $ips) {
    if (Add-EscapeRoute -Ip $ip) {
        Add-Content -Path '@@ESCAPE_FILE@@' -Value $ip
    }
}
# Direct-exclude pins ride the same escape-file bookkeeping: teardown,
# watcher self-clean and force-clean remove them with everything else.
# They are deliberately NOT in the state file or the pin history - they
# are config-owned, not observed.
foreach ($ip in ($extraPins | Where-Object { $ips -notcontains $_ })) {
    if (Add-EscapeRoute -Ip $ip) {
        Add-Content -Path '@@ESCAPE_FILE@@' -Value $ip
    }
}
@{ proxy_ips = $ips; port = $ProxyPort } |
    ConvertTo-Json -Depth 5 |
    Set-Content -Path '@@STATE_FILE@@' -Encoding UTF8

# Loop killer, the fail-closed layer. The primary wall is the conductor's
# own interface binding (IP_UNICAST_IF): its DIRECT dials route among the
# physical adapter's routes only, where the hijack routes do not exist,
# and its upstream dial to 127.0.0.1 skips binding altogether. This rule
# covers the machine where binding ever fails: a re-captured DIRECT dial
# dies at the socket (connect refused by the filter), nothing is amplified
# into a storm. It targets the CONDUCTOR executable - deliberately not the
# proxy backend, whose dials (node servers, its DIRECT rules for domestic
# destinations) are supposed to enter the adapter and be relayed out.
# ActiveStore = runtime-only, gone on reboot.
$noLoopRule = '@@NOLOOP_RULE@@'
foreach ($store in 'PersistentStore', 'ActiveStore') {
    Get-NetFirewallRule -DisplayName $noLoopRule -PolicyStore $store `
        -ErrorAction SilentlyContinue |
        Remove-NetFirewallRule -ErrorAction SilentlyContinue
}
New-NetFirewallRule -DisplayName $noLoopRule -PolicyStore ActiveStore `
    -Direction Outbound -Action Block -Program $exe `
    -InterfaceAlias '@@ADAPTER@@' -Profile Any | Out-Null

# Start the DoH forwarder for tailnet devices (phone resolves the proxy
# domains through it); loopback binds need no elevation. Inbound port 53
# must be reachable from the tailnet. Rules live in ActiveStore (runtime
# only): OFF and a reboot both leave nothing behind by construction.
foreach ($proto in 'UDP','TCP') {
    $ruleName = '@@FIREWALL_RULE_PREFIX@@ ' + $proto
    New-NetFirewallRule -DisplayName $ruleName -PolicyStore ActiveStore `
        -Direction Inbound -Action Allow -Program '@@PYTHONW@@' `
        -Protocol $proto -LocalPort 53 -Profile Any -ErrorAction SilentlyContinue | Out-Null
}
Start-Process -FilePath '@@PYTHONW@@' -ArgumentList @(
    (Join-Path $repo '@@FORWARDER@@'), '--proxy-port', "$ProxyPort"
) -WindowStyle Hidden

# Start the watcher (inherits this elevated session): pins new proxy
# server IPs, restarts the forwarder if it dies, probes transit and
# self-cleans if the proxy or the conductor dies.
$watcher = Join-Path $repo '@@WATCHER@@'
Start-Process powershell -WindowStyle Hidden -ArgumentList @(
    '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', $watcher
)

# The hijack: split default routes through the TUN adapter (v4 + v6).
New-NetRoute -DestinationPrefix '0.0.0.0/1'   -InterfaceAlias '@@ADAPTER@@' -NextHop '@@TUN_V4@@' -RouteMetric 1 -ErrorAction SilentlyContinue | Out-Null
New-NetRoute -DestinationPrefix '128.0.0.0/1' -InterfaceAlias '@@ADAPTER@@' -NextHop '@@TUN_V4@@' -RouteMetric 1 -ErrorAction SilentlyContinue | Out-Null
New-NetRoute -DestinationPrefix '::/1'        -InterfaceAlias '@@ADAPTER@@' -NextHop '@@TUN_V6@@' -RouteMetric 1 -ErrorAction SilentlyContinue | Out-Null
New-NetRoute -DestinationPrefix '8000::/1'    -InterfaceAlias '@@ADAPTER@@' -NextHop '@@TUN_V6@@' -RouteMetric 1 -ErrorAction SilentlyContinue | Out-Null

Set-Content -Path $result -Value 'SETUP-OK'
Write-Host 'SETUP-OK'
"""
)

TEARDOWN_SCRIPT_TEMPLATE = _NETSTAT_PARSE_PS + r"""
# Tears down the @@ADAPTER@@ virtual adapter and every route it added.
$ErrorActionPreference = 'Continue'
$repo = Split-Path -Parent $MyInvocation.MyCommand.Path
$statePath = '@@STATE_FILE@@'
$escPath = '@@ESCAPE_FILE@@'

# Stop the watcher first so nothing re-adds routes mid-teardown. A
# watcher running a repair pass exports VTN_REPAIRER; do not kill it
# while it drives this script.
$repairerPid = 0
if ($env:VTN_REPAIRER) { try { $repairerPid = [int]$env:VTN_REPAIRER } catch { } }
Get-CimInstance Win32_Process -Filter "Name='powershell.exe'" -ErrorAction SilentlyContinue |
    Where-Object { $_.CommandLine -like '*@@WATCHER@@*' -and $_.ProcessId -ne $repairerPid } |
    ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
# Orphaned setup/teardown children (a watcher repair spawns these; killing
# the watcher alone leaves them) would re-add routes after this teardown
# finished. Skip our own PID.
Get-CimInstance Win32_Process -Filter "Name='powershell.exe'" -ErrorAction SilentlyContinue |
    Where-Object { ($_.CommandLine -like '*@@SETUP@@*' -or $_.CommandLine -like '*@@TEARDOWN@@*') -and $_.ProcessId -ne $PID } |
    ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }

Get-NetRoute -DestinationPrefix '0.0.0.0/1','128.0.0.0/1','::/1','8000::/1' `
    -ErrorAction SilentlyContinue |
    Remove-NetRoute -Confirm:$false -ErrorAction SilentlyContinue

@@FIREWALL_CLEANUP_PS@@

$ips = @()
try {
    $state = Get-Content $statePath -Raw | ConvertFrom-Json
    $ips = @($state.proxy_ips) + @($state.proxy_ips6)
} catch { }
if (Test-Path $escPath) {
    $ips += @(Get-Content $escPath -ErrorAction SilentlyContinue |
        ForEach-Object { $_.Trim() } | Where-Object { $_ })
}
foreach ($ip in ($ips | Select-Object -Unique)) {
    Remove-EscapeRoute -Ip $ip
}
# Sweep any orphan host routes (metric 1) our watcher pinned but the
# state/escape files no longer know about.
$physIf = (Get-NetRoute -DestinationPrefix '0.0.0.0/0' -ErrorAction SilentlyContinue |
    Sort-Object RouteMetric | Select-Object -First 1).InterfaceAlias
Get-NetRoute -ErrorAction SilentlyContinue |
    Where-Object { $_.InterfaceAlias -eq $physIf -and $_.RouteMetric -eq 1 -and
                   ($_.DestinationPrefix -like '*/32' -or $_.DestinationPrefix -like '*/128') } |
    Remove-NetRoute -Confirm:$false -ErrorAction SilentlyContinue

# Stop the DoH forwarder: with the routes gone the phone must fall back to
# its own DNS, so the tailnet split-DNS entries point at nothing.
Get-CimInstance Win32_Process -Filter "Name='pythonw.exe'" -ErrorAction SilentlyContinue |
    Where-Object { $_.CommandLine -like '*@@FORWARDER@@*' } |
    ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }

Get-Process -Name 'deckins-conductor', 'tun2socks' -ErrorAction SilentlyContinue |
    Stop-Process -Force -ErrorAction SilentlyContinue
# Exit-node forwarding back to its fresh-boot value (Disabled): OFF must
# leave the machine as a reboot would. Nothing is routed here once the
# advertisement is gone, so this only closes the definition, not a hole.
Set-NetIPInterface -InterfaceAlias 'Tailscale' -AddressFamily IPv4 `
    -Forwarding Disabled -ErrorAction SilentlyContinue
# A completed OFF needs no conductor log to diagnose: the chain came down
# on purpose. (A watcher self-clean deliberately keeps the log - there a
# death is the thing worth diagnosing.)
Remove-Item $statePath, $escPath, '@@PINS_FILE@@', '@@CONDUCTOR_LOG@@' -ErrorAction SilentlyContinue
Write-Host 'TEARDOWN-OK'
"""

WATCHER_SCRIPT_TEMPLATE = _NETSTAT_PARSE_PS + r"""
# Watches the proxy process (identified by the port it listens on, so any
# backend works) and pins every new public remote IP direct (v4 /32,
# v6 /128) so its server dials stay off the adapter. Also restarts the
# DoH forwarder if it dies. If the proxy or the conductor disappears,
# removes the hijack routes and self-cleans, so a crash can never
# black-hole the machine until reboot.
$repo = Split-Path -Parent $MyInvocation.MyCommand.Path
$escPath = '@@ESCAPE_FILE@@'
$statePath = '@@STATE_FILE@@'
$pinned = @()
if (Test-Path $escPath) {
    $pinned = @(Get-Content $escPath -ErrorAction SilentlyContinue |
        ForEach-Object { $_.Trim() } | Where-Object { $_ })
}
$historyPath = '@@HISTORY_FILE@@'
$history = @(Get-Content $historyPath -ErrorAction SilentlyContinue |
    ForEach-Object { $_.Trim() } | Where-Object { $_ })
$proxyPort = '@@DEFAULT_PORT@@'
try {
    $state = Get-Content $statePath -Raw -ErrorAction Stop | ConvertFrom-Json
    if ($state.port) { $proxyPort = "$($state.port)" }
} catch { }
$fwdNextTry = Get-Date
$tick = 0
$probeFails = 0
$repairs = 0
$lastRepair = (Get-Date).AddMinutes(-10)
$curlExe = Join-Path $env:SystemRoot 'System32\curl.exe'
$repairScript = Join-Path $repo 'teardown_vpn_tun.ps1'
$setupScript = Join-Path $repo 'setup_vpn_tun.ps1'

while ($true) {
    Start-Sleep -Milliseconds 700
    $tick++
    $tun = Get-Process -Name 'deckins-conductor' -ErrorAction SilentlyContinue
    if (-not $tun) { break }
    # One netstat per tick is the whole tick: it yields the proxy's
    # listener (so the owning PID is re-read every tick and a proxy
    # restart needs no watcher restart) and its remote IPs. The former
    # per-tick CIM queries (Get-NetTCPConnection + Win32_Process) took
    # seconds each, which held the pin window open that long.
    # Two passes over one snapshot: the listener must be known before any
    # connection line can be attributed, and this must not depend on
    # netstat's row order.
    $netstat = @(netstat -ano)
    $proxyPid = 0
    foreach ($line in $netstat) {
        $cols = $line.Trim() -split '\s+'
        if ($cols.Count -lt 5 -or $cols[0] -ne 'TCP' -or $cols[3] -ne 'LISTENING') { continue }
        $local = $cols[1]
        if ($local -eq ("127.0.0.1:" + $proxyPort) -or
            $local -eq ("0.0.0.0:" + $proxyPort) -or
            $local -eq ("[::]:" + $proxyPort)) {
            $proxyPid = [int]$cols[4]
            break
        }
    }
    if (-not $proxyPid) { break }   # proxy backend gone -> self clean

    $remote = @()
    foreach ($line in $netstat) {
        $cols = $line.Trim() -split '\s+'
        if ($cols.Count -lt 5) { continue }
        if ($cols[-1] -ne "$proxyPid") { continue }
        if ($cols[0] -ne 'TCP') { continue }
        $r = $cols[2]
        if ($r -eq '*:*') { continue }
        $ip = ($r -replace ':[0-9]+$', '').Trim('[', ']')
        if ($ip -match ':') {
            if ($ip -match '^(fc|fd|fe80)') { continue }
        } elseif ($ip -match '^(127\.|10\.|192\.168\.|172\.(1[6-9]|2[0-9]|3[01])\.|169\.254\.|100\.(6[4-9]|[7-9][0-9]|1[01][0-9]|12[0-7])\.|0\.0\.0\.0|224\.|255\.)') {
            continue
        }
        if ($remote -notcontains $ip) { $remote += $ip }
    }

    foreach ($ip in $remote) {
        if ($pinned -notcontains $ip) {
            if (-not (Add-EscapeRoute -Ip $ip)) { continue }  # retry next tick
            $pinned += $ip
            Add-Content -Path $escPath -Value $ip -ErrorAction SilentlyContinue
            if ($history -notcontains $ip -and $history.Count -lt @@HISTORY_MAX@@) {
                $history += $ip
                Add-Content -Path $historyPath -Value $ip -ErrorAction SilentlyContinue
            }
        }
    }

    # Live re-resolution of the config'd direct-exclude domains (~every 3s).
    # The CDN answers rotate on the SAME resolver within minutes - observed
    # 2026-12-06: ark answered 101.126.7.76 at click time and 101.126.13.31
    # one minute later; the unpinned member's dial rode the TUN and the
    # No-Loop block killed it (the session killer). The click-time pin set
    # can never track this. .NET resolution reads the OS resolver + cache -
    # the same answers local clients and the proxy's DIRECT dials see (the
    # on-live-tunnel flip test: pinning the new answer flipped the proxy
    # path from SSL EOF to OK within one refresh window) - so pinning it
    # here keeps those dials on the physical adapter all session.
    if ($tick % 4 -eq 0 -and (Test-Path '@@CONFIG_FILE@@')) {
        try {
            $doms = @((Get-Content '@@CONFIG_FILE@@' -Raw -ErrorAction Stop |
                ConvertFrom-Json).'tunnel_direct_domains')
            foreach ($d in $doms) {
                if (-not $d) { continue }
                try {
                    foreach ($a in [System.Net.Dns]::GetHostAddresses("$d")) {
                        $ip = "$a"
                        if ($ip -match ':') {
                            if ($ip -match '^(fc|fd|fe80)' -or $ip -eq '::' -or $ip -eq '::1') { continue }
                        } elseif ($ip -match '^(127\.|10\.|192\.168\.|172\.(1[6-9]|2[0-9]|3[01])\.|169\.254\.|100\.(6[4-9]|[7-9][0-9]|1[01][0-9]|12[0-7])\.|0\.0\.0\.0|224\.|255\.)') {
                            continue
                        }
                        if ($pinned -notcontains $ip) {
                            if (Add-EscapeRoute -Ip $ip) {
                                $pinned += $ip
                                Add-Content -Path $escPath -Value $ip -ErrorAction SilentlyContinue
                            }
                        }
                    }
                } catch { }
            }
        } catch { }
    }

    # Every ~70 s: re-read the pins file (the app rewrites it on each ON
    # click) and audit the live route table. The escape list is intent,
    # the routes are truth: anything recorded as pinned whose route went
    # missing (a silently failed New-NetRoute, a rotated-out member) is
    # re-pinned here. Stale pins stay until teardown - a stale /32 to a
    # domestic server is harmless.
    if ($tick % 100 -eq 0) {
        if (Test-Path '@@PINS_FILE@@') {
            try {
                foreach ($ip in @(Get-Content '@@PINS_FILE@@' -ErrorAction Stop |
                        ForEach-Object { $_.Trim() } | Where-Object { $_ })) {
                    if ($pinned -notcontains $ip) {
                        if (Add-EscapeRoute -Ip $ip) {
                            $pinned += $ip
                            Add-Content -Path $escPath -Value $ip -ErrorAction SilentlyContinue
                        }
                    }
                }
            } catch { }
        }
        try {
            $live = @(Get-NetRoute -ErrorAction SilentlyContinue |
                Where-Object { $_.RouteMetric -eq 1 } |
                ForEach-Object { $_.DestinationPrefix })
            foreach ($ip in $pinned) {
                if ($ip -match ':') { $want = "$ip/128" } else { $want = "$ip/32" }
                if ($live -notcontains $want) {
                    if (Add-EscapeRoute -Ip $ip) {
                        Add-Content -Path $escPath -Value $ip -ErrorAction SilentlyContinue
                    }
                }
            }
        } catch { }
    }

    # Forwarder liveness by listening socket (cheap .NET call), not by
    # WMI process enumeration. On any doubt the answer is "alive":
    # wrongly restarting it spawns a doomed duplicate every tick (a typo
    # in this call once did exactly that), while wrongly leaving it down
    # costs only DNS until the next tick.
    $fwdUp = $true
    try {
        $l53 = @([System.Net.NetworkInformation.IPGlobalProperties]::
            GetIPGlobalProperties().GetActiveUdpListeners() |
            Where-Object { $_.Port -eq 53 })
        $fwdUp = ($l53.Count -gt 0)
    } catch { $fwdUp = $true }
    if (-not $fwdUp -and (Get-Date) -ge $fwdNextTry) {
        Start-Process -FilePath '@@PYTHONW@@' -ArgumentList @(
            (Join-Path $repo '@@FORWARDER@@'), '--proxy-port', $proxyPort
        ) -WindowStyle Hidden
        $fwdNextTry = (Get-Date).AddSeconds(10)
    }

    # Transit health check: probe the DIRECT relay leg by IP literal every
    # 10th tick - the probe's own flow enters the adapter (hijack routes)
    # and must come back out bound to the physical NIC. A conductor that
    # is alive-but-wedged passes every process and route check while every
    # packet through the adapter dies (observed machine-wide outage in the
    # tun2socks era); only a real probe can see it. The target must answer
    # plain HTTP on the raw ISP path: 1.1.1.1:80 does not on this carrier
    # (the probe false-failed, the watcher rebuilt the chain repeatedly,
    # 2026-12-06); 223.5.5.5 answers in ~100 ms. Three consecutive fails
    # rebuild the chain (teardown + setup as child processes) and exit -
    # the fresh setup spawns a new watcher. The upstream leg (tailnet
    # sources -> the backend) cannot be probed from this PC at all
    # (Windows never lets a loopbound socket wear a tailnet source
    # address); it is gated at the app level by the real-browsing check.
    # Bounded: at most two repairs per watcher life, at least 90 s apart.
    if ($tick % 10 -eq 0 -and $curlExe -and (Test-Path $curlExe)) {
        $code = (& $curlExe -s -o NUL -w '%{http_code}' --max-time 8 'http://223.5.5.5/' 2>$null)
        if ($LASTEXITCODE -eq 0 -and "$code" -match '^\d{3}$') {
            $probeFails = 0
        } else {
            $probeFails++
            if ($probeFails -ge 3 -and $repairs -lt 2 -and
                    ((Get-Date) - $lastRepair).TotalSeconds -gt 90) {
                $repairs++
                $probeFails = 0
                $lastRepair = Get-Date
                $env:VTN_REPAIRER = "$PID"
                & powershell -NoProfile -ExecutionPolicy Bypass -File $repairScript
                & powershell -NoProfile -ExecutionPolicy Bypass -File $setupScript -ProxyPort $proxyPort
                exit
            }
        }
    }
}

# ---- self cleanup: proxy or conductor disappeared ----
Get-NetRoute -DestinationPrefix '0.0.0.0/1','128.0.0.0/1','::/1','8000::/1' `
    -ErrorAction SilentlyContinue |
    Remove-NetRoute -Confirm:$false -ErrorAction SilentlyContinue

@@FIREWALL_CLEANUP_PS@@

foreach ($ip in $pinned) { Remove-EscapeRoute -Ip $ip }
Get-CimInstance Win32_Process -Filter "Name='pythonw.exe'" -ErrorAction SilentlyContinue |
    Where-Object { $_.CommandLine -like '*@@FORWARDER@@*' } |
    ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
Get-Process -Name 'deckins-conductor', 'tun2socks' -ErrorAction SilentlyContinue |
    Stop-Process -Force -ErrorAction SilentlyContinue
Remove-Item $statePath, $escPath, '@@PINS_FILE@@' -ErrorAction SilentlyContinue
Write-Host 'WATCHER-CLEANUP-DONE'
"""


def _render_template(template: str) -> str:
    """Substitute @@TOKENS@@ (plain replace; no str.format on PS braces)."""
    replacements = {
        "@@ADAPTER@@": ADAPTER_NAME,
        "@@TUN_V4@@": TUN_IPV4,
        "@@TUN_V6@@": TUN_IPV6,
        "@@STATE_FILE@@": str(STATE_FILE),
        "@@ESCAPE_FILE@@": str(ESCAPE_FILE),
        "@@HISTORY_FILE@@": str(PINS_HISTORY_FILE),
        "@@HISTORY_MAX@@": str(PINS_HISTORY_MAX),
        "@@PINS_FILE@@": str(DIRECT_PINS_FILE),
        "@@CONFIG_FILE@@": str(CONFIG_FILE),
        "@@RESULT_FILE@@": str(SETUP_RESULT_FILE),
        "@@WATCHER@@": WATCHER_SCRIPT_NAME,
        "@@SETUP@@": SETUP_SCRIPT_NAME,
        "@@TEARDOWN@@": TEARDOWN_SCRIPT_NAME,
        "@@DEFAULT_PORT@@": str(DEFAULT_PROXY_PORT),
        "@@PYTHONW@@": str(PYTHONW_EXE),
        "@@FORWARDER@@": FORWARDER_SCRIPT_NAME,
        "@@FIREWALL_RULE_PREFIX@@": FIREWALL_RULE_PREFIX,
        "@@NOLOOP_RULE@@": NOLOOP_RULE_NAME,
        "@@LEGACY_QUIC_RULE@@": LEGACY_RULE_NAMES[0],
        "@@FIREWALL_CLEANUP_PS@@": FIREWALL_CLEANUP_PS,
        "@@CONDUCTOR_CONFIG@@": str(CONDUCTOR_CONFIG),
        "@@CONDUCTOR_LOG@@": str(CONDUCTOR_LOG),
        "@@CONDUCTOR_LAUNCHER@@": str(RUN_CONDUCTOR_CMD),
    }
    text = template
    for token, value in replacements.items():
        text = text.replace(token, value)
    if "@@" in text:
        raise ValueError("unresolved placeholder in script template")
    return text


def _write_script(name: str, text: str) -> str | None:
    try:
        path = APP_DIR / name
        path.write_text(text.strip() + "\n", encoding="utf-8")
        return str(path)
    except (OSError, ValueError):
        return None


def write_setup_script() -> str | None:
    return _write_script(SETUP_SCRIPT_NAME, _render_template(SETUP_SCRIPT_TEMPLATE))


def write_teardown_script() -> str | None:
    return _write_script(TEARDOWN_SCRIPT_NAME, _render_template(TEARDOWN_SCRIPT_TEMPLATE))


def write_watcher_script() -> str | None:
    return _write_script(WATCHER_SCRIPT_NAME, _render_template(WATCHER_SCRIPT_TEMPLATE))


FIREWALL_CLEANUP_SCRIPT_TEMPLATE = """\
# Removes the chain firewall rules (No-Loop block + inbound port-53 for
# the DoH forwarder) from both stores. ActiveStore matters most: the rules
# are created there, and on this Windows build the default Get-NetFirewallRule
# view does not list ActiveStore-only rules (observed: count 0 with default
# view, the same rules visible with -PolicyStore ActiveStore), so an
# unfiltered query would silently remove nothing.
$allRules = @('@@NOLOOP_RULE@@', '@@FIREWALL_RULE_PREFIX@@ UDP', '@@FIREWALL_RULE_PREFIX@@ TCP',
              '@@LEGACY_QUIC_RULE@@')
foreach ($ruleName in $allRules) {
    foreach ($store in 'PersistentStore', 'ActiveStore') {
        Get-NetFirewallRule -DisplayName $ruleName -PolicyStore $store `
            -ErrorAction SilentlyContinue |
            Remove-NetFirewallRule -ErrorAction SilentlyContinue
    }
}
Write-Host 'FIREWALL-CLEANUP-OK'
"""


def write_firewall_cleanup_script() -> str | None:
    return _write_script(FIREWALL_CLEANUP_SCRIPT_NAME,
                         _render_template(FIREWALL_CLEANUP_SCRIPT_TEMPLATE))


def _elevation_command(script: str, extra: list[str], wait: bool) -> str:
    """PowerShell one-liner that starts a script elevated.

    A declined prompt is reported by a plain marker, not by the exception
    text: that text is localized with Windows, a marker is not.
    """
    args = ["-NoProfile", "-ExecutionPolicy", "Bypass"]
    if not wait:
        args += ["-WindowStyle", "Hidden"]
    args += ["-File", script] + extra
    parts = ",".join("'" + a.replace("'", "''") + "'" for a in args)
    flags = "-Verb RunAs -Wait" if wait else "-Verb RunAs"
    return (
        "try { Start-Process powershell %s -ArgumentList %s; 'ELEV-STARTED' } "
        "catch { 'ELEV-REFUSED: ' + $_.Exception.Message }" % (flags, parts)
    )


def _elevation_refused(out: str) -> bool:
    low = (out or "").lower()
    return ("elev-refused" in low or "uac-cancelled" in low
            or "canceled by the user" in low or "cancelled by the user" in low)


def _elevate(script: str, extra: list[str]) -> tuple[bool, str]:
    """Run a script elevated (UAC prompt) and wait for it to finish."""
    return _run_ps(_elevation_command(script, extra, wait=True), timeout=180)


def _elevate_nowait(script: str, extra: list[str]) -> tuple[bool, str]:
    """Run a script elevated (UAC prompt); do NOT wait for it to finish.

    Start-Process -Wait also waits out the script's long-lived children —
    the setup script spawns the never-exiting watcher, so waiting hangs
    until the caller's timeout burns ~180 s per toggle. The caller polls
    the script's result file instead of its stdout.
    """
    return _run_ps(_elevation_command(script, extra, wait=False), timeout=90)


# ---------------- Public toggle API ----------------

def setup(port: int) -> tuple[bool, str]:
    """Bring the virtual adapter up; routes everything through the proxy."""
    if not isinstance(port, int) or not (1 <= port <= 65535):
        return False, "invalid proxy port"
    t0 = time.perf_counter()
    perf: list[str] = []

    def _p(label: str, since: float) -> None:
        perf.append("%s=%.1fs" % (label, time.perf_counter() - since))

    tis = time.perf_counter()
    if is_up():
        # Idempotent ON: the toggle treats (False, ...) as an error even
        # though the requested state is already reached — report success.
        return True, "already up"
    _p("upchk", tis)
    if not tools_present():
        ok, msg = install_tools()
        if not ok:
            return False, f"tools install failed: {msg}"
    if not write_watcher_script():
        return False, "cannot write watcher script"
    cfg_path = write_conductor_config(port)
    if not cfg_path:
        return False, "cannot render the conductor config"
    if not write_run_conductor_cmd():
        return False, "cannot write the conductor launcher"
    tp = time.perf_counter()
    pid = proxy_pid(port)
    _p("pid", tp)
    if pid is None:
        return False, (
            f"refused: nothing is listening on port {port} — start your "
            "proxy (clash / v2ray / sing-box / ...) first"
        )
    # Warm the chain AND make the proxy hold an established connection to
    # its remote server, so the setup script can snapshot that server IP.
    tw = time.perf_counter()
    ok, warm = warm_request(port, timeout=8)
    _p("warm", tw)
    if not ok:
        detected = detect_proxy_port(pid)
        if detected and detected != port and proxy_alive(detected):
            return False, (
                f"refused: nothing working on port {port}; the proxy "
                f"listens on {detected} — fill that port in"
            )
        return False, f"refused: proxy on port {port} not responding ({warm})"
    script = write_setup_script()
    if not script:
        return False, "cannot write elevation script"
    try:
        SETUP_RESULT_FILE.unlink(missing_ok=True)
    except OSError:
        pass
    te = time.perf_counter()
    ok, out = _elevate_nowait(script, ["-ProxyPort", str(port)])
    _p("elev-start", te)
    # A declined prompt is known the moment it is answered: settle at once
    # (it used to be noticed only after the two-minute poll below, so the
    # pill sat in "enabling" for two minutes after the user said No).
    if _elevation_refused(out):
        return False, "UAC prompt declined"
    # The UAC click can take as long as the user likes and the script has
    # real work (~10-30 s); poll its result file, falling back to the
    # route check, instead of a blind -Wait (which also waits out the
    # script's never-exiting watcher child and burned ~180 s per toggle).
    tl = time.perf_counter()
    deadline = time.time() + 120.0
    marker = ""
    while time.time() < deadline:
        marker = _read_text_file(SETUP_RESULT_FILE)
        if marker or is_up():
            break
        time.sleep(1.0)
    _p("poll", tl)
    if _elevation_refused(out):
        return False, "UAC prompt declined"
    if marker.startswith("SETUP-ERROR"):
        # The script's own trap named the failing step.
        return False, "setup failed: %s" % marker[12:].strip()[:160]
    if "PROXY-NOT-LISTENING" in marker or "PROXY-NOT-LISTENING" in out:
        return False, (
            f"proxy not listening on port {port} (seen from elevated session)"
        )
    if "MISSING-TOOLS" in marker or "MISSING-TOOLS" in out:
        return False, "tools missing (seen from elevated session)"
    if "NO-CONDUCTOR-CONFIG" in marker or "NO-CONDUCTOR-CONFIG" in out:
        return False, "conductor config missing (seen from elevated session)"
    if "NO-CONDUCTOR-LAUNCHER" in marker or "NO-CONDUCTOR-LAUNCHER" in out:
        return False, "conductor launcher missing (seen from elevated session)"
    if "NO-SERVER-IPS" in marker or "NO-SERVER-IPS" in out:
        return False, (
            "refused: the proxy has no visible remote server connection — "
            "open a page through it first, then toggle again"
        )
    if "ADAPTER-TIMEOUT" in marker or "ADAPTER-TIMEOUT" in out:
        return False, "wintun adapter did not come up"
    if not is_up():
        if not marker:
            return False, "setup did not complete (no result from the elevated script)"
        return False, "routes did not appear after setup"
    tw2 = time.perf_counter()
    ok2, warm2 = warm_request(port, timeout=12)
    _p("warm2", tw2)
    # The forwarder answers phone DNS queries; give it a moment to bind.
    tf = time.perf_counter()
    fwd_ok, fwd_msg = False, ""
    deadline = 15.0
    while deadline > 0:
        fwd_ok, fwd_msg = dns_forwarder.probe(timeout=3)
        if fwd_ok:
            break
        time.sleep(1.0)
        deadline -= 1.0
    _p("fwd", tf)
    tail = f"; DNS forwarder: {fwd_msg}" if fwd_ok else \
        f"; WARNING: DNS forwarder not answering ({fwd_msg})"
    perf_line = " [setup %.1fs: %s]" % (
        time.perf_counter() - t0, " ".join(perf))
    if ok2:
        return True, "virtual adapter up — routed traffic now flows through the proxy" + perf_line + tail
    return True, (
        "virtual adapter up, but the post-check request failed "
        f"({warm2}) — try toggling off/on" + perf_line + tail
    )


def clear_stale_session_files() -> None:
    """Drop the bookkeeping files a reboot/crash while ON leaves behind.

    Routes and the adapter die with the OS session; the files do not. They
    live in the app directory, so clearing them needs no elevation and a
    later teardown does not pop a UAC prompt just to delete two text files.
    """
    for path in (STATE_FILE, ESCAPE_FILE, DIRECT_PINS_FILE):
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass


def teardown() -> tuple[bool, str]:
    """Tear the virtual adapter and all its routes down."""
    if (not is_up() and not conductor_running() and not legacy_tun2socks_running()
            and not dns_forwarder.process_running()):
        # Nothing is running. Stale bookkeeping files (a reboot while ON)
        # go without elevation; firewall rules need the elevated script.
        rules_left = _fw_rule_count()
        stale_files = (STATE_FILE.exists() or ESCAPE_FILE.exists()
                       or DIRECT_PINS_FILE.exists())
        if rules_left == 0:
            if stale_files:
                clear_stale_session_files()
                return True, "already down (stale session files cleared)"
            return True, "already down"
        if not stale_files and rules_left < 0:
            # PowerShell could not read the store; assume nothing to do.
            return True, "already down"
    script = write_teardown_script()
    if not script:
        return False, "cannot write elevation script"
    ok, out = _elevate(script, [])
    if _elevation_refused(out):
        return False, "UAC prompt declined"
    deadline = 30.0
    while deadline > 0:
        if not is_up() and not conductor_running() and not legacy_tun2socks_running():
            return True, "virtual adapter down — direct routing restored"
        time.sleep(1.0)
        deadline -= 1.0
    return False, "teardown did not complete — check routes manually"


# ---------------- Config-driven direct-exclude pins ----------------

# Same exclusions the watcher applies to observed remote IPs: private,
# link-local, multicast and CGNAT ranges never need an escape route.
_PRIVATE_V4_RE = re.compile(
    r"^(127\.|10\.|192\.168\.|172\.(1[6-9]|2[0-9]|3[01])\.|169\.254\.|"
    r"100\.(6[4-9]|[7-9][0-9]|1[01][0-9]|12[0-7])\.|0\.0\.0\.0|224\.|255\.)")
_PRIVATE_V6_RE = re.compile(r"^(fc|fd|fe80)")


def resolve_direct_pins(entries: list[str]) -> tuple[list[str], list[str]]:
    """把 config.json tunnel_direct_domains 解析成可 pin 的 IP 清单。

    纯 IP 原样保留；域名解析出全部 A/AAAA 记录；私有/链路本地/保留地址
    跳过（它们不需要逃逸路由）。解析连做三轮取并集：同一个解析器的答案
    本身就在秒级轮换（2026-12-06 实测 ark 一轮 101.126.7.76、下一轮
    101.126.13.31），单轮只能钉住一部分成员。返回 (ips, unresolved)，
    后者每项形如 "entry: reason"，供 worker 事件日志如实上报。轮换中
    仍漏掉的成员由 watcher 活体重解析补齐（~3 s 收敛）。
    """
    ips: list[str] = []
    unresolved: list[str] = []
    rounds = 3
    for entry in entries:
        entry = entry.strip()
        if not entry:
            continue
        found = False
        last_exc: OSError | None = None
        for attempt in range(rounds):
            try:
                infos = socket.getaddrinfo(entry, None, proto=socket.IPPROTO_TCP)
            except OSError as exc:
                last_exc = exc
                continue
            for info in infos:
                ip = info[4][0]
                if "%" in ip:  # v6 scope id (link-local) - never routable here
                    continue
                if ":" in ip:
                    if ip in ("::", "::1") or _PRIVATE_V6_RE.match(ip):
                        continue
                elif _PRIVATE_V4_RE.match(ip):
                    continue
                found = True
                if ip not in ips:
                    ips.append(ip)
            if attempt + 1 < rounds:
                time.sleep(0.25)
        if not found:
            # All rounds failed - report exactly one note per entry, the
            # resolver error if any round raised, else the no-answer note.
            if last_exc is not None:
                unresolved.append("%s: %s" % (entry, last_exc))
            else:
                unresolved.append("%s: no public address resolved" % entry)
    return ips, unresolved


def write_direct_pins_file(ips: list[str]) -> bool:
    """Click-time fresh pin set, consumed by setup and the watcher."""
    try:
        DIRECT_PINS_FILE.write_text(
            "\n".join(ips) + ("\n" if ips else ""), encoding="utf-8")
        return True
    except OSError:
        return False


def read_direct_pins_file() -> list[str]:
    try:
        return [ln.strip() for ln in
                DIRECT_PINS_FILE.read_text(encoding="utf-8").splitlines()
                if ln.strip()]
    except OSError:
        return []


def direct_pin_status(ips: list[str]) -> tuple[int, int, str]:
    """物理网卡上（metric 1 主机路由）实际在位的直连 pin 数。

    只读 Get-NetRoute，无需提权。前缀两侧都按 IPAddress 字节归一化比较，
    避免 v6 压缩写法不一致造成误报。返回 (present, total, note)：部分在位
    是 CDN 轮换后的正常中间态（watcher ~70 s 内补齐）；0 条在位意味着这些
    目标在 ON 下必死，pill 不得变绿。
    """
    total = len(ips)
    if not total:
        return 0, 0, "no direct-exclude entries"
    want = ",".join("'%s/%s'" % (ip, "128" if ":" in ip else "32")
                    for ip in ips)
    ps = (
        "$want = @(%s); "
        "$norm = { param($list) @($list | ForEach-Object { "
        "$p = $_ -split '/'; "
        "try { ([System.Net.IPAddress]::Parse($p[0])).GetAddressBytes() -join '.' } "
        "catch { $p[0] } }) }; "
        "$normWant = & $norm $want; "
        "$normHave = & $norm @(Get-NetRoute -ErrorAction SilentlyContinue | "
        "Where-Object { $_.RouteMetric -eq 1 } | "
        "Select-Object -ExpandProperty DestinationPrefix); "
        "$missing = @($normWant | Where-Object { $normHave -notcontains $_ }); "
        "if ($missing.Count -eq 0) { 'PINS-ALL' } "
        "else { 'PINS-MISSING ' + $missing.Count + ' ' + ($missing -join ',') }"
    ) % want
    ok, out = _run_ps(ps, timeout=30)
    out = (out or "").strip()
    if ok and out.startswith("PINS-ALL"):
        return total, total, "all %d direct pins on the physical adapter" % total
    if ok and out.startswith("PINS-MISSING"):
        parts = out.split(" ", 2)
        missing = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else total
        present = max(0, total - missing)
        detail = parts[2] if len(parts) > 2 else ""
        return present, total, ("direct pins %d/%d present (missing: %s)"
                                % (present, total, detail[:80]))
    return 0, total, "cannot read the route table"


# ---------------- Verification gates ----------------
# OFF must leave the machine exactly as at a fresh boot; ON must be proven
# with components actually answering, not just commands that returned ok.
# Both sides enumerate components; the app turns the results into the
# pill's verdict.

def _adapter_present() -> bool:
    ok, out = _run_ps(
        "if (Get-NetAdapter -Name '%s' -ErrorAction SilentlyContinue) "
        "{ 'PRESENT' } else { 'ABSENT' }" % ADAPTER_NAME, timeout=30)
    return ok and "PRESENT" in out


def _hijack_route_count() -> int:
    """Count of /1-style hijack routes; -1 when PowerShell cannot tell."""
    ok, out = _run_ps(
        "(Get-NetRoute -DestinationPrefix '0.0.0.0/1','128.0.0.0/1',"
        "'::/1','8000::/1' -ErrorAction SilentlyContinue | "
        "Measure-Object).Count", timeout=30)
    if ok and out.strip().isdigit():
        return int(out.strip())
    return -1


def _pin_route_count() -> int:
    """Loop-protection host routes (metric 1) on the physical adapter."""
    ok, out = _run_ps(
        "$physIf = (Get-NetRoute -DestinationPrefix '0.0.0.0/0' "
        "-ErrorAction SilentlyContinue | Sort-Object RouteMetric | "
        "Select-Object -First 1).InterfaceAlias; "
        "(Get-NetRoute -ErrorAction SilentlyContinue | Where-Object { "
        "$_.InterfaceAlias -eq $physIf -and $_.RouteMetric -eq 1 -and "
        "($_.DestinationPrefix -like '*/32' -or "
        "$_.DestinationPrefix -like '*/128') } | Measure-Object).Count",
        timeout=30)
    if ok and out.strip().isdigit():
        return int(out.strip())
    return -1


def dns53_answering(timeout: float = 1.5) -> bool:
    """True when something answers a real DNS query on 127.0.0.1:53."""
    ok, _ = dns_forwarder.probe(timeout=timeout)
    return ok


def _fw_rule_count() -> int:
    """Chain firewall rules still present in the effective (active) store;
    -1 when PowerShell cannot tell."""
    names = ",".join(
        "'%s'" % n for n in (
            NOLOOP_RULE_NAME, FIREWALL_RULE_PREFIX + " UDP",
            FIREWALL_RULE_PREFIX + " TCP") + LEGACY_RULE_NAMES)
    ok, out = _run_ps(
        "(Get-NetFirewallRule -PolicyStore ActiveStore -DisplayName %s "
        "-ErrorAction SilentlyContinue | Measure-Object).Count" % names,
        timeout=30)
    if ok and out.strip().isdigit():
        return int(out.strip())
    return -1


def verify_down() -> list[tuple[str, bool, str]]:
    """OFF checklist: every session-scoped component must be gone."""
    checks: list[tuple[str, bool, str]] = []
    dead = not conductor_running() and not legacy_tun2socks_running()
    checks.append(("conductor", dead,
                   "process gone" if dead
                   else ("deckins-conductor.exe still running" if conductor_running()
                         else "legacy tun2socks.exe still running")))
    absent = not _adapter_present()
    checks.append(("adapter", absent,
                   "%s absent" % ADAPTER_NAME if absent
                   else "%s still present" % ADAPTER_NAME))
    hijack = _hijack_route_count()
    checks.append(("hijack-routes", hijack == 0,
                   "none left" if hijack == 0
                   else "%d hijack routes left (or unknown)" % hijack))
    pins = _pin_route_count()
    checks.append(("pin-routes", pins == 0,
                   "none left" if pins == 0
                   else "%d pin routes left (or unknown)" % pins))
    rules = _fw_rule_count()
    checks.append(("firewall-rules", rules == 0,
                   "none left" if rules == 0
                   else "%d chain rules left (or unknown)" % rules))
    silent = not dns_forwarder.process_running() and not dns53_answering()
    checks.append(("dns-forwarder", silent,
                   "port 53 silent" if silent else "port 53 still serving"))
    gone = (not STATE_FILE.exists() and not ESCAPE_FILE.exists()
            and not DIRECT_PINS_FILE.exists())
    checks.append(("state-files", gone,
                   "clean" if gone
                   else "vpn_tun_state/escape/direct-pins files remain"))
    return checks


def verify_up() -> list[tuple[str, bool, str]]:
    """ON checklist: the local half of the chain must actually answer."""
    checks: list[tuple[str, bool, str]] = []
    live = conductor_running()
    checks.append(("conductor", live,
                   "running" if live else "process not found"))
    up = is_up()
    checks.append(("adapter", up,
                   "adapter + hijack routes in" if up
                   else "adapter or /1 routes missing"))
    dns_ok, dns_detail = dns_forwarder.probe(timeout=4.0)
    checks.append(("dns-forwarder", dns_ok, dns_detail))
    return checks


# ---------------- Elevated force-clean (OFF leftovers) ----------------

# Every firewall rule the chain creates, and the snippet that removes them
# from both stores. The rules are created in ActiveStore (runtime only), so
# a reboot drops them by itself; teardown / force-clean / watcher cleanup
# drop them explicitly so OFF equals a fresh boot even without one.
NOLOOP_RULE_NAME = "CrDeckInspector Proxy No-Loop"
LEGACY_RULE_NAMES = ("CrDeckInspector Block QUIC exit-node",)
FIREWALL_CLEANUP_PS = "\n".join(
    ["# Chain firewall rules (both stores): nothing may survive OFF."]
    + ["foreach ($store in 'PersistentStore', 'ActiveStore') {\n"
       "    Get-NetFirewallRule -DisplayName '%s' -PolicyStore $store `\n"
       "        -ErrorAction SilentlyContinue |\n"
       "        Remove-NetFirewallRule -ErrorAction SilentlyContinue\n"
       "}" % name
       for name in (NOLOOP_RULE_NAME,
                    FIREWALL_RULE_PREFIX + " UDP",
                    FIREWALL_RULE_PREFIX + " TCP")
       + LEGACY_RULE_NAMES])


FORCE_CLEAN_SCRIPT_NAME = "force_clean_vpn_tun.ps1"
FORCE_CLEAN_RESULT_FILE = APP_DIR / "force_clean_result.txt"
FORCE_CLEAN_SCRIPT_TEMPLATE = r"""
# One-shot elevated scrub for whatever a normal teardown left behind:
# kill every chain process, flush every session route, drop state files.
$ErrorActionPreference = 'Continue'
$result = '@@FORCE_RESULT_FILE@@'
Get-CimInstance Win32_Process -Filter "Name='powershell.exe'" -ErrorAction SilentlyContinue |
    Where-Object { $_.CommandLine -like '*@@WATCHER@@*' } |
    ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
Get-Process -Name 'deckins-conductor', 'tun2socks' -ErrorAction SilentlyContinue |
    Stop-Process -Force -ErrorAction SilentlyContinue
Get-CimInstance Win32_Process -Filter "Name='pythonw.exe'" -ErrorAction SilentlyContinue |
    Where-Object { $_.CommandLine -like '*@@FORWARDER@@*' } |
    ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
# Anything still listening on :53 whose owner is python dies here; a
# non-python owner is noted instead of killed (never shoot blind).
$left53 = @()
Get-NetTCPConnection -LocalPort 53 -State Listen -ErrorAction SilentlyContinue |
    Select-Object -ExpandProperty OwningProcess -Unique | ForEach-Object {
        $p = Get-Process -Id $_ -ErrorAction SilentlyContinue
        if ($p -and $p.ProcessName -match 'python') {
            Stop-Process -Id $_ -Force -ErrorAction SilentlyContinue
        } elseif ($p) { $left53 += $p.ProcessName }
    }
Get-NetUDPEndpoint -LocalPort 53 -ErrorAction SilentlyContinue |
    Select-Object -ExpandProperty OwningProcess -Unique | ForEach-Object {
        $p = Get-Process -Id $_ -ErrorAction SilentlyContinue
        if ($p -and $p.ProcessName -match 'python') {
            Stop-Process -Id $_ -Force -ErrorAction SilentlyContinue
        } elseif ($p) { $left53 += $p.ProcessName }
    }
Get-NetRoute -DestinationPrefix '0.0.0.0/1','128.0.0.0/1','::/1','8000::/1' `
    -ErrorAction SilentlyContinue |
    Remove-NetRoute -Confirm:$false -ErrorAction SilentlyContinue

@@FIREWALL_CLEANUP_PS@@

$physIf = (Get-NetRoute -DestinationPrefix '0.0.0.0/0' -ErrorAction SilentlyContinue |
    Sort-Object RouteMetric | Select-Object -First 1).InterfaceAlias
Get-NetRoute -ErrorAction SilentlyContinue |
    Where-Object { $_.InterfaceAlias -eq $physIf -and $_.RouteMetric -eq 1 -and
                   ($_.DestinationPrefix -like '*/32' -or $_.DestinationPrefix -like '*/128') } |
    Remove-NetRoute -Confirm:$false -ErrorAction SilentlyContinue
Get-NetAdapter -Name '@@ADAPTER@@' -ErrorAction SilentlyContinue |
    ForEach-Object { Disable-NetAdapter -Name '@@ADAPTER@@' -Confirm:$false -ErrorAction SilentlyContinue }
# Exit-node forwarding back to its fresh-boot value (Disabled).
Set-NetIPInterface -InterfaceAlias 'Tailscale' -AddressFamily IPv4 `
    -Forwarding Disabled -ErrorAction SilentlyContinue
Remove-Item '@@STATE_FILE@@', '@@ESCAPE_FILE@@', '@@PINS_FILE@@', '@@CONDUCTOR_LOG@@' -ErrorAction SilentlyContinue
Set-Content -Path $result -Value ('FORCE-CLEAN-OK' + $(if ($left53) { ' | port53-held-by: ' + ($left53 -join ',') } else { '' }))
Write-Host 'FORCE-CLEAN-OK'
"""


def force_clean() -> tuple[bool, str]:
    """Elevated scrub for anything a normal teardown left behind."""
    text = FORCE_CLEAN_SCRIPT_TEMPLATE
    for token, value in (
        ("@@WATCHER@@", WATCHER_SCRIPT_NAME),
        ("@@FORWARDER@@", FORWARDER_SCRIPT_NAME),
        ("@@ADAPTER@@", ADAPTER_NAME),
        ("@@STATE_FILE@@", str(STATE_FILE)),
        ("@@ESCAPE_FILE@@", str(ESCAPE_FILE)),
        ("@@PINS_FILE@@", str(DIRECT_PINS_FILE)),
        ("@@FORCE_RESULT_FILE@@", str(FORCE_CLEAN_RESULT_FILE)),
        ("@@FIREWALL_CLEANUP_PS@@", FIREWALL_CLEANUP_PS),
    ):
        text = text.replace(token, value)
    script = _write_script(FORCE_CLEAN_SCRIPT_NAME, text)
    if not script:
        return False, "cannot write force-clean script"
    try:
        FORCE_CLEAN_RESULT_FILE.unlink()
    except OSError:
        pass
    ok, out = _elevate_nowait(script, [])
    if _elevation_refused(out):
        return False, "UAC prompt declined"
    deadline = 45.0
    while deadline > 0:
        if FORCE_CLEAN_RESULT_FILE.exists():
            return True, "force-clean completed"
        time.sleep(1.0)
        deadline -= 1.0
    return False, "force-clean did not report back"
