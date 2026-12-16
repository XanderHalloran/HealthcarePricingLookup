"""Client IP to US state, offline.

Traqqit subdomains A-record straight at the VPS, and Caddy is the only proxy in
front of the app, so the visitor is the address Caddy writes into X-Forwarded-For.
Cloudflare headers (CF-Connecting-IP, CF-Ray) and X-Real-IP are NOT trusted: there is
no Cloudflare in front and Caddy sets neither, so on this path they are whatever the
client typed. Trusting CF-Connecting-IP (whenever CF-Ray was present) let anyone pick
their "IP" and rotate past the per-IP limits on /email (audit HC-4, 2026-12-15).

The lookup table is a local extract of DB-IP's IP to City Lite database
(CC BY 4.0). There is no network call on the request path: a missing or unreadable
file, a private or garbage address, and any parse error all return None so the
page falls back to the default market.
"""
from __future__ import annotations

import gzip
import ipaddress
import os
import struct
import sys
import threading
from array import array
from bisect import bisect_right

COOKIE = "traq_state"
_MAGIC = b"IPST"
_VERSION = 1
_HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_PATH = os.path.join(_HERE, "geo", "us_ip_states.bin.gz")

_lock = threading.Lock()
_loaded = False
_db = None  # None = no table (every lookup misses)


class _Table:
    __slots__ = ("codes", "v4_starts", "v4_ends", "v4_idx", "v6_starts", "v6_ends", "v6_idx", "_buf")

    def __init__(self, codes, v4_starts, v4_ends, v4_idx, v6_starts, v6_ends, v6_idx, buf):
        self.codes = codes
        self.v4_starts = v4_starts
        self.v4_ends = v4_ends
        self.v4_idx = v4_idx
        self.v6_starts = v6_starts          # memoryview of 16-byte big-endian starts
        self.v6_ends = v6_ends
        self.v6_idx = v6_idx
        self._buf = buf                     # keep the backing bytes alive


def _public(token):
    """A routable IP string, or None. Strips a :port from IPv4 and [v6]:port."""
    token = (token or "").strip().strip('"')
    if not token:
        return None
    if token.startswith("[") and "]" in token:
        token = token[1:token.index("]")]
    elif token.count(":") == 1 and "." in token:
        token = token.split(":", 1)[0]
    try:
        addr = ipaddress.ip_address(token)
    except ValueError:
        return None
    # is_global is false for private, loopback, link-local, multicast, reserved,
    # unspecified, and carrier-grade NAT (100.64.0.0/10).
    if not addr.is_global:
        return None
    return str(addr)


def client_ip(headers, peer=None):
    """The visitor address behind Caddy.

    Caddy v2.11 with no `trusted_proxies` REPLACES any client-sent X-Forwarded-For with
    the TCP peer it saw, so the header holds the real address; the rightmost public entry
    is taken, which stays right if a trusted proxy ever appends instead. Then the TCP peer,
    when that peer is itself public (no proxy, e.g. local runs). CF-Connecting-IP and
    X-Real-IP are ignored: on the direct-to-VPS path they are client-controlled (see the
    module docstring). Private, loopback, and garbage values return None — never raise.
    """
    def get(name):
        if headers is None:
            return ""
        return headers.get(name) or ""

    publics = [ip for ip in (_public(p) for p in get("x-forwarded-for").split(",")) if ip]
    if publics:
        return publics[-1]                 # the address Caddy wrote; a spoofed left side never wins
    return _public(peer or "")


def choose_state(query, cookie, ip_state, live, fallback):
    """(code, source). Explicit query, then cookie, then an IP state that is actually
    in `live`, then `fallback` (or any live code). Never raises."""
    live = set(live or ())
    q = (query or "").strip().upper()
    if q in live:
        return q, "query"
    c = (cookie or "").strip().upper()
    if c in live:
        return c, "cookie"
    ip = (ip_state or "").strip().upper()
    if ip in live:
        return ip, "ip"
    fb = (fallback or "").strip().upper()
    if fb in live:
        return fb, "default"
    if live:
        return sorted(live)[0], "default"
    return fb or "AZ", "default"


def write_db(path, v4, v6):
    """Write the lookup file. Ranges are (start, end, 'XX'), sorted by start.
    v4 starts/ends fit in uint32. v6 starts/ends are ints in 0..2**128-1."""
    codes = []
    index = {}
    for rows in (v4, v6):
        for _, _, code in rows:
            if code not in index:
                index[code] = len(codes)
                codes.append(code)
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "wb") as f:
        f.write(_MAGIC)
        f.write(struct.pack("<HH", _VERSION, len(codes)))
        for code in codes:
            f.write(code.encode("ascii"))
        f.write(struct.pack("<I", len(v4)))
        starts = array("I", (s for s, _, _ in v4))
        ends = array("I", (e for _, e, _ in v4))
        if sys.byteorder != "little":
            starts.byteswap()
            ends.byteswap()
        f.write(starts.tobytes())
        f.write(ends.tobytes())
        f.write(bytes(index[c] for _, _, c in v4))
        f.write(struct.pack("<I", len(v6)))
        for s, e, _ in v6:
            f.write(int(s).to_bytes(16, "big"))
        for _, e, _ in v6:
            f.write(int(e).to_bytes(16, "big"))
        f.write(bytes(index[c] for _, _, c in v6))


def _load_file(path):
    with open(path, "rb") as f:
        buf = f.read()
    if buf[:2] == b"\x1f\x8b":
        buf = gzip.decompress(buf)
    if len(buf) < 8 or buf[:4] != _MAGIC:
        raise ValueError("not an IP state table")
    version, n_codes = struct.unpack_from("<HH", buf, 4)
    if version != _VERSION:
        raise ValueError(f"unsupported IP state table version {version}")
    off = 8
    codes = []
    for _ in range(n_codes):
        codes.append(buf[off:off + 2].decode("ascii"))
        off += 2
    (n_v4,) = struct.unpack_from("<I", buf, off)
    off += 4
    v4_starts = array("I")
    v4_ends = array("I")
    raw_s = buf[off:off + n_v4 * 4]
    off += n_v4 * 4
    raw_e = buf[off:off + n_v4 * 4]
    off += n_v4 * 4
    v4_starts.frombytes(raw_s)
    v4_ends.frombytes(raw_e)
    if sys.byteorder != "little":
        v4_starts.byteswap()
        v4_ends.byteswap()
    v4_idx = buf[off:off + n_v4]
    off += n_v4
    (n_v6,) = struct.unpack_from("<I", buf, off)
    off += 4
    v6_starts = memoryview(buf)[off:off + n_v6 * 16]
    off += n_v6 * 16
    v6_ends = memoryview(buf)[off:off + n_v6 * 16]
    off += n_v6 * 16
    v6_idx = buf[off:off + n_v6]
    return _Table(codes, v4_starts, v4_ends, v4_idx, v6_starts, v6_ends, v6_idx, buf)


def load(path=None):
    """Load `path` (or the shipped table) into the process cache. A missing file
    caches a miss so later requests don't keep stat-ing it. Returns True if a
    table is ready."""
    global _loaded, _db
    path = path or DEFAULT_PATH
    with _lock:
        try:
            _db = _load_file(path) if os.path.isfile(path) else None
        except Exception:
            _db = None
        _loaded = True
        return _db is not None


def reset():
    """Drop the cache so the next lookup reads the file again (tests)."""
    global _loaded, _db
    with _lock:
        _loaded = False
        _db = None


def _table():
    global _loaded
    if not _loaded:
        load()
    return _db


def _lookup_v6(table, packed):
    n = len(table.v6_idx)
    if not n:
        return None
    lo, hi = 0, n
    starts = table.v6_starts
    while lo < hi:
        mid = (lo + hi) // 2
        if starts[mid * 16:(mid + 1) * 16].tobytes() <= packed:
            lo = mid + 1
        else:
            hi = mid
    i = lo - 1
    if i >= 0 and packed <= table.v6_ends[i * 16:(i + 1) * 16].tobytes():
        return table.codes[table.v6_idx[i]]
    return None


def state_for_ip(ip):
    """USPS state code for a public IP, or None. Never raises and never touches the network."""
    if not ip:
        return None
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return None
    if not addr.is_global:
        return None
    table = _table()
    if table is None:
        return None
    try:
        if addr.version == 4:
            n = int(addr)
            i = bisect_right(table.v4_starts, n) - 1
            if i >= 0 and n <= table.v4_ends[i]:
                return table.codes[table.v4_idx[i]]
            return None
        return _lookup_v6(table, addr.packed)
    except Exception:
        return None
