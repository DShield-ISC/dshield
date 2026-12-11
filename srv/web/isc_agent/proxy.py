"""
proxy.py - "forward" and "reflect" proxy support for the DShield web honeypot.

A honeypot rule (signature) may carry an optional "proxy" object. When present (and enabled
locally, see below) the request is not answered from the "responses" list. Instead:

  forward  The request is sent to a real (vulnerable) system configured in the rule and the answer
           is relayed to the attacker. Answers are cached so identical requests are not sent twice.
  reflect  The request is sent back to the attacker (useful for worms, where the attacker is itself
           a vulnerable system). Reflected requests are never cached and are rate limited.

Old clients ignore the unknown "proxy" key and answer with the signature's "responses" as usual.
New clients use "responses" only as the FALLBACK when proxying is not possible (disabled, blocked,
rate limited, busy, timeout, error ...). Rule authors should therefore keep a valid "responses"
list (omit the key rather than using an empty list).

Rule format (all keys other than "type" are optional unless noted):

    "proxy": {
        "type":       "forward" | "reflect",            (required)
        "host":       "198.51.100.10",                  (forward only, required, IP address literal)
        "port":       8443,                             (forward: required.  reflect: default is the
                                                         port from the attacker's Host header, else 80/443)
        "tls":        false,                            (use TLS to the target)
        "tls_verify": false,                            (verify the target's certificate; default off)
        "sni":        "name",                           (TLS server name to send; default none)
        "cache":      true,                             (forward only; reflect is never cached)
        "cache_key":  ["method","path","body","headers:user-agent"],   (what identifies "an identical request")
        "cache_ttl":  3600                              (seconds, capped at MAX_CACHE_TTL)
    }

Host header handling
  forward  The Host header is sent exactly as the attacker sent it (the address they tried to reach).
  reflect  The IP in the Host header is replaced with the attacker's IP. The port is kept.

Local configuration (dshield.ini, section [plugin:tcp:http]). Everything is OFF by default:

    proxy_forward_enabled = false     # allow "forward" rules
    proxy_reflect_enabled = false     # allow "reflect" rules (explicit permission to send traffic back)
    proxy_cache_max_mb    = 100       # memory limit of the response cache
    proxy_cache_key       = method,path,body,headers:user-agent    # default cache key
    proxy_max_concurrent  = 20        # maximum simultaneous requests to targets
    proxy_reflect_interval = 60       # seconds between reflected requests (cannot be lower than 60)

Forwarded (not reflected) requests carry an extra header identifying the sensor to the target:

    X-DShield-Honeypot: userid=<userid>; piid=<piid>

(both values come from the [DShield] section of dshield.ini). Any X-DShield-Honeypot header sent by the
attacker is removed first, so the header can not be spoofed. Reflected requests never carry it.

Hard safety rules (NOT configurable by the user or by the rules):
  * Proxied/reflected requests are never sent to non-routable addresses (RFC 1918, 100.64/10, loopback,
    link-local, documentation, multicast, reserved, ULA ...). See is_routable_ip().
  * Only HTTP/1.0 and HTTP/1.1 requests with a Content-Length (or no) body of at most 1 MB are proxied.
"""

import collections
import hashlib
import http.client
import ipaddress
import logging
import re
import socket
import ssl
import threading
import time

logger = logging.getLogger("main.proxy")

SECTION = "plugin:tcp:http"

# ---------------------------------------------------------------------------------------------
# Tunables.
# ---------------------------------------------------------------------------------------------

# The default "request identity" used as cache key. Change it here, in dshield.ini (proxy_cache_key),
# or per rule ("cache_key"). Allowed items: method, path, body, headers:<header name>
DEFAULT_CACHE_KEY = ("method", "path", "body", "headers:user-agent")

CONNECT_TIMEOUT = 3.0               # seconds to establish the connection
READ_TIMEOUT = 10.0                 # seconds of silence while waiting for the target
TOTAL_TIMEOUT = 20.0                # overall limit for one proxied request

MAX_REQUEST_BODY = 1024 * 1024      # larger request bodies are not proxied
MAX_RESPONSE_BYTES = 5 * 1024 * 1024    # larger responses are treated as a failure (fallback response is used)
MAX_CACHEABLE_BYTES = 1024 * 1024   # larger responses are relayed but not cached

DEFAULT_CACHE_TTL = 3600
MAX_CACHE_TTL = 24 * 3600
DEFAULT_CACHE_MAX_MB = 100
DEFAULT_MAX_CONCURRENT = 20
REFLECT_MIN_INTERVAL = 60           # seconds. Hard floor, the ini file can only make it longer.

HONEYPOT_HEADER = "X-DShield-Honeypot"   # added to forwarded requests only

ENTRY_OVERHEAD = 600                # estimated python overhead per cache entry (bytes)
HEADER_OVERHEAD = 160               # estimated python overhead per cached header (bytes)

# Headers that describe a single connection are not forwarded.
REQUEST_STRIP = frozenset((
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "proxy-connection",
    "te", "trailer", "trailers", "transfer-encoding", "upgrade", "content-length", "expect"))
RESPONSE_STRIP = frozenset((
    "connection", "keep-alive", "proxy-authenticate", "proxy-connection",
    "te", "trailer", "trailers", "transfer-encoding", "upgrade", "content-length"))

# ---------------------------------------------------------------------------------------------
# Destination safety. Deliberately a plain function without any configuration.
# ---------------------------------------------------------------------------------------------

_BLOCKED_V4 = tuple(ipaddress.ip_network(n) for n in (
    "0.0.0.0/8",          # "this" network
    "10.0.0.0/8",         # RFC 1918
    "100.64.0.0/10",      # carrier grade NAT
    "127.0.0.0/8",        # loopback
    "169.254.0.0/16",     # link local
    "172.16.0.0/12",      # RFC 1918
    "192.0.0.0/24",       # IETF protocol assignments
    "192.0.2.0/24",       # documentation
    "192.88.99.0/24",     # deprecated 6to4 relay
    "192.168.0.0/16",     # RFC 1918
    "198.18.0.0/15",      # benchmarking
    "198.51.100.0/24",    # documentation
    "203.0.113.0/24",     # documentation
    "224.0.0.0/4",        # multicast
    "240.0.0.0/4",        # reserved / broadcast
))
_BLOCKED_V6 = tuple(ipaddress.ip_network(n) for n in (
    "::/96",              # unspecified, loopback, deprecated IPv4-compatible
    "64:ff9b::/96",       # NAT64 (embeds IPv4)
    "64:ff9b:1::/48",     # local use NAT64
    "100::/64",           # discard only
    "2001::/23",          # IETF protocol assignments (Teredo, benchmarking, ORCHID ...)
    "2001:db8::/32",      # documentation
    "2002::/16",          # 6to4 (embeds IPv4)
    "3fff::/20",          # documentation
    "5f00::/16",          # SRv6 SIDs
    "fc00::/7",           # unique local
    "fe80::/10",          # link local
    "ff00::/8",           # multicast
))


def is_routable_ip(ip):
    """True only for globally routable unicast addresses. Anything we cannot parse is not routable."""
    try:
        addr = ipaddress.ip_address(str(ip).split("%")[0].strip())
    except ValueError:
        return False
    if addr.version == 6 and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    blocked = _BLOCKED_V4 if addr.version == 4 else _BLOCKED_V6
    for net in blocked:
        if addr in net:
            return False
    return bool(addr.is_global)


# ---------------------------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------------------------

def split_host_port(hostport):
    """Split a Host header value into (host, port or None). Understands [v6]:port."""
    s = (hostport or "").strip()
    if not s:
        return "", None
    if s.startswith("["):
        end = s.find("]")
        if end == -1:
            return s, None
        host, rest = s[1:end], s[end + 1:]
        if rest.startswith(":") and rest[1:].isdigit():
            return host, int(rest[1:])
        return host, None
    if s.count(":") == 1:
        host, port = s.split(":")
        return host, (int(port) if port.isdigit() else None)
    return s, None


def reflect_host_header(original_host, attacker_ip):
    """Host header for a reflected request: the attacker's IP, but the port they tried to reach."""
    if original_host is None:
        return None
    _, port = split_host_port(original_host)
    ip = "[%s]" % attacker_ip if ":" in attacker_ip else attacker_ip
    return "%s:%d" % (ip, port) if port else ip


def _to_bool(value):
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    return bool(value)


def _to_port(value, what="port"):
    if isinstance(value, bool):
        raise ValueError("%s must be a number" % what)
    try:
        port = int(value)
    except (TypeError, ValueError):
        raise ValueError("%s must be a number" % what)
    if not 1 <= port <= 65535:
        raise ValueError("%s out of range" % what)
    return port


def parse_cache_key_spec(items):
    """Validate a cache key description. Returns a tuple or raises ValueError."""
    if isinstance(items, str):
        items = items.split(",")
    out = []
    for item in items:
        s = str(item).strip().lower()
        if s in ("method", "path", "body"):
            out.append(s)
        elif s.startswith(("headers:", "header:")) and s.split(":", 1)[1].strip():
            out.append("headers:" + s.split(":", 1)[1].strip())
        elif s:
            raise ValueError("unknown cache_key item %r" % item)
    out = tuple(dict.fromkeys(out))    # unique, keep order
    if not out:
        raise ValueError("cache_key is empty")
    return out


class ProxyRequest(object):
    """What the proxy needs to know about the request that was received."""
    __slots__ = ("method", "path", "version", "headers", "body", "client_ip")

    def __init__(self, method, path, version, headers, body, client_ip):
        self.method = method
        self.path = path                    # raw request target (not unquoted), includes the query string
        self.version = version              # "HTTP/1.0" or "HTTP/1.1"
        self.headers = list(headers)        # [(name, value), ...] exactly as received (order, case, duplicates)
        self.body = body or b""             # raw bytes
        self.client_ip = client_ip

    def header_values(self, name):
        lname = name.lower()
        return [v for k, v in self.headers if k.lower() == lname]


class ProxyResponse(object):
    """A response relayed to the attacker. Immutable once created (it is shared through the cache)."""
    __slots__ = ("status", "reason", "headers", "body")

    def __init__(self, status, reason, headers, body):
        self.status = status
        self.reason = reason
        self.headers = headers              # [(name, value), ...] without hop-by-hop headers and Content-Length
        self.body = body

    def size(self):
        return (ENTRY_OVERHEAD + len(self.body) +
                sum(len(k) + len(v) + HEADER_OVERHEAD for k, v in self.headers))


class ProxyOutcome(object):
    """
    Result of ProxyManager.handle().
      response is not None  -> send it to the client (result: hit, miss, coalesced, reflected)
      response is None      -> use the rule's normal response (result: the reason)
    """
    __slots__ = ("type", "response", "result")

    def __init__(self, ptype, response, result):
        self.type = ptype
        self.response = response
        self.result = result


class ProxyConfig(object):
    __slots__ = ("type", "host", "port", "tls", "tls_verify", "sni", "cache", "cache_key", "cache_ttl", "ident")


def parse_proxy_config(raw, sig_id, default_key):
    """Validate the "proxy" object of a rule. Raises ValueError when it is not usable."""
    if not isinstance(raw, dict):
        raise ValueError("proxy must be an object")
    cfg = ProxyConfig()
    cfg.type = raw.get("type")
    if cfg.type not in ("forward", "reflect"):
        raise ValueError("proxy type must be 'forward' or 'reflect'")
    cfg.tls = _to_bool(raw.get("tls", False))
    cfg.tls_verify = _to_bool(raw.get("tls_verify", False))
    sni = raw.get("sni")
    cfg.sni = sni if isinstance(sni, str) and sni else None
    if cfg.type == "forward":
        host = raw.get("host")
        if not isinstance(host, str):
            raise ValueError("forward needs a 'host' that is an IP address")
        try:
            cfg.host = str(ipaddress.ip_address(host.strip()))
        except ValueError:
            raise ValueError("forward 'host' must be an IP address, not a name")
        cfg.port = _to_port(raw.get("port"))
    else:
        cfg.host = None
        cfg.port = _to_port(raw["port"]) if raw.get("port") is not None else None
    cfg.cache = cfg.type == "forward" and _to_bool(raw.get("cache", True))    # reflect is NEVER cached
    cfg.cache_key = parse_cache_key_spec(raw["cache_key"]) if raw.get("cache_key") is not None else default_key
    try:
        ttl = int(raw.get("cache_ttl", DEFAULT_CACHE_TTL))
    except (TypeError, ValueError):
        raise ValueError("cache_ttl must be a number")
    cfg.cache_ttl = max(1, min(ttl, MAX_CACHE_TTL))
    cfg.ident = "%s|%s|%s|%s|%d" % (sig_id, cfg.type, cfg.host, cfg.port, 1 if cfg.tls else 0)
    return cfg


def build_cache_key(spec, ident, req):
    """Digest of the request properties selected by spec. The rule/target identity is always part of it."""
    h = hashlib.sha256()

    def add(label, data):
        h.update(label.encode("ascii") + b"\0" + len(data).to_bytes(8, "big") + data)

    add("ident", ident.encode("utf-8", "replace"))
    for item in spec:
        if item == "method":
            add("method", req.method.encode("utf-8", "replace"))
        elif item == "path":
            add("path", req.path.encode("utf-8", "replace"))
        elif item == "body":
            add("body", req.body)
        elif item.startswith("headers:"):
            values = req.header_values(item.split(":", 1)[1])
            add(item, "\n".join(values).encode("utf-8", "replace"))
    return h.digest()


_KEEP = object()    # "send the Host header exactly as received"


def build_raw_request(req, host_value=_KEEP, extra_headers=()):
    """
    The request as sent to the target. Method, target, version, header names, order and values are
    those of the attacker (so exploit payloads arrive byte for byte). Only connection level headers
    change. host_value: _KEEP, a replacement string, or None to send no Host header.
    extra_headers: [(name, value)] added after the attacker's headers. Same-named headers sent by
    the attacker are dropped so they can not be spoofed.
    """
    extra_names = {n.lower() for n, _ in extra_headers}
    lines = ["%s %s %s" % (req.method, req.path, req.version)]
    had_length = False
    host_done = False
    for name, value in req.headers:
        lname = name.lower()
        if lname == "content-length":
            had_length = True
        if lname in REQUEST_STRIP or lname in extra_names:
            continue
        if lname == "host" and host_value is not _KEEP:
            if host_value is None or host_done:
                continue
            value = host_value
            host_done = True
        lines.append("%s: %s" % (name, value))
    for name, value in extra_headers:
        lines.append("%s: %s" % (name, value))
    if had_length or req.body:
        lines.append("Content-Length: %d" % len(req.body))
    lines.append("Connection: close")
    return ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1", "replace") + req.body


# ---------------------------------------------------------------------------------------------
# Cache
# ---------------------------------------------------------------------------------------------

class ResponseCache(object):
    """Thread safe in-memory LRU cache with a byte budget and per entry expiry."""

    def __init__(self, max_bytes):
        self.max_bytes = int(max_bytes)
        self._entries = collections.OrderedDict()     # key -> (response, expires, size)
        self._bytes = 0
        self._lock = threading.Lock()
        self._last_sweep = time.monotonic()
        self.hits = self.misses = self.evictions = 0

    def get(self, key):
        now = time.monotonic()
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                self.misses += 1
                return None
            if entry[1] <= now:
                self._remove(key)
                self.misses += 1
                return None
            self._entries.move_to_end(key)
            self.hits += 1
            return entry[0]

    def put(self, key, response, ttl):
        size = response.size()
        if size > self.max_bytes // 4:       # one entry may never take a big part of the budget
            return False
        now = time.monotonic()
        with self._lock:
            if key in self._entries:
                self._remove(key)
            self._entries[key] = (response, now + ttl, size)
            self._bytes += size
            while self._bytes > self.max_bytes and self._entries:
                oldest = next(iter(self._entries))
                self._remove(oldest)
                self.evictions += 1
            if now - self._last_sweep > 60:
                self._sweep(now)
        return True

    def _remove(self, key):
        entry = self._entries.pop(key, None)
        if entry is not None:
            self._bytes -= entry[2]

    def _sweep(self, now):
        self._last_sweep = now
        for key in [k for k, e in self._entries.items() if e[1] <= now]:
            self._remove(key)

    def stats(self):
        with self._lock:
            return {"entries": len(self._entries), "bytes": self._bytes, "max_bytes": self.max_bytes,
                    "hits": self.hits, "misses": self.misses, "evictions": self.evictions}


class IntervalLimiter(object):
    """Allows one event per interval (seconds)."""

    def __init__(self, interval):
        self.interval = interval
        self._last = None
        self._lock = threading.Lock()

    def allow(self):
        now = time.monotonic()
        with self._lock:
            if self._last is not None and now - self._last < self.interval:
                return False
            self._last = now
            return True


class _Failure(Exception):
    """The target could not give us a usable answer. reason is used for logging only."""

    def __init__(self, reason):
        Exception.__init__(self, reason)
        self.reason = reason


class _Flight(object):
    """An identical request that is already on its way to the target."""
    __slots__ = ("event", "response", "failure")

    def __init__(self):
        self.event = threading.Event()
        self.response = None
        self.failure = None


# ---------------------------------------------------------------------------------------------
# Manager
# ---------------------------------------------------------------------------------------------

class ProxyManager(object):

    def __init__(self, config=None):
        self.forward_enabled = self._ini_bool(config, "proxy_forward_enabled", False)
        self.reflect_enabled = self._ini_bool(config, "proxy_reflect_enabled", False)

        try:
            max_mb = float(self._ini(config, "proxy_cache_max_mb", DEFAULT_CACHE_MAX_MB))
            if max_mb <= 0:
                raise ValueError
        except ValueError:
            logger.warning("proxy_cache_max_mb is not a positive number. Using %d.", DEFAULT_CACHE_MAX_MB)
            max_mb = DEFAULT_CACHE_MAX_MB
        self.cache = ResponseCache(int(max_mb * 1024 * 1024))

        try:
            self.default_cache_key = parse_cache_key_spec(self._ini(config, "proxy_cache_key", DEFAULT_CACHE_KEY))
        except ValueError as e:
            logger.warning("proxy_cache_key is not valid (%s). Using %s.", e, ",".join(DEFAULT_CACHE_KEY))
            self.default_cache_key = parse_cache_key_spec(DEFAULT_CACHE_KEY)

        try:
            max_concurrent = int(self._ini(config, "proxy_max_concurrent", DEFAULT_MAX_CONCURRENT))
            if max_concurrent < 1:
                raise ValueError
        except ValueError:
            logger.warning("proxy_max_concurrent is not a positive number. Using %d.", DEFAULT_MAX_CONCURRENT)
            max_concurrent = DEFAULT_MAX_CONCURRENT
        self._sem = threading.BoundedSemaphore(max_concurrent)

        try:
            interval = int(self._ini(config, "proxy_reflect_interval", REFLECT_MIN_INTERVAL))
        except ValueError:
            interval = REFLECT_MIN_INTERVAL
        if interval < REFLECT_MIN_INTERVAL:
            logger.warning("proxy_reflect_interval can not be less than %d seconds. Using %d.",
                           REFLECT_MIN_INTERVAL, REFLECT_MIN_INTERVAL)
            interval = REFLECT_MIN_INTERVAL
        self.reflect_limiter = IntervalLimiter(interval)

        # Identity of this sensor, sent to forward targets as X-DShield-Honeypot.
        userid = str(self._ini_in(config, "DShield", "userid", "")).strip()
        piid = str(self._ini_in(config, "DShield", "piid", "")).strip()
        self.honeypot_header = None
        if userid or piid:
            # keep the value strictly printable and free of line breaks
            clean = lambda v: re.sub(r"[^A-Za-z0-9._-]", "", v)
            self.honeypot_header = (HONEYPOT_HEADER, "userid=%s; piid=%s" % (clean(userid), clean(piid)))
        elif self.forward_enabled:
            logger.warning("No userid/piid in dshield.ini: forwarded requests will not carry %s", HONEYPOT_HEADER)

        self._lock = threading.Lock()
        self._flights = {}
        self._warned = set()

        logger.info("Proxy support: forward=%s reflect=%s cache=%d MB default cache key=%s",
                    "ENABLED" if self.forward_enabled else "disabled",
                    "ENABLED" if self.reflect_enabled else "disabled",
                    self.cache.max_bytes // (1024 * 1024), ",".join(self.default_cache_key))

    # -- configuration helpers -------------------------------------------------------------

    @staticmethod
    def _ini(config, key, fallback):
        if config is None:
            return fallback
        return config.get(SECTION, key, fallback=fallback)

    @staticmethod
    def _ini_in(config, section, key, fallback):
        if config is None:
            return fallback
        return config.get(section, key, fallback=fallback)

    @classmethod
    def _ini_bool(cls, config, key, fallback):
        value = cls._ini(config, key, fallback)
        return _to_bool(value)

    def _warn_once(self, key, message):
        with self._lock:
            if key in self._warned or len(self._warned) > 1000:
                return
            self._warned.add(key)
        logger.warning(message)

    # -- entry point -----------------------------------------------------------------------

    def handle(self, signature, req):
        """
        Try to answer req through the proxy described by signature["proxy"].
        Never raises for problems with the target or the rule: the outcome simply has no
        response and the caller uses the rule's normal response instead.
        """
        raw = signature.get("proxy")
        ptype = raw.get("type") if isinstance(raw, dict) and isinstance(raw.get("type"), str) else "unknown"
        try:
            cfg = parse_proxy_config(raw, signature.get("id"), self.default_cache_key)
        except ValueError as e:
            self._warn_once(("config", signature.get("id")),
                            "Ignoring invalid proxy configuration in signature %s: %s" % (signature.get("id"), e))
            return ProxyOutcome(ptype, None, "invalid_config")
        if cfg.type == "forward":
            return self._handle_forward(cfg, req)
        return self._handle_reflect(cfg, req)

    # -- shared checks ---------------------------------------------------------------------

    @staticmethod
    def _unsupported(req):
        """Reason why this request can not be proxied faithfully, or None."""
        if req.version not in ("HTTP/1.0", "HTTP/1.1"):
            return "version"
        if len(req.body) > MAX_REQUEST_BODY:
            return "request_too_large"
        if not re.fullmatch(r"[A-Z]{1,20}", req.method or "") or req.method == "CONNECT":
            return "method"
        if not req.path or re.search(r"[\x00-\x20\x7f]", req.path):
            return "path"
        for name, value in req.headers:
            lname = name.lower()
            if lname == "transfer-encoding":
                return "chunked_request"         # the honeypot only reads Content-Length bodies
            if lname == "upgrade" or (lname == "connection" and "upgrade" in value.lower()):
                return "upgrade"
            if "\r" in name or "\n" in name or "\r" in value or "\n" in value:
                return "header"
        return None

    # -- forward ---------------------------------------------------------------------------

    def _handle_forward(self, cfg, req):
        if not self.forward_enabled:
            return ProxyOutcome("forward", None, "disabled")
        reason = self._unsupported(req)
        if reason:
            return ProxyOutcome("forward", None, "unsupported:" + reason)
        if not is_routable_ip(cfg.host):
            self._warn_once(("blocked", cfg.ident), "Refusing to forward to non-routable address %s" % cfg.host)
            return ProxyOutcome("forward", None, "blocked")

        key = flight = None
        leader = False
        if cfg.cache:
            key = build_cache_key(cfg.cache_key, cfg.ident, req)
            hit = self.cache.get(key)
            if hit is not None:
                return ProxyOutcome("forward", hit, "hit")
            leader, flight = self._join_flight(key)
            if not leader:
                # An identical request is already on its way. Wait for that answer instead of asking again.
                if flight.event.wait(TOTAL_TIMEOUT + 1):
                    if flight.response is not None:
                        return ProxyOutcome("forward", flight.response, "coalesced")
                    return ProxyOutcome("forward", None, flight.failure or "error")
                return ProxyOutcome("forward", None, "timeout")

        response = None
        failure = None
        result = "miss"
        try:
            if leader:
                # A previous leader may have finished between our cache lookup and registering the flight.
                response = self.cache.get(key)
                if response is not None:
                    result = "hit"
            if response is None:
                try:
                    response = self._request(cfg, req, cfg.host, cfg.port, _KEEP,
                                             (self.honeypot_header,) if self.honeypot_header else ())
                    if cfg.cache and 200 <= response.status < 500 and len(response.body) <= MAX_CACHEABLE_BYTES:
                        self.cache.put(key, response, cfg.cache_ttl)
                except _Failure as f:
                    failure = f.reason
                except Exception:
                    logger.debug("Unexpected error while forwarding", exc_info=True)
                    failure = "error"
        finally:
            if leader:
                self._finish_flight(key, flight, response, failure)
        if response is None:
            return ProxyOutcome("forward", None, failure)
        return ProxyOutcome("forward", response, result)

    def _join_flight(self, key):
        with self._lock:
            flight = self._flights.get(key)
            if flight is not None:
                return False, flight
            flight = self._flights[key] = _Flight()
            return True, flight

    def _finish_flight(self, key, flight, response, failure):
        flight.response = response
        flight.failure = failure
        with self._lock:
            self._flights.pop(key, None)
        flight.event.set()

    # -- reflect ---------------------------------------------------------------------------

    def _handle_reflect(self, cfg, req):
        if not self.reflect_enabled:
            return ProxyOutcome("reflect", None, "disabled")
        reason = self._unsupported(req)
        if reason:
            return ProxyOutcome("reflect", None, "unsupported:" + reason)
        attacker = req.client_ip
        # Requests received through stunnel (HTTPS) arrive from 127.0.0.1 and end up here as well.
        if not is_routable_ip(attacker):
            return ProxyOutcome("reflect", None, "blocked")

        original_host = req.header_values("host")
        original_host = original_host[0] if original_host else None
        port = cfg.port
        if port is None:
            _, host_port = split_host_port(original_host)
            if host_port is not None and 1 <= host_port <= 65535:
                port = host_port
            else:
                port = 443 if cfg.tls else 80

        if not self.reflect_limiter.allow():
            return ProxyOutcome("reflect", None, "rate_limited")
        try:
            response = self._request(cfg, req, attacker, port, reflect_host_header(original_host, attacker))
        except _Failure as f:
            return ProxyOutcome("reflect", None, f.reason)
        except Exception:
            logger.debug("Unexpected error while reflecting", exc_info=True)
            return ProxyOutcome("reflect", None, "error")
        return ProxyOutcome("reflect", response, "reflected")

    # -- talking to the target -------------------------------------------------------------

    def _request(self, cfg, req, dest_ip, dest_port, host_value, extra_headers=()):
        """Send req to dest_ip:dest_port and return the answer as ProxyResponse. Raises _Failure."""
        if not is_routable_ip(dest_ip):
            raise _Failure("blocked")
        if not self._sem.acquire(blocking=False):
            raise _Failure("busy")
        sock = None
        try:
            deadline = time.monotonic() + TOTAL_TIMEOUT
            try:
                sock = socket.create_connection((dest_ip, dest_port), timeout=CONNECT_TIMEOUT)
                # What we actually connected to must also be routable.
                if not is_routable_ip(sock.getpeername()[0]):
                    raise _Failure("blocked")
                sock.settimeout(READ_TIMEOUT)
                if cfg.tls:
                    sock = self._wrap_tls(sock, cfg)
                sock.sendall(build_raw_request(req, host_value, extra_headers))

                resp = http.client.HTTPResponse(sock, method=req.method)
                resp.begin()
                if resp.status < 200:
                    raise _Failure("unsupported_response")      # 101 Switching Protocols and friends
                chunks = []
                total = 0
                while True:
                    if time.monotonic() > deadline:
                        raise _Failure("timeout")
                    chunk = resp.read(65536)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > MAX_RESPONSE_BYTES:
                        raise _Failure("too_large")
                    chunks.append(chunk)
                return self._make_response(req, resp, b"".join(chunks))
            except _Failure:
                raise
            except (socket.timeout, TimeoutError):
                raise _Failure("timeout")
            except (OSError, http.client.HTTPException, ValueError) as e:
                logger.debug("Proxy request to %s:%s failed: %r", dest_ip, dest_port, e)
                raise _Failure("error")
        finally:
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass
            self._sem.release()

    @staticmethod
    def _make_response(req, resp, body):
        headers = [(k, v) for k, v in resp.getheaders() if k.lower() not in RESPONSE_STRIP]
        if req.method == "HEAD":
            length = resp.getheader("Content-Length")
            if length is not None:
                headers.append(("Content-Length", length))
        reason = re.sub(r"[^\x20-\x7e]", "?", resp.reason or "")
        return ProxyResponse(resp.status, reason, headers, body)

    @staticmethod
    def _wrap_tls(sock, cfg):
        """TLS to the target. Targets are usually deliberately vulnerable, old and self-signed, so this
        accepts old protocol versions and ciphers, and does not verify certificates unless asked to."""
        try:
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            if cfg.tls_verify:
                ctx.load_default_certs()
                ctx.verify_mode = ssl.CERT_REQUIRED
                ctx.check_hostname = bool(cfg.sni)
            else:
                ctx.check_hostname = False
                ctx.verify_mode = ssl.CERT_NONE
            try:
                ctx.minimum_version = ssl.TLSVersion.MINIMUM_SUPPORTED
            except (AttributeError, ValueError):
                pass
            try:
                ctx.set_ciphers("ALL:@SECLEVEL=0")
            except ssl.SSLError:
                pass
            return ctx.wrap_socket(sock, server_hostname=cfg.sni)
        except Exception:
            sock.close()
            raise

    def stats(self):
        return self.cache.stats()
