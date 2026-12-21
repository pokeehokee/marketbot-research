"""Edge-discovery 89, stage 2: do KXBTC15M prices already carry the Bollinger/RSI reversion?
See PREREG.md, "Stage 2 addendum". Read-only, unauthenticated Kalshi reads through the
discovery suite's whitelisted client.

  python3 kalshi_check.py --days 365
"""
import argparse, math, os, random, sys, time
from concurrent.futures import ThreadPoolExecutor

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", "discovery"))
import candle_methods as C  # noqa: E402
import top_five as TF       # noqa: E402

FAMS = ("bollinger", "rsi")
ALPHA = 0.05 / len(FAMS)


def taker_fee(p):
    return math.ceil(round(7 * p * (1 - p), 9)) / 100.0


def signal_at_open(bars):
    """{window open ts: {family: direction}} from signals fired at the close of the bar ending there."""
    out = {}
    for i, fam, _n, d in C.signals(bars):
        if fam in FAMS:
            out.setdefault(bars[i][0] + C.G, {})[fam] = d
    return out


def close_at(bars):
    return {k + C.G: c for k, _o, _h, _l, c, _v in bars}


def pick_market(ms, spot):
    """One market per close: the floor nearest the Coinbase close at the window's open."""
    by = {}
    for m in ms:
        if m["floor"] is None or not m["result"] or not m["close_ts"]:
            continue
        p = spot.get(int(m["close_ts"]) - 900)
        if p is None:
            continue
        d = abs(m["floor"] - p)
        if m["close_ts"] not in by or d < by[m["close_ts"]][0]:
            by[m["close_ts"]] = (d, m)
    return [v[1] for v in by.values()]


def entry(cs, opn):
    """(yes_bid, yes_ask) from the first 1-min candle ending in (opn, opn+120] with both sides."""
    for k in sorted(cs, key=lambda k: int(k["end_period_ts"])):
        e = int(k["end_period_ts"])
        if opn < e <= opn + 120:
            b, a = TF.side_close(k, "yes_bid"), TF.side_close(k, "yes_ask")
            if b is not None and a is not None and a > b:
                return b, a
    return None


def price(direction, bid, ask):
    """(taker price, maker price) of the predicted side."""
    return (ask, bid) if direction == 1 else (1 - bid, 1 - ask)


def boot_ev(rows, alpha, draws=2000, seed=20261214):
    days = {}
    for d, pnl in rows:
        a = days.setdefault(d, [0.0, 0]); a[0] += pnl; a[1] += 1
    keys = sorted(days)
    n = sum(v[1] for v in days.values())
    if not n:
        return None, None, None
    ev = sum(v[0] for v in days.values()) / n
    rng = random.Random(seed)
    xs = []
    for _ in range(draws):
        s = c = 0
        for _ in keys:
            v = days[rng.choice(keys)]; s += v[0]; c += v[1]
        xs.append(s / c)
    xs.sort()
    return ev, xs[int(alpha / 2 * draws)], xs[int((1 - alpha / 2) * draws) - 1]


def hit_only(with_sig, ms, sig, mcut, log):
    """Post-hoc, information only: the stage-1 rule scored on KXBTC15M's own settlement."""
    up_all = sum(1 for m in ms if m["result"] == "yes") / max(1, len(ms))
    log(f"POST-HOC, NOT A PASS TEST. Base rate of YES over all windows: {up_all:.3f}")
    for f in FAMS:
        r = []
        for m in with_sig:
            opn = int(m["close_ts"]) - 900
            d = sig[opn].get(f)
            if d is None:
                continue
            r.append((opn // 86400, 1 if (m["result"] == "yes") == (d == 1) else 0, 1, opn >= mcut))
        hit, lo, hi = C.boot_hit([x[:3] for x in r], ALPHA)
        old = [x[1] for x in r if not x[3]]
        new = [x[1] for x in r if x[3]]
        log(f"{f:10s} n {len(r)}  hit on Kalshi result {hit:.3f} [{lo:.3f}, {hi:.3f}]  "
            f"before the Oct 15 cutoff {sum(old) / max(1, len(old)):.3f} (n {len(old)})  "
            f"after {sum(new) / max(1, len(new)):.3f} (n {len(new)})")


KEEP = os.path.join(HERE, "out", "kalshi-priced.csv")


def keep(got, log, path=KEEP):
    """Merge this run's priced windows into a running file, so windows read while Kalshi's live
    tier still serves bid and ask survive the cutoff moving past them. Returns the merged set."""
    import csv
    rows = {}
    if os.path.exists(path):
        with open(path) as f:
            for r in csv.DictReader(f):
                rows[r["ticker"]] = r
    for m, (b, ak) in got:
        rows[m["ticker"]] = {"ticker": m["ticker"], "close_ts": int(m["close_ts"]),
                             "result": m["result"], "yes_bid": b, "yes_ask": ak}
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", newline="") as f:
        w = csv.DictWriter(f, ["ticker", "close_ts", "result", "yes_bid", "yes_ask"])
        w.writeheader()
        for k in sorted(rows, key=lambda k: int(rows[k]["close_ts"])):
            w.writerow(rows[k])
    out = [({"ticker": r["ticker"], "close_ts": int(r["close_ts"]), "result": r["result"]},
            (float(r["yes_bid"]), float(r["yes_ask"]))) for r in rows.values()]
    log(f"windows kept across all runs: {len(out)}\n")
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=365)
    ap.add_argument("--control", type=int, default=1500, help="no-signal windows priced for the mid")
    ap.add_argument("--hit-only", action="store_true",
                    help="post-hoc info: hit rate on Kalshi's own result for every signal window, no prices")
    a = ap.parse_args()
    log = lambda s: print(s, flush=True)
    bars = C.load()
    sig, spot = signal_at_open(bars), close_at(bars)
    mcut, _ = TF.kalshi_cutoffs(log)
    hi = int(time.time()) // 900 * 900
    lo = hi - a.days * 86400
    ms = [TF.mkt_row(m) for m in TF.list_settled("KXBTC15M", lo, hi, mcut, log)]
    ms = [m for m in ms if m["close_ts"] and lo <= m["close_ts"] <= hi]
    ms = pick_market(ms, spot)
    log(f"KXBTC15M: {len(ms)} settled windows with a Coinbase open price, last {a.days} days")
    with_sig = [m for m in ms if (int(m["close_ts"]) - 900) in sig]
    rng = random.Random(7)
    ctrl = [m for m in ms if (int(m["close_ts"]) - 900) not in sig]
    ctrl = rng.sample(ctrl, min(a.control, len(ctrl)))
    log(f"windows opening on a signal: {len(with_sig)}; control windows priced: {len(ctrl)}")
    if a.hit_only:
        hit_only(with_sig, ms, sig, mcut, log)
        return

    def one(m):
        opn = int(m["close_ts"]) - 900
        cs, _t = TF.candles("KXBTC15M", m["ticker"], opn, opn + 180, mcut)
        return m, (entry(cs, opn) if cs else None)

    got, miss = [], 0
    with ThreadPoolExecutor(max_workers=8) as pool:
        for m, e in pool.map(one, with_sig + ctrl):
            if e is None:
                miss += 1
            else:
                got.append((m, e))
    log(f"priced {len(got)}, no two-sided quote in the first two minutes: {miss}")
    got = keep(got, log)

    mids = {"up signal": [], "down signal": [], "no signal": []}
    rows = {f: [] for f in FAMS}
    mk = {f: [] for f in FAMS}
    for m, (b, ak) in got:
        opn = int(m["close_ts"]) - 900
        s = sig.get(opn, {})
        day = opn // 86400
        win = m["result"]
        if not s:
            mids["no signal"].append((b + ak) / 2)
            continue
        dirs = set(s.values())
        if len(dirs) == 1:
            mids["up signal" if 1 in dirs else "down signal"].append((b + ak) / 2)
        for f, d in s.items():
            tp, mp = price(d, b, ak)
            won = (win == "yes") == (d == 1)
            rows[f].append((day, (1.0 if won else 0.0) - tp - taker_fee(tp), won, opn))
            mk[f].append((day, (1.0 if won else 0.0) - mp))
    for k, v in mids.items():
        if v:
            log(f"mean YES mid at entry, {k:12s}: {sum(v) / len(v):.3f} (n {len(v)})")
    log("")
    times = sorted(r[3] for f in FAMS for r in rows[f])
    split = times[len(times) // 2] if times else 0
    log(f"pass bar: taker EV > 0 with {100 * (1 - ALPHA):.1f}% day-bootstrap interval above 0, "
        f"both halves positive, >= 30 losing windows")
    for f in FAMS:
        r = rows[f]
        if not r:
            log(f"{f}: no priced windows"); continue
        ev, l, h = boot_ev([(d, p) for d, p, _w, _t in r], ALPHA)
        h1 = [p for d, p, _w, t in r if t < split]
        h2 = [p for d, p, _w, t in r if t >= split]
        losses = sum(1 for *_x, w, _t in r if not w)
        hit = 1 - losses / len(r)
        ok = l is not None and l > 0 and h1 and h2 and sum(h1) > 0 and sum(h2) > 0 and losses >= 30
        mev, ml, mh = boot_ev(mk[f], ALPHA)
        log(f"{f:10s} {'PASS' if ok else 'fail'}  n {len(r)}  hit {hit:.3f}  taker EV "
            f"{100 * ev:+.2f}c [{100 * l:+.2f}, {100 * h:+.2f}]  halves "
            f"{100 * sum(h1) / max(1, len(h1)):+.2f}c / {100 * sum(h2) / max(1, len(h2)):+.2f}c  "
            f"losses {losses}")
        log(f"{'':10s}       resting at the bid (fill unknown, info): {100 * mev:+.2f}c "
            f"[{100 * ml:+.2f}, {100 * mh:+.2f}]")


if __name__ == "__main__":
    main()
