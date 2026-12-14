"""Edge-discovery 89: five chart-reading methods on BTC 15-minute candles. See PREREG.md.

  python3 candle_methods.py --fetch 2021-01-01     # Coinbase BTC-USD 900s OHLCV -> cache/btc15.csv.gz
  python3 candle_methods.py --score                # rules, halves, day-clustered bootstrap

Read-only and unauthenticated. Candle keys are the bucket START; a bar closes at key + 900.
"""
import argparse, calendar, csv, gzip, math, os, random, sys, time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "discovery"))
OUT = os.path.join(HERE, "out")
CACHE = os.path.join(HERE, "cache")
G = 900
SPLIT = calendar.timegm((2024, 1, 1, 0, 0, 0))
FAMILIES = 7
ALPHA = 0.05 / FAMILIES
BAR = 0.53
MIN_N = 300


# ------------------------------------------------------------------ fetch
def fetch_all(start, log=print):
    import top_five as TF  # whitelisted public fetch
    lo = calendar.timegm(time.strptime(start, "%Y-%m-%d"))
    hi = int(time.time()) // G * G - G
    rows, t, fails = {}, lo, 0
    while t < hi:
        end = min(t + 300 * G, hi)
        d, err = TF.fetch("https://api.exchange.coinbase.com/products/BTC-USD/candles",
                          {"granularity": G, "start": t, "end": end}, nap=0.25)
        if d is None:
            fails += 1
            log(f"  {t}: {err}")
        else:
            for k, low, high, opn, close, vol in d:   # Coinbase order: time, low, high, open, close, volume
                rows[int(k)] = (float(opn), float(high), float(low), float(close), float(vol))
        t = end
        if fails >= 10 and not rows:
            raise SystemExit("Coinbase refused this runner: no candles, nothing scored")
    os.makedirs(CACHE, exist_ok=True)
    p = os.path.join(CACHE, "btc15.csv.gz")
    with gzip.open(p, "wt", newline="") as f:
        f.write("# Coinbase BTC-USD 15-min candles; key = bucket START, close at key+900\n")
        w = csv.writer(f)
        w.writerow(["key", "open", "high", "low", "close", "volume"])
        for k in sorted(rows):
            w.writerow([k, *rows[k]])
    log(f"fetched {len(rows)} bars, {fails} failed requests -> {p}")


def load(p=None):
    p = p or os.path.join(CACHE, "btc15.csv.gz")
    bars = []
    with gzip.open(p, "rt") as f:
        r = csv.reader(l for l in f if not l.startswith("#"))
        next(r)
        for k, o, h, l, c, v in r:
            bars.append((int(k), float(o), float(h), float(l), float(c), float(v)))
    bars.sort()
    return bars


# ------------------------------------------------------------------ indicators
def ema(xs, n):
    a, out, e = 2 / (n + 1), [], None
    for x in xs:
        e = x if e is None else a * x + (1 - a) * e
        out.append(e)
    return out


def rsi(closes, n=14):
    out = [None] * len(closes)
    gain = loss = 0.0
    for i in range(1, len(closes)):
        d = closes[i] - closes[i - 1]
        g, l = max(d, 0.0), max(-d, 0.0)
        if i <= n:
            gain += g / n; loss += l / n
            if i == n:
                out[i] = 100.0 if loss == 0 else 100 - 100 / (1 + gain / loss)
            continue
        gain = (gain * (n - 1) + g) / n
        loss = (loss * (n - 1) + l) / n
        out[i] = 100.0 if loss == 0 else 100 - 100 / (1 + gain / loss)
    return out


def contiguous(bars, i, back):
    """True when bars i-back..i are consecutive 15-min bars (no gap)."""
    return i - back >= 0 and bars[i][0] - bars[i - back][0] == back * G


# ------------------------------------------------------------------ signals
def signals(bars, grid_offset=0.0):
    """[(i, family, name, direction)] fired at the CLOSE of bar i. direction +1 up / -1 down."""
    closes = [b[4] for b in bars]
    r = rsi(closes)
    e20, e50 = ema(closes, 20), ema(closes, 50)
    out = []
    vw_num = vw_den = 0.0
    vw_day, vw_n = None, 0
    for i, (k, o, h, l, c, v) in enumerate(bars):
        day = k // 86400
        if day != vw_day:
            vw_day, vw_num, vw_den, vw_n = day, 0.0, 0.0, 0
        vw_num += (h + l + c) / 3 * v
        vw_den += v
        vw_n += 1
        if not contiguous(bars, i, 3):
            continue
        po, ph, pl, pc = bars[i - 1][1:5]
        body, rng = abs(c - o), h - l
        # 1. patterns
        if pc < po and c > o and o <= pc and c >= po and (c - o) > (po - pc):
            out.append((i, "patterns", "bullish engulfing", 1))
        if pc > po and c < o and o >= pc and c <= po and (o - c) > (pc - po):
            out.append((i, "patterns", "bearish engulfing", -1))
        fell = c < bars[i - 3][4] and pc < bars[i - 3][4]
        rose = c > bars[i - 3][4] and pc > bars[i - 3][4]
        lower, upper = min(o, c) - l, h - max(o, c)
        if body > 0 and lower >= 2 * body and upper <= 0.5 * body and fell:
            out.append((i, "patterns", "hammer", 1))
        if body > 0 and upper >= 2 * body and lower <= 0.5 * body and rose:
            out.append((i, "patterns", "shooting star", -1))
        if rng > 0 and body <= 0.1 * rng and (fell or rose):
            out.append((i, "patterns", "doji reversal", 1 if fell else -1))
        three = [bars[j] for j in (i - 2, i - 1, i)]
        if all(b[4] > b[1] for b in three) and three[0][4] < three[1][4] < three[2][4] and \
                all(three[j - 1][1] <= three[j][1] <= three[j - 1][4] for j in (1, 2)):
            out.append((i, "patterns", "three white soldiers", 1))
        if all(b[4] < b[1] for b in three) and three[0][4] > three[1][4] > three[2][4] and \
                all(three[j - 1][4] <= three[j][1] <= three[j - 1][1] for j in (1, 2)):
            out.append((i, "patterns", "three black crows", -1))
        # 2. RSI
        if r[i] is not None and r[i] < 30:
            out.append((i, "rsi", "rsi < 30", 1))
        elif r[i] is not None and r[i] > 70:
            out.append((i, "rsi", "rsi > 70", -1))
        # 3. Bollinger
        if contiguous(bars, i, 19):
            w = closes[i - 19:i + 1]
            m = sum(w) / 20
            sd = math.sqrt(sum((x - m) ** 2 for x in w) / 20)
            if sd > 0 and c < m - 2 * sd:
                out.append((i, "bollinger", "below lower band", 1))
            elif sd > 0 and c > m + 2 * sd:
                out.append((i, "bollinger", "above upper band", -1))
        # 4. VWAP
        if vw_n >= 8 and vw_den > 0:
            dev = c / (vw_num / vw_den) - 1
            if dev >= 0.01:
                out.append((i, "vwap", "1% above vwap", -1))
            elif dev <= -0.01:
                out.append((i, "vwap", "1% below vwap", 1))
        # 5. EMA crossover (needs 50 bars of history, contiguous)
        if contiguous(bars, i, 50):
            if e20[i - 1] <= e50[i - 1] and e20[i] > e50[i]:
                out.append((i, "ema cross", "20 over 50", 1))
            elif e20[i - 1] >= e50[i - 1] and e20[i] < e50[i]:
                out.append((i, "ema cross", "20 under 50", -1))
        # 6 and 7. round numbers
        fam6, fam7 = ("round reject", "round break") if grid_offset == 0 else (
            "control reject", "control break")
        up_level = math.ceil((pc - grid_offset) / 1000) * 1000 + grid_offset
        if up_level == pc:
            up_level += 1000
        dn_level = math.floor((pc - grid_offset) / 1000) * 1000 + grid_offset
        if dn_level == pc:
            dn_level -= 1000
        if h >= up_level * (1 - 0.0015) and h < up_level and c < up_level:
            out.append((i, fam6, "rejected below level", -1))
        if l <= dn_level * (1 + 0.0015) and l > dn_level and c > dn_level:
            out.append((i, fam6, "rejected above level", 1))
        if pc < up_level < c:
            out.append((i, fam7, "closed up through level", 1))
        if pc > dn_level > c:
            out.append((i, fam7, "closed down through level", -1))
    return out


def outcome(bars, i, ahead):
    """+1 if the close `ahead` bars on is strictly higher, -1 if not; None on a gap."""
    j = i + ahead
    if j >= len(bars) or bars[j][0] - bars[i][0] != ahead * G:
        return None
    return 1 if bars[j][4] > bars[i][4] else -1


# ------------------------------------------------------------------ scoring
def boot_hit(rows, alpha, draws=2000, seed=20261214):
    """rows: [(day, hits, n)]. Pooled hit rate and a (1-alpha) interval bootstrapped by day."""
    days = {}
    for d, h, n in rows:
        a = days.setdefault(d, [0, 0]); a[0] += h; a[1] += n
    keys = sorted(days)
    N = sum(v[1] for v in days.values())
    if not N:
        return None, None, None
    hit = sum(v[0] for v in days.values()) / N
    rng = random.Random(seed)
    xs = []
    for _ in range(draws):
        h = n = 0
        for _ in keys:
            v = days[rng.choice(keys)]
            h += v[0]; n += v[1]
        xs.append(h / n)
    xs.sort()
    return hit, xs[int(alpha / 2 * draws)], xs[int((1 - alpha / 2) * draws) - 1]


def table(bars, sigs, ahead):
    by = {}
    for i, fam, name, d in sigs:
        o = outcome(bars, i, ahead)
        if o is None:
            continue
        k = bars[i][0] + G
        rec = (k // 86400, 1 if o == d else 0, 1, k >= SPLIT)
        by.setdefault((fam, None), []).append(rec)
        by.setdefault((fam, name), []).append(rec)
    return by


def verdict(rec):
    hit, lo, hi = boot_hit([(d, h, n) for d, h, n, _ in rec], ALPHA)
    h1 = [r for r in rec if not r[3]]
    h2 = [r for r in rec if r[3]]
    r1 = sum(r[1] for r in h1) / len(h1) if h1 else float("nan")
    r2 = sum(r[1] for r in h2) / len(h2) if h2 else float("nan")
    ok = (len(h1) >= MIN_N and len(h2) >= MIN_N and r1 >= BAR and r2 >= BAR and lo is not None
          and lo > 0.5)
    return hit, lo, hi, r1, r2, len(h1), len(h2), ok


def score(bars, log=print):
    assert all(bars[j][0] > bars[j - 1][0] for j in range(1, len(bars))), "bars out of order"
    sigs = signals(bars) + [s for s in signals(bars, 370.0) if s[1].startswith("control")]
    ups = [outcome(bars, i, 1) for i in range(len(bars))]
    base1 = [u for i, u in enumerate(ups) if u is not None and bars[i][0] + G < SPLIT]
    base2 = [u for i, u in enumerate(ups) if u is not None and bars[i][0] + G >= SPLIT]
    log(f"bars: {len(bars)}, {time.strftime('%Y-%m-%d', time.gmtime(bars[0][0]))} to "
        f"{time.strftime('%Y-%m-%d', time.gmtime(bars[-1][0] + G))}")
    log(f"drift baseline, share of bars closing up: H1 {base1.count(1) / len(base1):.3f}, "
        f"H2 {base2.count(1) / len(base2):.3f}")
    log(f"pass bar: >= {BAR:.0%} both halves, {100 * (1 - ALPHA):.2f}% day-bootstrap interval "
        f"above 50%, >= {MIN_N} signals per half\n")
    for ahead, label in ((1, "next 15 minutes (primary)"), (4, "next 60 minutes (secondary, no pass)")):
        log(f"== {label}")
        by = table(bars, sigs, ahead)
        fams = sorted({f for f, n in by if n is None}, key=lambda f: (f.startswith("control"), f))
        for fam in fams:
            hit, lo, hi, r1, r2, n1, n2, ok = verdict(by[(fam, None)])
            tag = ("PASS" if ok else "fail") if ahead == 1 and not fam.startswith("control") else "info"
            log(f"{fam:16s} {tag}  hit {hit:.3f} [{lo:.3f}, {hi:.3f}]  H1 {r1:.3f} (n {n1})  "
                f"H2 {r2:.3f} (n {n2})")
            for (f, name), rec in sorted(by.items(), key=lambda x: str(x[0])):
                if f == fam and name is not None:
                    n = len(rec)
                    h = sum(r[1] for r in rec) / n
                    a = [r for r in rec if not r[3]]; b = [r for r in rec if r[3]]
                    log(f"    {name:26s} hit {h:.3f} n {n:6d}  H1 "
                        f"{(sum(r[1] for r in a) / len(a)) if a else float('nan'):.3f}  H2 "
                        f"{(sum(r[1] for r in b) / len(b)) if b else float('nan'):.3f}")
        log("")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--fetch")
    ap.add_argument("--score", action="store_true")
    a = ap.parse_args()
    if a.fetch:
        fetch_all(a.fetch)
    if a.score:
        score(load())


if __name__ == "__main__":
    main()
