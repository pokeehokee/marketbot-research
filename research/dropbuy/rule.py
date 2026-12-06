"""B-01F, the frozen rule and its scoring: pure functions, no network (tested in test_dropbuy.py).

PREREG.md is the specification. Anything here that disagrees with it is a bug in this file.
"""
import math, re
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
FORWARD_START = int(datetime(2026, 12, 6, 14, 0, tzinfo=timezone.utc).timestamp())
VERDICT_DEADLINE = "2027-01-31"
LOT = 7
BAND_LO, BAND_HI = 0.90, 0.96
TTC_MIN, TTC_MAX = 300, 3000
DROP = 0.20
SKIP_ET = {3, 10, 21, 23}
MIN_LOSING_PRINTS, MIN_DAYS, HOLD_LOSING_PRINTS = 30, 14, 60
TAKER_K = 0.07          # Kalshi taker fee coefficient: marketbot-android research/screen/fees.py
EPS = 1e-9
Z95 = 1.959963984540054


def et(ts):
    return datetime.fromtimestamp(ts, timezone.utc).astimezone(ET)


def et_day(ts):
    return et(ts).strftime("%Y-%m-%d")


def skipped(close_ts):
    return et(close_ts).hour in SKIP_ET


def taker_fee(contracts, p):
    """Dollars for one taker order, ceil(0.07 x C x P x (1 - P)) cents (fees.py)."""
    return math.ceil(TAKER_K * contracts * p * (1 - p) * 100 - EPS) / 100.0


def _price(v):
    """A side price, or None for an empty side (0, 1, missing): never a price."""
    if v is None:
        return None
    v = float(v)
    return v if 0.0 < v < 1.0 else None


def side_bid(c, side):
    """c = (end_ts, yes_bid, yes_ask, yes_bid_low, yes_ask_high)."""
    if side == "yes":
        return _price(c[1])
    a = _price(c[2])
    return None if a is None else round(1.0 - a, 4)


def side_ask(c, side):
    if side == "yes":
        return _price(c[2])
    b = _price(c[1])
    return None if b is None else round(1.0 - b, 4)


def side_ask_worst(c, side):
    """The worst ask inside the minute: YES yes_ask high; NO 1 - yes_bid low."""
    if side == "yes":
        return _price(c[4])
    b = _price(c[3])
    return None if b is None else round(1.0 - b, 4)


def entries(candles, close, side):
    """The rule on one market-side. Returns None (no reference or no trigger) or a dict.

    candles: list of (end_ts, yes_bid, yes_ask, yes_bid_low, yes_ask_high), any order.
    A candle is read only once it has ended, which here means by its end_ts.
    """
    cs = sorted((c for c in candles if c[0] is not None), key=lambda c: c[0])
    ref = None
    for c in cs:
        if close - TTC_MAX <= c[0] <= close - TTC_MIN:
            b = side_bid(c, side)
            if b is not None and BAND_LO - EPS <= b <= BAND_HI + EPS:
                ref = c
                break
    if ref is None:
        return None
    r = side_bid(ref, side)
    trig = None
    for c in cs:
        if c[0] <= ref[0]:
            continue
        if c[0] > close - 120:
            break
        b = side_bid(c, side)
        if b is not None and b <= r - DROP + EPS:
            trig = c
            break
    if trig is None:
        return None
    nxt = [c for c in cs if trig[0] < c[0] <= close - 60]
    out = {"side": side, "ref": r, "ref_end": ref[0], "trig_end": trig[0], "trig_bid": side_bid(trig, side),
           "ask_same": side_ask(trig, side), "entry_end": None, "ask": None, "ask_worst": None}
    if nxt:
        e = nxt[0]
        out.update(entry_end=e[0], ask=side_ask(e, side), ask_worst=side_ask_worst(e, side))
    return out


def market_entry(candles, close):
    """At most one entry per market: the side that triggers first (only one side can be deep ITM)."""
    hits = [x for x in (entries(candles, close, s) for s in ("yes", "no")) if x]
    return min(hits, key=lambda x: x["trig_end"]) if hits else None


def order_pnl(price, won, lot=LOT):
    """Dollars for one order of `lot` held to settlement, taker fee paid."""
    return lot * ((1.0 if won else 0.0) - price) - taker_fee(lot, price)


# ---------- scoring ----------

_EVENT = re.compile(r"^([A-Z][A-Z0-9]*-[A-Z0-9]+)-(.+)$")


def event_of(ticker):
    m = _EVENT.match(ticker)
    return m.group(1) if m else ticker


def cr1(items):
    """CR1 ratio of sums clustered by print: items (cluster, pnl $, contracts).
    Returns (estimate, lo, hi, clusters) or None. Twin of cluster_stats.ratio_of_sums."""
    g = {}
    for k, n, d in items:
        a = g.setdefault(k, [0.0, 0.0]); a[0] += n; a[1] += d
    if len(g) < 2:
        return None
    sn = sum(a[0] for a in g.values()); sd = sum(a[1] for a in g.values())
    if sd == 0:
        return None
    r = sn / sd
    v = len(g) / (len(g) - 1) * sum((n - r * d) ** 2 for n, d in g.values()) / sd ** 2
    se = math.sqrt(v)
    return r, r - Z95 * se, r + Z95 * se, len(g)


def halves(days, embargo=1):
    """(h1_end, h2_start) as splits.halves: H1 is d < h1_end, H2 is d >= h2_start."""
    ds = sorted(set(days))
    m = len(ds) // 2
    if len(ds) < 2 * embargo + 2:
        return ds[m], ds[m]
    return ds[m - embargo], ds[m + embargo]


def losing_prints(trades):
    tot = {}
    for t in trades:
        tot[t["event"]] = tot.get(t["event"], 0.0) + t["pnl"]
    return sum(1 for v in tot.values() if v < 0)


def verdict(trades, today):
    """The pre-registered decision on forward trades. Returns (state, reasons, stats)."""
    days = sorted({t["day"] for t in trades})
    lp = losing_prints(trades)
    full = cr1([(t["event"], t["pnl"], LOT) for t in trades])
    st = {"trades": len(trades), "prints": len({t["event"] for t in trades}), "losing_prints": lp,
          "days": len(days), "full": full}
    lost = sum(LOT for t in trades if not t["won"])
    implied = sum(LOT * (1 - t["ask"]) for t in trades)
    st["loss_ratio"] = lost / implied if implied else None
    due = (lp >= MIN_LOSING_PRINTS and len(days) >= MIN_DAYS) or today >= VERDICT_DEADLINE
    h = None
    if len(days) >= 2:
        a, b = halves(days)
        h1 = cr1([(t["event"], t["pnl"], LOT) for t in trades if t["day"] < a])
        h2 = cr1([(t["event"], t["pnl"], LOT) for t in trades if t["day"] >= b])
        h = (a, b, h1, h2)
    st["halves"] = h
    if not due:
        return "NOT YET", [f"{lp} of {MIN_LOSING_PRINTS} losing prints, {len(days)} of {MIN_DAYS} days"], st
    if full is None or full[0] <= 0:
        return "FAIL", ["full-window estimate at or below zero"], st
    h1, h2 = (h[2], h[3]) if h else (None, None)
    halves_ci = h1 is not None and h2 is not None and h1[1] > 0 and h2[1] > 0
    halves_pt = h1 is not None and h2 is not None and h1[0] > 0 and h2[0] > 0
    ratio_ok = st["loss_ratio"] is not None and st["loss_ratio"] < 0.9
    if full[1] > 0 and halves_ci and ratio_ok and lp >= MIN_LOSING_PRINTS:
        return "PASS", ["full and both halves above zero, loss ratio < 0.9"], st
    if full[1] > 0 and halves_pt and lp < HOLD_LOSING_PRINTS and today < VERDICT_DEADLINE:
        return "HOLDING", [f"a half's interval touches zero; runs on to {HOLD_LOSING_PRINTS} losing prints"], st
    why = []
    if full[1] <= 0:
        why.append("full-window interval touches zero")
    if not halves_ci:
        why.append("a half's interval touches zero")
    if not ratio_ok:
        why.append("loss ratio not under 0.9")
    if lp < MIN_LOSING_PRINTS:
        why.append(f"only {lp} losing prints")
    return "FAIL", why, st


def trailing_vol(keys, closes, mark, n=60):
    """Realised vol of the last n one-minute Coinbase log returns KNOWN at mark
    (bucket key is the START; a close is known at key + 60). Consecutive minutes only."""
    import bisect
    i = bisect.bisect_right(keys, mark - 60)
    k, c = keys[max(0, i - n - 1):i], closes[max(0, i - n - 1):i]
    rets = [math.log(c[j + 1] / c[j]) for j in range(len(k) - 1) if k[j + 1] - k[j] == 60 and c[j] > 0 and c[j + 1] > 0]
    if len(rets) < n * 0.8:
        return None
    return math.sqrt(sum(r * r for r in rets))


# ---------- deflated Sharpe (Bailey and Lopez de Prado 2014; twin of marketbot-android dsr.py) ----------

EULER_GAMMA = 0.5772156649015328606
# The register on marketbot-android main, 2026-12-06: 91 tested ideas, 1,474 cells.
N_TESTED, N_CELLS = 91, 1474


def _ncdf(x):
    return 0.5 * math.erfc(-x / math.sqrt(2.0))


def _nppf(p):
    import statistics
    return statistics.NormalDist().inv_cdf(p)


def dsr(xs, n):
    """DSR of a per-day series against n trials, V = 1/(T-1). None when undefined."""
    t = len(xs)
    if t < 3:
        return None
    m = sum(xs) / t
    d = [x - m for x in xs]
    sd = math.sqrt(sum(e * e for e in d) / t)
    if sd == 0:
        return None
    sr = m / sd
    skew = sum(e ** 3 for e in d) / t / sd ** 3
    kurt = sum(e ** 4 for e in d) / t / sd ** 4
    v = 1.0 / (t - 1)
    sr0 = 0.0 if n <= 1 else math.sqrt(v) * ((1 - EULER_GAMMA) * _nppf(1 - 1.0 / n) + EULER_GAMMA * _nppf(1 - 1.0 / (n * math.e)))
    den = 1 - skew * sr + (kurt - 1) / 4.0 * sr * sr
    if den <= 0:
        return None
    return _ncdf((sr - sr0) * math.sqrt(t - 1) / math.sqrt(den))
