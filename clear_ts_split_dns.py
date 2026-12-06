"""Clear the Tailscale split-DNS entries the network-proxy chain leaves behind.

stop.bat calls this after force-killing the app. A stop without OFF (the
pill still on, app killed or machine rebooted) leaves the tailnet's
restricted resolvers pointing at this PC, while the DoH forwarder that
answered them is gone with the app. Only entries whose resolvers all point
at this PC's Tailscale address are removed; this machine's own DNS settings
are never touched.

Prints one "[ts-dns]" line. Exit code 0 = nothing of ours is left,
1 = unknown or something is still there.
"""

from __future__ import annotations

import sys
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent


def main() -> int:
    sys.path.insert(0, str(APP_DIR))
    import dns_forwarder
    import tailscale_dns
    from browser_auto_api.config import load_config

    app_cfg = load_config() or {}
    token = str(app_cfg.get("tailscale_api_token") or "").strip()
    try:
        proxy_port = int(app_cfg.get("vpn_proxy_port") or 0) or None
    except (TypeError, ValueError):
        proxy_port = None
    # The API is asked directly first; the proxy port is only the fallback.
    ok, msg = tailscale_dns.remove_ours(
        token, dns_forwarder.tailscale_ipv4() or "", proxy_port)
    print("[ts-dns] " + msg)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
