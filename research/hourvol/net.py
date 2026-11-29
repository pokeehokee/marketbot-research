"""Read-only HTTP for the hour-of-day volatility (#H1) and S&P opening-range (#H2) studies.

Three hosts, GET only, each with a path whitelist. No key, no account, no order path can be
built: `get()` refuses anything not listed here before any socket opens.
"""
import json, threading, time, urllib.error, urllib.parse, urllib.request

KALSHI = "https://api.elections.kalshi.com/trade-api/v2"
HOSTS = {
    "kalshi": (KALSHI, ("/markets", "/series", "/historical/markets", "/historical/cutoff", "/events")),
    "coinbase": ("https://api.exchange.coinbase.com", ("/products/BTC-USD/candles",)),
    "yahoo": ("https://query1.finance.yahoo.com", ("/v8/finance/chart/",)),
    "yahoo2": ("https://query2.finance.yahoo.com", ("/v8/finance/chart/",)),
}
BAD = ("/portfolio", "/orders", "/order_groups", "/rfq", "/quotes", "/balance", "/communications")
RATE = {"kalshi": 14.0, "coinbase": 6.0, "yahoo": 1.0, "yahoo2": 1.0}
_locks = {k: threading.Lock() for k in HOSTS}
_next = {k: 0.0 for k in HOSTS}


def assert_read_only(host, path):
    if host not in HOSTS:
        raise RuntimeError(f"refusing an unknown host: {host}")
    p = path.split("?", 1)[0]
    if not any(p == a or p.startswith(a.rstrip("/") + "/") or p.startswith(a) for a in HOSTS[host][1]):
        raise RuntimeError(f"refusing a non-whitelisted path: {host}{path}")
    if any(b in p for b in BAD):
        raise RuntimeError(f"refusing a write-shaped path: {host}{path}")


def _throttle(host):
    with _locks[host]:
        now = time.time()
        wait = _next[host] - now
        _next[host] = max(now, _next[host]) + 1.0 / RATE[host]
    if wait > 0:
        time.sleep(wait)


def get(host, path, params=None, retries=(1, 3, 8, 20, 45)):
    """(payload, error). Retried on 429/5xx. An error is returned, never an empty payload."""
    if params:
        path = path + "?" + urllib.parse.urlencode(params, doseq=True)
    assert_read_only(host, path)
    base = HOSTS[host][0]
    last = None
    for nap in (0,) + tuple(retries):
        if nap:
            time.sleep(nap)
        _throttle(host)
        try:
            r = urllib.request.urlopen(urllib.request.Request(base + path, headers={
                "User-Agent": "Mozilla/5.0 (research)", "Accept": "application/json"}), timeout=60)
            return json.load(r), None
        except urllib.error.HTTPError as e:
            last = f"HTTP {e.code}"
            if e.code not in (429, 500, 502, 503, 504, 520):
                return None, last
        except Exception as e:
            last = f"{type(e).__name__}: {e}"
    return None, last


def pages(path, key, params, cap=400, log=print):
    out, cursor, n = [], None, 0
    while n < cap:
        q = dict(params)
        if cursor:
            q["cursor"] = cursor
        p, err = get("kalshi", path, q)
        if err:
            log(f"  {path} {params}: {err} after {len(out)} rows")
            return out, err
        out.extend(p.get(key) or [])
        cursor = p.get("cursor")
        n += 1
        if not cursor:
            return out, None
    log(f"  {path}: page cap {cap} with {len(out)} rows")
    return out, "page cap"
