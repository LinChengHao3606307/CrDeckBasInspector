"""Tiny DNS forwarder for tailnet devices (the phone) while the network
proxy pill is ON.

Why: when a phone routes through this PC's Tailscale exit node, its DNS
queries are answered by the exit node's resolver (the ISP DNS), which
returns GFW-poisoned answers for YouTube/Google names. This forwarder is
bound on port 53 at 127.0.0.1, ::1 and the machine's Tailscale IPv4; the
tailnet gets a *restricted* (split-DNS) nameserver pointing at the
Tailscale IP for the proxy-relevant domains, so the phone sends exactly
those queries here. Every query is resolved by DNS-over-HTTPS (dns.google,
then cloudflare-dns.com) through the local proxy's mixed port, so answers are
never poisoned; results are cached honoring their TTL.

It never touches this machine's own resolver settings. Run it detached:

    pythonw dns_forwarder.py --proxy-port 7890

Standard library only (certifi from the venv is used for TLS trust when
available).
"""

from __future__ import annotations

import http.client
import json
import socket
import ssl
import struct
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

try:
    import certifi  # type: ignore
    _CAFILE = certifi.where()
except ImportError:
    _CAFILE = None

APP_DIR = Path(__file__).resolve().parent
LOG_FILE = APP_DIR / "dns_forwarder.log"
STATUS_FILE = APP_DIR / "dns_forwarder_status.json"

DEFAULT_DOMAINS = [
    "youtube.com", "youtu.be", "googlevideo.com", "ytimg.com", "ggpht.com",
    "googleusercontent.com", "gstatic.com", "googleapis.com",
    "gvt1.com", "gvt2.com", "google.com",
]

# TLD sweep appended to DEFAULT_DOMAINS: split-DNS routes are suffix
# matches, so a route for the TLD itself covers every name under it.
# Together these make exit-node clients resolve effectively ALL foreign
# domains through this forwarder (clean DoH via the proxy) — parity with
# running the VPN client on the device itself. .cn is left out on
# purpose: Chinese names resolve faster through the exit node's own
# resolver and are not poisoned.
DEFAULT_TLDS = [
    # core generic
    "com", "net", "org", "info", "biz", "xyz", "online", "site", "store",
    "tech", "app", "dev", "io", "ai", "me", "tv", "cc", "co",
    "gg", "gl", "it", "so", "sh", "is", "fm", "am", "im", "li", "to",
    # content / community
    "club", "vip", "top", "pro", "wiki", "live", "space", "icu", "fun",
    "games", "media", "network", "software", "digital", "design", "art",
    "blog", "news", "cloud", "link", "page", "zone", "one", "life",
    # country / region commonly used for foreign sites
    "us", "uk", "ca", "au", "de", "fr", "es", "nl", "se", "no", "fi",
    "dk", "ch", "at", "cz", "pl", "hu", "ro", "pt", "gr", "ie", "eu",
    "jp", "kr", "tw", "hk", "mo", "sg", "in", "my", "th", "vn", "ph",
    "id", "tr", "il", "ae", "za", "mx", "br", "ar", "cl", "pe", "ru",
    "ua", "kz", "nz",
]

UPSTREAMS = [
    ("dns.google", "/dns-query"),
    ("cloudflare-dns.com", "/dns-query"),
]

DNS_PORT = 53
EDNS_PAYLOAD = 1232
CACHE_MAX = 1024
LOG_MAX_BYTES = 512 * 1024

_SSL_CTX = ssl.create_default_context(cafile=_CAFILE)

_lock = threading.Lock()
_cache: dict[tuple[str, int], tuple[float, bytes]] = {}
_stats = {"queries": 0, "hits": 0, "misses": 0, "upstream_fail": 0,
          "aaaa_empty": 0, "started": time.time()}


def _log(line: str) -> None:
    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    line = f"{stamp} {line}"
    if sys.stdout is not None:
        try:
            print(line, flush=True)
        except OSError:
            pass
    try:
        if LOG_FILE.exists() and LOG_FILE.stat().st_size > LOG_MAX_BYTES:
            LOG_FILE.write_text("", encoding="utf-8")
        with open(LOG_FILE, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except OSError:
        pass


def proxy_dns_domains(cfg: dict | None = None) -> list[str]:
    """Domains the tailnet split-DNS route should cover (config-overridable)."""
    if cfg is None:
        try:
            sys.path.insert(0, str(APP_DIR))
            from browser_auto_api.config import load_config
            cfg = load_config()
        except Exception:  # noqa: BLE001 - standalone run without the package
            cfg = {}
    domains = (cfg or {}).get("proxy_dns_domains")
    if isinstance(domains, list) and domains:
        return [str(d).strip().lower().rstrip(".") for d in domains if str(d).strip()]
    # Whitelist mode: the proxy-relevant domains PLUS a TLD sweep.
    # Tailscale ignores global resolvers while an exit node is in use
    # (only restricted nameservers with "use with exit node" apply), and
    # a "." root key is accepted by the API but silently inert on
    # clients. Suffix routes for the popular TLDs are honored normally
    # and give full-parity clean resolution for everything except .cn,
    # which deliberately keeps the exit node's own (fast, unpoisoned for
    # Chinese names) resolver.
    return list(DEFAULT_DOMAINS) + list(DEFAULT_TLDS)


def tailscale_ipv4() -> str | None:
    """This machine's Tailscale IPv4 via the CLI; None when unavailable."""
    try:
        proc = subprocess.run(
            ["tailscale", "ip", "-4"],
            capture_output=True, text=True, errors="ignore", timeout=15,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except Exception:  # noqa: BLE001
        return None
    for line in (proc.stdout or "").splitlines():
        line = line.strip()
        if line.count(".") == 3 and line.split(".")[0] == "100":
            return line
    return None


def process_running() -> bool:
    """True when something is LISTENING on TCP 127.0.0.1:53.

    Deliberately port-based: the forwarder runs elevated, and a
    non-elevated caller cannot read an elevated process's command line.
    """
    ps = ("if (Get-NetTCPConnection -LocalAddress 127.0.0.1 -LocalPort 53 "
          "-State Listen -ErrorAction SilentlyContinue) { 'YES' } else { 'NO' }")
    try:
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps],
            capture_output=True, text=True, errors="ignore", timeout=30,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except Exception:  # noqa: BLE001
        return False
    return "YES" in (proc.stdout or "")


# ---------------- minimal DNS message handling ----------------

def _skip_name(data: bytes, off: int) -> int:
    """End offset after a (possibly compressed) domain name."""
    end = len(data)
    while True:
        if off >= end:
            raise ValueError("name runs past end")
        b = data[off]
        if b == 0:
            return off + 1
        if b & 0xC0 == 0xC0:
            if off + 1 >= end:
                raise ValueError("truncated pointer")
            return off + 2
        if off + 1 + b > end:
            raise ValueError("truncated label")
        off += 1 + b


def parse_question(data: bytes) -> tuple[str, int, int]:
    """(name, qtype, end-offset) of the first question; no compression."""
    if len(data) < 12:
        raise ValueError("short header")
    qdcount = struct.unpack("!H", data[4:6])[0]
    if qdcount != 1:
        raise ValueError("qdcount != 1")
    off = 12
    labels: list[str] = []
    while True:
        b = data[off]
        if b & 0xC0:
            raise ValueError("compressed question")
        if b == 0:
            off += 1
            break
        if off + 1 + b > len(data):
            raise ValueError("truncated label")
        labels.append(data[off + 1:off + 1 + b].decode("latin1"))
        off += 1 + b
    qtype, _qclass = struct.unpack("!HH", data[off:off + 4])
    return ".".join(labels) or ".", qtype, off + 4


def build_query(name: str, qtype: int, qid: int) -> bytes:
    """Fresh upstream query: RD set, one question, EDNS0 payload."""
    header = struct.pack("!HHHHHH", qid, 0x0100, 1, 0, 0, 0)
    qname = b"".join(bytes([len(p)]) + p.encode("latin1")
                     for p in name.rstrip(".").split(".")) + b"\x00"
    opt = b"\x00" + struct.pack("!HHIH", 41, EDNS_PAYLOAD, 0, 0)
    return header + qname + struct.pack("!HH", qtype, 1) + opt


def walk_records(data: bytes):
    """Yield (rtype, ttl, rdata) for every record in the three sections."""
    _id, _flags, qd, an, ns, ar = struct.unpack("!HHHHHH", data[:12])
    off = 12
    for _ in range(qd):
        off = _skip_name(data, off)
        off += 4
    for _ in range(an + ns + ar):
        off = _skip_name(data, off)
        rtype, _cls, ttl, rdlen = struct.unpack("!HHIH", data[off:off + 10])
        off += 10
        rdata = data[off:off + rdlen]
        if len(rdata) < rdlen:
            raise ValueError("truncated rdata")
        off += rdlen
        yield rtype, ttl, rdata


def min_ttl(data: bytes) -> int | None:
    ttls = [ttl for rtype, ttl, _rd in walk_records(data) if rtype != 41]
    return min(ttls) if ttls else None


def first_a(data: bytes) -> str | None:
    for rtype, _ttl, rd in walk_records(data):
        if rtype == 1 and len(rd) == 4:
            return ".".join(str(b) for b in rd)
    return None


def swap_id(data: bytes, qid: int) -> bytes:
    return struct.pack("!H", qid) + data[2:]


def servfail(query: bytes, rcode: int = 2) -> bytes:
    """Reply with the client's question echoed and an error rcode."""
    try:
        qend = parse_question(query)[2]
        question = query[12:qend]
        flags = 0x8100 | (rcode & 0xF)  # QR | RD | rcode
        header = struct.pack("!HHHHHH", struct.unpack("!H", query[:2])[0],
                             flags, 1, 0, 0, 0)
        return header + question
    except Exception:  # noqa: BLE001
        return struct.pack("!HHHHHH", 0, 0x8100 | (rcode & 0xF), 0, 0, 0, 0)


def empty_noerror(query: bytes) -> bytes:
    """Positive empty reply: question echoed, zero answer records."""
    try:
        qend = parse_question(query)[2]
        question = query[12:qend]
        header = struct.pack("!HHHHHH", struct.unpack("!H", query[:2])[0],
                             0x8180, 1, 0, 0, 0)
        return header + question
    except Exception:  # noqa: BLE001
        return struct.pack("!HHHHHH", 0, 0x8180, 0, 0, 0, 0)


# ---------------- IPv6 capability of the proxy backend ----------------
# Whether the SOCKS backend can actually carry IPv6 is the backend's
# business and varies per backend. The forwarder measures it instead of
# assuming: one real request to an IPv6 literal through the SOCKS port.
# AAAA answers flow normally while it works; while it does not, AAAA is
# answered empty so tailnet devices go straight to the working IPv4 path
# instead of trying a dead v6 route first on every new name. Re-measured
# periodically, so a backend that changes behaviour is followed. Nothing
# proxy-specific is read or configured: it is just a request to the port.

_V6_PROBE_HOST = "2606:4700:4700::1111"  # Cloudflare DNS, answers HTTPS
_V6_CHECK_INTERVAL = 120.0
_v6_state = {"works": False, "checked": 0.0, "detail": "not probed yet"}


def _socks_connect(raw: socket.socket, host: str, port: int) -> None:
    """SOCKS5 CONNECT (no auth) to host; raises when the proxy refuses."""
    try:
        addr = socket.inet_pton(socket.AF_INET6, host)
        atyp = 4
    except (OSError, ValueError):
        addr = socket.inet_aton(host)
        atyp = 1
    raw.sendall(b"\x05\x01\x00")
    if raw.recv(2) != b"\x05\x00":
        raise ConnectionError("proxy rejected no-auth")
    raw.sendall(b"\x05\x01\x00" + bytes([atyp]) + addr
                + struct.pack("!H", port))
    reply = b""
    while len(reply) < 4:
        chunk = raw.recv(22 - len(reply))
        if not chunk:
            raise ConnectionError("proxy closed during CONNECT")
        reply += chunk
    if reply[1] != 0:
        raise ConnectionError("proxy CONNECT reply %d" % reply[1])


def probe_v6(proxy_port: int, timeout: float = 6.0) -> tuple[bool, str]:
    """True when a real HTTPS request to an IPv6 literal is answered
    through the SOCKS port. A CONNECT that is merely accepted does not
    count: a backend without v6 routing accepts the handshake and then
    drops the tunnel."""
    raw = None
    try:
        raw = socket.create_connection(("127.0.0.1", proxy_port),
                                       timeout=timeout)
        raw.settimeout(timeout)
        _socks_connect(raw, _V6_PROBE_HOST, 443)
        tls = _SSL_CTX.wrap_socket(raw, server_hostname=_V6_PROBE_HOST)
        raw = tls
        tls.sendall(("GET / HTTP/1.1\r\nHost: [%s]\r\n"
                     "Connection: close\r\n\r\n" % _V6_PROBE_HOST).encode())
        line = tls.recv(64)
        if line.startswith(b"HTTP/"):
            return True, "IPv6 carried (HTTP status received)"
        return False, "tunnel opened but no HTTP answer"
    except Exception as exc:  # noqa: BLE001 - any failure means "no v6"
        return False, "%s: %s" % (type(exc).__name__, str(exc)[:60])
    finally:
        if raw is not None:
            try:
                raw.close()
            except OSError:
                pass


def v6_available(proxy_port: int) -> bool:
    """Cached answer to "does the backend carry IPv6 right now?".

    Read-only and never blocking: the status loop is the one prober, so a
    query thread is never held up by a probe (up to several seconds). Until
    the first measurement it reports False, i.e. no AAAA - harmless for the
    few seconds between "listening" and the start-up probe's result.
    """
    with _lock:
        return bool(_v6_state["works"])


# ---------------- DoH upstream over the local proxy ----------------

class DohUpstream:
    """Keep-alive DoH connections to one host, dialed via HTTP CONNECT."""

    def __init__(self, host: str, path: str, proxy_port: int):
        self.host = host
        self.path = path
        self.proxy_port = proxy_port
        self._conns: list[http.client.HTTPConnection] = []
        self._conn_lock = threading.Lock()

    def _new_conn(self, timeout: float) -> http.client.HTTPConnection:
        raw = socket.create_connection(("127.0.0.1", self.proxy_port),
                                       timeout=timeout)
        raw.settimeout(timeout)
        raw.sendall((f"CONNECT {self.host}:443 HTTP/1.1\r\n"
                     f"Host: {self.host}:443\r\n\r\n").encode("ascii"))
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = raw.recv(4096)
            if not chunk:
                raise ConnectionError("proxy closed during CONNECT")
            buf += chunk
        line = buf.split(b"\r\n", 1)[0]
        if b" 200" not in line:
            raise ConnectionError("CONNECT failed: " + line.decode("latin1"))
        tls = _SSL_CTX.wrap_socket(raw, server_hostname=self.host)
        conn = http.client.HTTPSConnection(self.host, timeout=timeout,
                                           context=_SSL_CTX)
        conn.sock = tls
        return conn

    def _take_conn(self, timeout: float):
        with self._conn_lock:
            if self._conns:
                return self._conns.pop()
        return self._new_conn(timeout)

    def _give_conn(self, conn) -> None:
        with self._conn_lock:
            if len(self._conns) < 4:
                self._conns.append(conn)
            else:
                try:
                    conn.close()
                except OSError:
                    pass

    def query(self, wire: bytes, timeout: float = 6.0) -> bytes:
        conn = self._take_conn(timeout)
        for attempt in (0, 1):  # one silent reconnect on a stale socket
            try:
                conn.request(
                    "POST", self.path, body=wire,
                    headers={"Content-Type": "application/dns-message",
                             "Accept": "application/dns-message"},
                )
                resp = conn.getresponse()
                data = resp.read(65535)
                if resp.status != 200:
                    raise ConnectionError(f"DoH HTTP {resp.status}")
                self._give_conn(conn)
                return data
            except Exception:  # noqa: BLE001
                try:
                    conn.close()
                except OSError:
                    pass
                if attempt:
                    raise
                conn = self._new_conn(timeout)
        raise ConnectionError("unreachable")


_upstreams: list[DohUpstream] = []
# Port of the SOCKS backend this instance serves for; 0 until serve().
_proxy_port = 0


def resolve(name: str, qtype: int, timeout: float = 6.0) -> bytes:
    """Full-chain lookup with cache; raises on upstream failure."""
    key = (name.lower(), qtype)
    now = time.monotonic()
    with _lock:
        entry = _cache.get(key)
        if entry and entry[0] > now:
            _stats["hits"] += 1
            return entry[1]
        if entry:
            _cache.pop(key, None)
    for upstream in _upstreams:
        qid = int(time.monotonic() * 1000) & 0xFFFF
        try:
            wire = upstream.query(build_query(name, qtype, qid), timeout=timeout)
        except Exception:  # noqa: BLE001 - try the next upstream
            continue
        if len(wire) < 12:
            continue
        rcode = struct.unpack("!H", wire[2:4])[0] & 0x000F
        if rcode != 0:
            # Authoritative negative answer (NXDOMAIN etc.): pass through
            # uncached, do not mask it as SERVFAIL.
            with _lock:
                _stats["misses"] += 1
            return swap_id(wire, qid)
        ttl = min_ttl(wire)
        if ttl is not None:
            ttl = max(5, min(int(ttl), 86400))
            with _lock:
                if len(_cache) > CACHE_MAX:
                    expired = [k for k, v in _cache.items() if v[0] <= now]
                    for k in expired:
                        _cache.pop(k, None)
                if len(_cache) > CACHE_MAX:
                    _cache.pop(next(iter(_cache)))
                _cache[key] = (now + ttl, wire)
        with _lock:
            _stats["misses"] += 1
        return swap_id(wire, qid)
    with _lock:
        _stats["upstream_fail"] += 1
    raise ConnectionError("all DoH upstreams failed")


def _handle_query(query: bytes) -> bytes | None:
    """Resolve one client query; None when the datagram is unusable."""
    if len(query) < 12 or len(query) > 4096:
        return None
    try:
        name, qtype, _end = parse_question(query)
    except Exception:  # noqa: BLE001
        return servfail(query, rcode=1)
    try:
        with _lock:
            _stats["queries"] += 1
        if qtype == 28 and _proxy_port and not v6_available(_proxy_port):
            # Backend cannot carry IPv6 right now (measured, see
            # probe_v6): hand out no AAAA so the device uses the path
            # that works, instead of a dead v6 attempt per new name.
            with _lock:
                _stats["aaaa_empty"] += 1
            return empty_noerror(query)
        # The upstream/cache path rebuilds the reply header with its own
        # transaction id; clients (Windows, Android, ...) verify the reply
        # id against their query and silently drop mismatches, so the
        # answer MUST carry the id the client asked with.
        client_qid = struct.unpack("!H", query[:2])[0]
        return swap_id(resolve(name, qtype), client_qid)
    except Exception as exc:  # noqa: BLE001
        _log(f"SERVFAIL {name}/{qtype}: {exc!r:.120}")
        return servfail(query)


# ---------------- servers ----------------

_query_pool = ThreadPoolExecutor(max_workers=32, thread_name_prefix="dnsq")


def _answer(sock: socket.socket, data: bytes, addr) -> None:
    try:
        reply = _handle_query(data)
    except Exception:  # noqa: BLE001 - a worker must never die silently
        return
    if reply:
        try:
            sock.sendto(reply, addr)
        except OSError:
            pass


def _udp_loop(sock: socket.socket) -> None:
    # One query at a time on the recv thread queues everything behind the
    # slowest DoH miss (0.5-2 s via the proxy), so a phone's parallel burst
    # lands past every client's 5 s timeout and reads as "no internet".
    # Recv stays a tight loop; lookups run on the pool. Enlarge the
    # receive buffer so a burst is never dropped at the OS level.
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 262144)
    except OSError:
        pass
    while True:
        try:
            data, addr = sock.recvfrom(4096)
        except OSError:
            break
        _query_pool.submit(_answer, sock, data, addr)


def _tcp_client(conn: socket.socket) -> None:
    try:
        conn.settimeout(10)
        header = b""
        while len(header) < 2:
            chunk = conn.recv(2 - len(header))
            if not chunk:
                return
            header += chunk
        (length,) = struct.unpack("!H", header)
        if not (12 <= length <= 4096):
            return
        data = b""
        while len(data) < length:
            chunk = conn.recv(length - len(data))
            if not chunk:
                return
            data += chunk
        reply = _handle_query(data)
        if reply:
            conn.sendall(struct.pack("!H", len(reply)) + reply)
    except OSError:
        pass
    finally:
        try:
            conn.close()
        except OSError:
            pass


def _tcp_loop(sock: socket.socket) -> None:
    while True:
        try:
            conn, _addr = sock.accept()
        except OSError:
            break
        threading.Thread(target=_tcp_client, args=(conn,), daemon=True).start()


def _status_loop() -> None:
    while True:
        time.sleep(5)
        with _lock:
            snapshot = dict(_stats)
            v6 = dict(_v6_state)
        # Periodic re-measurement rides on this loop: a backend that gains
        # or loses IPv6 (restart with a different outbound, node change)
        # is followed without a forwarder restart.
        if _proxy_port and time.monotonic() - v6["checked"] >= _V6_CHECK_INTERVAL:
            works, detail = probe_v6(_proxy_port)
            with _lock:
                previous = _v6_state["works"]
                _v6_state.update(works=works, detail=detail,
                                 checked=time.monotonic())
            if works != previous:
                _log("IPv6 backend capability changed: %s -> %s (%s)"
                     % (previous, works, detail))
            v6 = dict(_v6_state)
        snapshot["uptime_sec"] = int(time.time() - snapshot.pop("started"))
        snapshot["cache_entries"] = len(_cache)
        snapshot["ipv6_carried"] = v6["works"]
        snapshot["ipv6_detail"] = v6["detail"]
        try:
            STATUS_FILE.write_text(json.dumps(snapshot), encoding="utf-8")
        except OSError:
            pass


def _bind_all(port: int) -> list[socket.socket]:
    """UDP+TCP on 127.0.0.1, the Tailscale IPv4, then ::1 (best effort)."""
    addrs = ["127.0.0.1"]
    ts_ip = tailscale_ipv4()
    if ts_ip:
        addrs.append(ts_ip)
    else:
        _log("tailscale CLI gave no IPv4; binding loopback only")
    bound: list[socket.socket] = []
    # The IPv4 sockets (loopback + Tailscale IPv4) are all-or-nothing: a
    # forwarder that binds loopback but not the tailnet address would look
    # alive while no phone could ever reach it. Callers retry on False.
    missing: list[str] = []
    for host in addrs:
        for kind in (socket.SOCK_DGRAM, socket.SOCK_STREAM):
            fam = socket.AF_INET
            try:
                s = socket.socket(fam, kind)
                s.bind((host, port))
                if kind == socket.SOCK_STREAM:
                    s.listen(16)
                bound.append(s)
            except OSError as exc:
                missing.append("%s:%d/%s" % (
                    host, port, "udp" if kind == socket.SOCK_DGRAM else "tcp"))
                _log(f"bind {host}:{port} "
                     f"{'udp' if kind == socket.SOCK_DGRAM else 'tcp'} "
                     f"failed: {exc}")
    if missing:
        for s in bound:
            try:
                s.close()
            except OSError:
                pass
        return []
    try:
        s6 = socket.socket(socket.AF_INET6, socket.SOCK_DGRAM)
        s6.bind(("::1", port))
        bound.append(s6)
    except OSError as exc:
        _log(f"bind [::1]:{port} udp skipped: {exc}")
    try:
        s6t = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
        s6t.bind(("::1", port))
        s6t.listen(16)
        bound.append(s6t)
    except OSError as exc:
        _log(f"bind [::1]:{port} tcp skipped: {exc}")
    return bound


_BIND_RETRY_SEC = 12.0


def _bind_all_with_retry(port: int) -> list[socket.socket]:
    """Bind every required address, waiting out a predecessor that is
    still releasing port 53 (the watcher restarts the forwarder within a
    second of the old one dying)."""
    deadline = time.monotonic() + _BIND_RETRY_SEC
    attempt = 0
    while True:
        attempt += 1
        socks = _bind_all(port)
        if socks:
            return socks
        if time.monotonic() >= deadline:
            return []
        time.sleep(1.0 if attempt > 1 else 0.2)


def serve(port: int = DNS_PORT, proxy_port: int = 7890) -> None:
    global _upstreams, _proxy_port
    _upstreams = [DohUpstream(host, path, proxy_port) for host, path in UPSTREAMS]
    _proxy_port = int(proxy_port)
    # Bind and start serving FIRST, measure the backend afterwards. The
    # watcher reads "no UDP listener on port 53" as "forwarder dead" from
    # its very first tick, and it is started in the same second as this
    # process: a pre-bind probe of a few seconds looked exactly like a
    # dead forwarder and drew a duplicate that then fought over port 53
    # for twelve seconds. Until the first measurement lands AAAA is
    # answered empty - a valid answer, never a broken one.
    socks = _bind_all_with_retry(port)
    if not socks:
        _log("FATAL: could not bind every address within %.0fs; exiting"
             % _BIND_RETRY_SEC)
        sys.exit(1)
    _log(f"listening on {len(socks)} sockets (port {port}, proxy 127.0.0.1:{proxy_port})")
    with _lock:
        _v6_state["checked"] = time.monotonic()  # status loop must not double-probe
    threading.Thread(target=_status_loop, daemon=True).start()
    for s in socks:
        kind = s.type
        target = _udp_loop if kind == socket.SOCK_DGRAM else _tcp_loop
        threading.Thread(target=target, args=(s,), daemon=True).start()
    works, detail = probe_v6(_proxy_port)
    with _lock:
        _v6_state.update(works=works, detail=detail,
                         checked=time.monotonic())
    _log("IPv6 backend capability at start: %s (%s)"
         % ("carried" if works else "not carried", detail))
    while True:
        time.sleep(3600)


def probe(timeout: float = 6.0) -> tuple[bool, str]:
    """Send one real A query for www.youtube.com to 127.0.0.1:53."""
    query = build_query("www.youtube.com", 1, 0x1234)
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.settimeout(timeout)
    try:
        sock.sendto(query, ("127.0.0.1", DNS_PORT))
        data, _ = sock.recvfrom(4096)
    except OSError as exc:
        return False, f"no answer on 127.0.0.1:{DNS_PORT} ({exc!r:.80})"
    finally:
        sock.close()
    if len(data) < 12 or struct.unpack("!H", data[2:4])[0] & 0x000F:
        return False, f"error response ({data[:2].hex()})"
    ip = first_a(data)
    if not ip:
        return False, "reply carries no A record"
    return True, f"www.youtube.com -> {ip} (via DoH through proxy)"


def main() -> None:
    port = DNS_PORT
    proxy_port = 7890
    args = sys.argv[1:]
    i = 0
    while i < len(args):
        if args[i] == "--port" and i + 1 < len(args):
            port = int(args[i + 1])
            i += 2
        elif args[i] == "--proxy-port" and i + 1 < len(args):
            proxy_port = int(args[i + 1])
            i += 2
        else:
            i += 1
    serve(port=port, proxy_port=proxy_port)


if __name__ == "__main__":
    main()
