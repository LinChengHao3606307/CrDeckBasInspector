"""Tailscale exit-node toggle helpers.

While advertising, other tailnet devices (e.g. the phone) may route their
internet traffic through this PC. Forwarded traffic is SNATed to this
machine's own address, so it then follows the PC's normal routing table —
an active TUN/route-based VPN therefore captures it too. A user-mode
"system proxy" (HTTP proxy settings) cannot capture such packets; that is
a protocol-level limitation, not something this app can change.

All helpers are best-effort: they return (ok, message) and never raise.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import urllib.error
import urllib.request
from pathlib import Path

_TS_TIMEOUT = 20.0


def cli_path() -> str | None:
    """Absolute path of the tailscale CLI, or None when not installed."""
    return shutil.which("tailscale")


def _run(args: list[str], timeout: float = _TS_TIMEOUT) -> tuple[bool, str]:
    exe = cli_path()
    if exe is None:
        return False, "tailscale CLI not found in PATH"
    try:
        proc = subprocess.run(
            [exe, *args],
            capture_output=True,
            text=True,
            errors="ignore",
            timeout=timeout,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except subprocess.TimeoutExpired:
        return False, "tailscale command timed out"
    except Exception as exc:  # noqa: BLE001 - report anything to the UI
        return False, repr(exc)
    out = ((proc.stdout or "") + (proc.stderr or "")).strip()
    if proc.returncode != 0:
        return False, out or "tailscale exited with code %d" % proc.returncode
    return True, out


def advertising() -> bool:
    """Read the current --advertise-exit-node preference (False on any error)."""
    ok, out = _run(["debug", "prefs"])
    if not ok:
        return False
    try:
        prefs = json.loads(out)
    except ValueError:
        return False
    routes = prefs.get("AdvertiseRoutes") or []
    for route in routes:
        value = route.get("Route") if isinstance(route, dict) else route
        if value in ("0.0.0.0/0", "::/0"):
            return True
    return False


def enable() -> tuple[bool, str]:
    ok, out = _run(["set", "--advertise-exit-node=true"])
    if ok and advertising():
        return True, "exit node advertised (tailscale approved this device)"
    if ok:
        return False, "command ok but advertisement not visible in prefs"
    return False, out


def disable() -> tuple[bool, str]:
    ok, out = _run(["set", "--advertise-exit-node=false"])
    if ok and not advertising():
        return True, "exit node off (advertisement removed)"
    if ok:
        return False, "command ok but advertisement still visible in prefs"
    return False, out


# ---------------- IP forwarding (Tailscale adapter) ----------------

# Fallback only: the pill's elevated setup script already turns forwarding
# on, so after a reboot ON costs a single UAC prompt. This helper covers
# the rare case of the chain being up while the Tailscale adapter came back
# with forwarding off (Tailscale restarted mid-session).
FORWARDING_SCRIPT_NAME = "enable_ts_forwarding.ps1"
FORWARDING_SCRIPT_TEXT = (
    "# Enables IP forwarding on the Tailscale adapter (needed while this\n"
    "# PC is an exit node). No pause: the caller runs it hidden.\n"
    'Set-NetIPInterface -InterfaceAlias "Tailscale" -Forwarding Enabled\n'
)


def forwarding_enabled() -> bool:
    """Read IPv4 Forwarding on the Tailscale adapter (False on any error)."""
    try:
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             "(Get-NetIPInterface -InterfaceAlias 'Tailscale' "
             "-AddressFamily IPv4).Forwarding"],
            capture_output=True, text=True, errors="ignore", timeout=30,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except Exception:
        return False
    return "Enabled" in (proc.stdout or "")


def write_forwarding_script() -> str | None:
    """Drop the elevation script next to app.py; None when unwritable."""
    path = _root() / FORWARDING_SCRIPT_NAME
    try:
        path.write_text(FORWARDING_SCRIPT_TEXT, encoding="utf-8")
        return str(path)
    except OSError:
        return None


def _root():
    return Path(__file__).resolve().parent


# ---------------- Self route approval (needs admin-console or API token) ----------------

def _self_fields() -> dict:
    ok, out = _run(["status", "--json"])
    if not ok:
        return {}
    try:
        return json.loads(out).get("Self") or {}
    except ValueError:
        return {}


def device_id() -> str | None:
    fields = _self_fields()
    node_id = str(fields.get("NodeID") or "")
    if node_id.isdigit():
        return node_id
    return None


_APPROVED_CACHE: bool | None = None


def approved() -> bool:
    """True when the tailnet has approved 0.0.0.0/0 for this device.

    ``tailscale status --json`` PrimaryRoutes stays empty for exit-node
    devices (known quirk), so this CLI probe alone never turns True here;
    the API-based check below sets the cache once confirmed.
    """
    global _APPROVED_CACHE
    if _APPROVED_CACHE:
        return True
    routes = _self_fields().get("PrimaryRoutes") or []
    for route in routes:
        value = route.get("Route") if isinstance(route, dict) else str(route)
        if value == "0.0.0.0/0":
            _APPROVED_CACHE = True
            return True
    return False


def enabled_via_api(token: str) -> bool:
    """GET /device/{id}/routes; True when 0.0.0.0/0 is in "enabled".

    This is the authoritative approval state (the CLI's PrimaryRoutes is
    not); caches the answer so later approved() calls are free.
    """
    global _APPROVED_CACHE
    device = device_id()
    if not device or not token:
        return False
    url = f"https://api.tailscale.com/api/v2/device/{device}/routes"
    req = urllib.request.Request(
        url, method="GET",
        headers={"Authorization": f"Bearer {token}"},
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read(16384).decode("utf-8", "replace"))
    except Exception:  # noqa: BLE001 - treated as "unknown, not approved"
        return False
    enabled = data.get("enabledRoutes") if isinstance(data, dict) else None
    if isinstance(enabled, list) and "0.0.0.0/0" in [str(r) for r in enabled]:
        _APPROVED_CACHE = True
        return True
    return False


def approve_via_api(token: str) -> tuple[bool, str]:
    """Approve this device's exit-node routes via the Tailscale API."""
    device = device_id()
    if not device:
        return False, "cannot resolve numeric device id for API call"
    url = f"https://api.tailscale.com/api/v2/device/{device}/approved-routes"
    payload = json.dumps({"routes": ["0.0.0.0/0", "::/0"]}).encode("utf-8")
    req = urllib.request.Request(
        url, data=payload, method="POST",
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            body = resp.read(4096).decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        detail = exc.read(512).decode("utf-8", "replace")
        return False, f"HTTP {exc.code}: {detail.strip()}"
    except Exception as exc:  # noqa: BLE001
        return False, repr(exc)
    if approved() or enabled_via_api(token):
        return True, "routes approved via Tailscale API"
    return True, f"API answered 200 ({body.strip()[:80]}) but not visible yet"
