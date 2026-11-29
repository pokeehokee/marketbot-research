"""Pure functions shared by the two studies: no network, unit-tested in test_common.py."""
import math, random
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")


def phi(x):
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def et(ts):
    return datetime.fromtimestamp(ts, timezone.utc).astimezone(ET)


def et_day(ts):
    return et(ts).strftime("%Y-%m-%d")


# ---------- Coinbase candles: the key is the bucket START; the close is known at key + 60 ----------

def known_closes(closes, keys, mark, n):
    """The last n closes KNOWN at `mark`: those whose bucket ended (key + 60) at or before it.
    `keys` is sorted ascending, `closes` aligned. Returns (keys, closes) oldest first."""
    import bisect
    i = bisect.bisect_right(keys, mark - 60)          # keys[:i] all satisfy key + 60 <= mark
    lo = max(0, i - n)
    return keys[lo:i], closes[lo:i]


def candle_sigma(keys, closes, n_returns=15):
    """Per-sqrt-second vol from 1-minute closes: the app's candleSigma (BtcIndex.kt) exactly.
    Uses the last n_returns+1 closes, only consecutive-minute pairs, needs >= n_returns-2."""
    k, c = keys[-(n_returns + 1):], closes[-(n_returns + 1):]
    if len(k) < n_returns + 1:
        return None
    rets = [math.log(c[i + 1] / c[i]) for i in range(len(k) - 1) if k[i + 1] - k[i] == 60 and c[i] > 0 and c[i + 1] > 0]
    if len(rets) < n_returns - 2:
        return None
    return math.sqrt(sum(r * r for r in rets) / len(rets) / 60.0)


def fair_yes(spot, strike, sigma1s, ttc):
    if not (spot > 0 and strike > 0 and sigma1s and sigma1s > 0 and ttc > 0):
        return None
    return phi(math.log(spot / strike) / (sigma1s * math.sqrt(ttc)))


# ---------- the seasonal profile ----------

BUCKET_MIN = 5


def season_key(ts):
    """(weekend?, ET 5-minute bucket of the day) of the minute STARTING at ts."""
    d = et(ts)
    return (1 if d.weekday() >= 5 else 0, (d.hour * 60 + d.minute) // BUCKET_MIN)


def fit_profile(keys, closes, lo_ts, hi_ts, winsor=0.999):
    """Mean squared 1-minute log return per season bucket over minutes STARTING in [lo_ts, hi_ts).
    Returns are winsorised at the `winsor` quantile of |r| so one crash minute cannot own a bucket.
    The minute's return is close(key) / close(key - 60): it belongs to the minute starting key - 60."""
    rs = []
    for i in range(1, len(keys)):
        if keys[i] - keys[i - 1] != 60:
            continue
        start = keys[i]   # close(key[i-1]) is known at key[i]; close(key[i]) at key[i]+60: the minute starting key[i]
        if not (lo_ts <= start < hi_ts) or closes[i - 1] <= 0 or closes[i] <= 0:
            continue
        rs.append((start, math.log(closes[i] / closes[i - 1])))
    if not rs:
        return {}
    cap = sorted(abs(r) for _, r in rs)[min(len(rs) - 1, int(winsor * len(rs)))]
    acc = {}
    for t, r in rs:
        r = max(-cap, min(cap, r))
        s = acc.setdefault(season_key(t), [0.0, 0])
        s[0] += r * r; s[1] += 1
    return {k: v[0] / v[1] for k, v in acc.items() if v[1] >= 3}


def window_var(profile, start_ts, end_ts):
    """Sum of profile variance over the minutes in [start_ts, end_ts). Missing buckets -> None."""
    tot, t = 0.0, start_ts - start_ts % 60
    while t < end_ts:
        v = profile.get(season_key(t))
        if v is None:
            return None
        tot += v
        t += 60
    return tot


def hour_sigma(profile, sigma_trail, mark, close, trail_min=15):
    """Trailing sigma rescaled by the seasonal ratio forward-window / trailing-window."""
    if sigma_trail is None:
        return None
    fwd = window_var(profile, mark, close)
    back = window_var(profile, mark - trail_min * 60, mark)
    if not fwd or not back:
        return None
    n_fwd = max(1, (close - (mark - mark % 60)) // 60)
    return sigma_trail * math.sqrt((fwd / n_fwd) / (back / trail_min))


def season_factor(profile, mark, close, median_var):
    fwd = window_var(profile, mark, close)
    n = max(1, (close - (mark - mark % 60)) // 60)
    return None if fwd is None else math.sqrt(fwd / n / median_var)


# ---------- Kalshi candles ----------

def candle_close(c, side):
    """yes_bid / yes_ask close in dollars from one candlestick, or None."""
    d = c.get(side) or {}
    v = d.get("close_dollars")
    if v is None:
        v = d.get("close")          # the historical tier names it `close`, still in dollars ("0.0200")
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def candle_at(cands, mark):
    """The last candle whose period ENDS at or before mark (zero lookahead)."""
    ok = [c for c in cands if c.get("end_period_ts", 1 << 62) <= mark]
    return max(ok, key=lambda c: c["end_period_ts"]) if ok else None


def rest_price(c, side):
    """Where a post-only bid joins: YES at yes_bid; NO at 1 - yes_ask. Empty sides are None."""
    if c is None:
        return None
    if side == "yes":
        b = candle_close(c, "yes_bid")
        return b if b is not None and 0.0 < b < 1.0 else None
    a = candle_close(c, "yes_ask")
    return round(1.0 - a, 4) if a is not None and 0.0 < a < 1.0 else None


# ---------- selection: the live ladder's rule ----------

def select(cands, max_open=8, per_side=4):
    """slot_order dearest, one side per ticker, at most per_side strikes a side, max_open total.
    cands: dicts with ticker, side, entry."""
    out, seen, n = [], set(), {"yes": 0, "no": 0}
    for c in sorted(cands, key=lambda c: (-c["entry"], c["ticker"])):
        if c["ticker"] in seen or n[c["side"]] >= per_side:
            continue
        seen.add(c["ticker"]); n[c["side"]] += 1; out.append(c)
        if len(out) >= max_open:
            break
    return out


def pnl_ct(entry, won):
    return (1.0 - entry) if won else -entry


# ---------- statistics ----------

def boot_ci(clusters, stat, n=4000, seed=11):
    """Percentile CI of stat(list of clusters) under resampling clusters with replacement."""
    rng = random.Random(seed)
    k = len(clusters)
    if k == 0:
        return (float("nan"), float("nan"))
    vals = sorted(stat([clusters[rng.randrange(k)] for _ in range(k)]) for _ in range(n))
    return vals[int(0.025 * n)], vals[int(0.975 * n) - 1]


def halves(days, embargo=1):
    """Settle-days split at the median with `embargo` days dropped either side (playbook R2)."""
    days = sorted(set(days))
    m = len(days) // 2
    return set(days[:max(0, m - embargo)]), set(days[m + embargo:])


# ---------- fees (Kalshi's published schedule; fee_type quadratic, fee_multiplier read from the series) ----------

def taker_fee(contracts, price, multiplier=1.0):
    """ceil(0.07 * C * P * (1 - P) * multiplier) to the cent, per ORDER."""
    return math.ceil(round(0.07 * multiplier * contracts * price * (1 - price) * 100, 9) - 1e-9) / 100.0
