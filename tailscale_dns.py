"""Tailscale tailnet split-DNS management via the v2 API.

The phone, while using this PC as its exit node, normally resolves ALL
names through the exit node (the PC's ISP resolver — poisoned for
Google/YouTube). A restricted (split-DNS) nameserver pointing at this
machine's Tailscale IPv4, restricted to the proxy-relevant domains and
marked "use with exit node", sends exactly those queries to the local DoH
forwarder (dns_forwarder.py) instead.

API surface used (api.tailscale.com/api/v2, bearer token):
  GET  /tailnet/-/dns/configuration   -> full DnsConfiguration
  POST /tailnet/-/dns/configuration   -> replace it (round-trips every
      field so MagicDNS / global nameservers / search paths survive).

All helpers are best-effort: they return (ok, message) and never raise.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request

API_BASE = "https://api.tailscale.com/api/v2"
_TIMEOUT = 20.0


def _request(method: str, path: str, token: str, payload=None,
             proxy_port: int | None = None, timeout: float = _TIMEOUT):
    """One API call; returns (status_code, body_bytes) or raises."""
    handlers = {}
    if proxy_port:
        try:
            proxy = urllib.request.ProxyHandler({
                "http": f"http://127.0.0.1:{proxy_port}",
                "https": f"http://127.0.0.1:{proxy_port}",
            })
            handlers["proxy"] = proxy
        except Exception:  # noqa: BLE001
            pass
    opener = urllib.request.build_opener(*handlers.values())
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(
        API_BASE + path, data=data, method=method,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        },
    )
    with opener.open(req, timeout=timeout) as resp:
        return resp.status, resp.read(1 << 20)


def _try_request(method, path, token, payload, proxy_port, timeout=_TIMEOUT):
    """Direct first, then through the proxy; returns (ok, status, body)."""
    last = ""
    for port in (None, proxy_port):
        try:
            status, body = _request(method, path, token, payload, port, timeout)
            return True, status, body
        except urllib.error.HTTPError as exc:
            detail = exc.read(1024).decode("utf-8", "replace").strip()
            return False, exc.code, detail
        except Exception as exc:  # noqa: BLE001
            last = repr(exc)[:200]
    return False, 0, last


def _normalize(domain: str) -> str:
    return str(domain).strip().lower().rstrip(".")


def _entry_is_ours(resolvers, resolver_ip: str) -> bool:
    if not isinstance(resolvers, list) or not resolvers:
        return False
    return all(
        isinstance(r, dict) and str(r.get("address", "")).lower() == resolver_ip
        for r in resolvers
    )


def get_dns_configuration(token: str, proxy_port: int | None = None):
    ok, status, body = _try_request("GET", "/tailnet/-/dns/configuration",
                                    token, None, proxy_port)
    if not ok:
        return None, f"GET dns configuration failed: HTTP {status} {body[:160]}"
    try:
        return json.loads(body.decode("utf-8")), "ok"
    except ValueError:
        return None, "GET returned non-JSON"


def _post_configuration(token, cfg, proxy_port):
    ok, status, body = _try_request("POST", "/tailnet/-/dns/configuration",
                                    token, cfg, proxy_port)
    if not ok:
        return False, f"POST dns configuration failed: HTTP {status} {body[:160]}"
    return True, "ok"


def apply_split_dns(token: str, domains: list[str], resolver_ip: str,
                    proxy_port: int | None = None) -> tuple[bool, str]:
    """Add/refresh our restricted nameserver entries; keeps all others."""
    if not token:
        return False, "no API token"
    if not resolver_ip:
        return False, "cannot resolve this machine's Tailscale IPv4"
    cfg, msg = get_dns_configuration(token, proxy_port)
    if cfg is None:
        return False, msg
    split = cfg.get("splitDNS")
    if not isinstance(split, dict):
        split = {}
    entry = [{"address": resolver_ip, "useWithExitNode": True}]
    changed = False
    for domain in domains:
        name = _normalize(domain)
        if not name:
            continue
        current = None
        for key, value in split.items():
            if _normalize(key) == name:
                current = value
                break
        if not _entry_is_ours(current, resolver_ip):
            split[name] = entry
            changed = True
    if not changed:
        return True, f"split DNS already up to date ({len(domains)} domains)"
    cfg["splitDNS"] = split
    ok, msg = _post_configuration(token, cfg, proxy_port)
    if ok:
        return True, f"split DNS set: {resolver_ip} for {len(domains)} domains"
    return False, msg


def remove_split_dns(token: str, domains: list[str], resolver_ip: str,
                     proxy_port: int | None = None) -> tuple[bool, str]:
    """Drop only entries whose resolvers are all ours; keeps all others."""
    if not token:
        return False, "no API token"
    cfg, msg = get_dns_configuration(token, proxy_port)
    if cfg is None:
        return False, msg
    split = cfg.get("splitDNS")
    if not isinstance(split, dict) or not split:
        return True, "split DNS already empty"
    wanted = {_normalize(d) for d in domains if _normalize(d)}
    kept = {}
    removed = []
    for key, value in split.items():
        if _normalize(key) in wanted and _entry_is_ours(value, resolver_ip):
            removed.append(_normalize(key))
        else:
            kept[key] = value
    if not removed:
        return True, "no matching split-DNS entries to remove"
    cfg["splitDNS"] = kept
    ok, msg = _post_configuration(token, cfg, proxy_port)
    if ok:
        return True, f"split DNS removed for {len(removed)} domains"
    return False, msg


def _ours(split, resolver_ip: str) -> list[str]:
    """Split-DNS keys whose resolvers all point at the given address."""
    if not isinstance(split, dict) or not resolver_ip:
        return []
    return [str(key) for key, value in split.items()
            if _entry_is_ours(value, resolver_ip)]


def remove_ours(token: str, resolver_ip: str,
                proxy_port: int | None = None) -> tuple[bool, str]:
    """Drop every split-DNS entry whose resolvers all point at this machine.

    Takes the keys it finds as they are, so domains that left the list
    (or were added by hand against this PC) go too: an unclean exit
    leaves nothing behind. Unknown is never reported as clean - ok is
    False when the tailnet config could not be read or the result not
    verified.
    """
    if not token:
        return False, "no API token: entries left as they are"
    address = (resolver_ip or "").lower()
    if not address:
        return False, ("this machine's Tailscale IPv4 is unknown: "
                       "entries left as they are")
    cfg, msg = get_dns_configuration(token, proxy_port)
    if cfg is None:
        return False, f"config unreadable, nothing changed ({msg[:80]})"
    ours = _ours(cfg.get("splitDNS"), address)
    if not ours:
        return True, "nothing to clear: no split-DNS entry points at this PC"
    ok, msg = remove_split_dns(token, ours, address, proxy_port)
    if not ok:
        return False, msg
    cfg, msg = get_dns_configuration(token, proxy_port)
    if cfg is None:
        return False, ("run but UNVERIFIED, config unreadable afterwards "
                       f"({msg[:60]})")
    left = _ours(cfg.get("splitDNS"), address)
    if left:
        return False, f"{len(left)} of {len(ours)} entries still point at this PC"
    return True, (f"{len(ours)} split-DNS entries removed, "
                  "none point at this PC anymore")
