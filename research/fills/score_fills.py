#!/usr/bin/env python3
"""Score the fill test: would OUR order, joining at the BACK of the queue, have filled -- and on which trades?

Inputs are the snapshots fill_recorder.py writes (one artifact per 20-minute run, `snap-*.csv.gz`),
joined to the public trade tape read afterwards at full resolution. Read-only and unauthenticated
(taker_flow_screen.get and its whitelist).

THE ORDER WE SIMULATE
--------------------
One lot of LOT contracts per market, resting on the FAVOURITE at its best bid, i.e. selling the
cheap side as a maker:
  * YES is the cheap side (yes_ask = c): we rest a NO bid at 1 - c. The queue ahead of us is the
    size at the best NO bid, which the listing reports as `yes_ask_size`. A taker who BUYS YES at
    yes_price p hits a NO bid at 1 - p: p == c is our level, p > c went THROUGH our level.
  * NO is the cheap side (1 - yes_bid = c): we rest a YES bid at 1 - c, behind `yes_bid_size`.
    A taker who buys NO at price q: q == c is our level, q > c went through.

At each snapshot where the market qualifies, the order sits at the back of the current best bid.
Volume traded at our level counts down the queue ahead of us; only what trades past it fills us.
A trade THROUGH our level fills whatever is left. Cancellations ahead of us are ignored, which can
only make the fill rate LOWER than reality: the model is conservative. If the next snapshot shows
the same side and price, the queue position carries over; otherwise the order rejoins at the back.
A market that stops qualifying (price left the band, lead left the window) cancels the remainder.

WHAT IS GRADED
--------------
Each filled contract bought the favourite at 1 - c: it earns c if the favourite wins and loses
1 - c if not, minus the maker fee where the series charges one (ceil(0.0175 x C x P x (1-P)) per
order). Implied losses are summed over CONTRACTS (c per contract) and compared with lost CONTRACTS:
the unit is the same on both sides of the division. Markets are counted separately.

The comparison that matters is fills against the TAPE: every taker trade in the same cell on the
same markets, i.e. what the 2026-11-24 screen measured. A fill rate that is fine but lands only on
the trades that lose is adverse selection, and it is the thing that killed the retired weather book.

Run:  python3 -I score_fills.py --snaps DIR --db score.db [--budget-min 50]   (reads the tape)
      python3 -I score_fills.py --snaps DIR --db score.db --report               (offline)
"""
from __future__ import annotations

import argparse
import csv
import glob
import gzip
import math
import os
import random
import sqlite3
import sys
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "discovery"))
import taker_flow_screen as T  # noqa: E402  (get with the read-only whitelist, trade_fields, utc)

LOT = 5
H = 3600

# name -> (group, cheap-side band [lo, hi], lead window to the EARLIER of close/expiry [lo, hi] s)
STRATEGIES = {
    "sports 3-24h 3-10c": ("sports", (0.03, 0.10), (3 * H, 24 * H)),
    "temp 11-20c": ("temp", (0.11, 0.20), (0, 26 * H)),
    # idea #39: the app's commodity longshot as shipped (cheap side 0.02-0.25, 40-90 min to close)
    "commodity 40-90m 2-25c": ("commodity", (0.02, 0.25), (40 * 60, 90 * 60)),
}
# Sub-cells reported inside each strategy, matching the screen's own cells.
SUBCELLS = {
    "sports 3-24h 3-10c": [("3-12h 3-5c", (0.03, 0.05), (3 * H, 12 * H)),
                           ("3-12h 6-10c", (0.06, 0.10), (3 * H, 12 * H)),
                           ("12-24h 3-10c", (0.03, 0.10), (12 * H, 24 * H))],
    "temp 11-20c": [("lead <6h", (0.11, 0.20), (0, 6 * H)),
                    ("lead 6-26h", (0.11, 0.20), (6 * H, 26 * H))],
    "commodity 40-90m 2-25c": [("2-10c", (0.02, 0.10), (40 * 60, 90 * 60)),
                               ("11-25c", (0.11, 0.25), (40 * 60, 90 * 60))],
}
MAX_WINDOW = 45 * 60   # a gap between snapshots longer than this does not extend the order
EPS = 1e-6


# ------------------------------------------------------------------ snapshots

def fnum(x):
    if x is None or x == "":
        return None
    try:
        return float(x)
    except ValueError:
        return None


def load_snaps(snap_dir):
    """{ticker: [row, ...] sorted by snapshot_ts}, deduplicated across artifacts."""
    seen = {}
    files = sorted(glob.glob(os.path.join(snap_dir, "**", "snap-*.csv.gz"), recursive=True))
    for f in files:
        with gzip.open(f, "rt", newline="", encoding="utf-8") as fh:
            for r in csv.DictReader(fh):
                k = (r["ticker"], int(r["snapshot_ts"]))
                if k in seen:
                    continue
                seen[k] = dict(
                    ticker=r["ticker"], ts=int(r["snapshot_ts"]), grp=r["grp"], series=r["series"],
                    event=r["event"], close_ts=fnum(r["close_ts"]), exp_ts=fnum(r["exp_ts"]),
                    lead=fnum(r["lead_s"]), yes_bid=fnum(r["yes_bid"]),
                    yes_bid_size=fnum(r["yes_bid_size"]), yes_ask=fnum(r["yes_ask"]),
                    yes_ask_size=fnum(r["yes_ask_size"]))
    out = {}
    for r in seen.values():
        out.setdefault(r["ticker"], []).append(r)
    for v in out.values():
        v.sort(key=lambda r: r["ts"])
    return out, len(files)


def quote(r):
    """(fav_side, c, queue_ahead) for the order we would rest, or None.

    fav_side is the outcome we BUY: 'no' when YES is cheap, 'yes' when NO is cheap."""
    opts = []
    if r["yes_ask"] is not None and r["yes_ask_size"] is not None:
        opts.append(("no", round(r["yes_ask"], 4), r["yes_ask_size"]))
    if r["yes_bid"] is not None and r["yes_bid_size"] is not None:
        opts.append(("yes", round(1.0 - r["yes_bid"], 4), r["yes_bid_size"]))
    if not opts:
        return None
    return min(opts, key=lambda o: (o[1], o[0]))


def qualifies(r, band, lead_win):
    q = quote(r)
    if q is None or r["lead"] is None:
        return None
    if not (band[0] - EPS <= q[1] <= band[1] + EPS):
        return None
    if not (lead_win[0] <= r["lead"] <= lead_win[1]):
        return None
    return q


# ------------------------------------------------------------------ the fill model

def taker_hits(trades, fav, c, lo, hi):
    """(volume at our level, volume through our level) in [lo, hi).

    trades are (ts, taker_side, taker_price, count). A taker who bought the CHEAP side (the side
    opposite our favourite) at taker_price is the only flow that can fill a resting favourite bid."""
    cheap_side = "yes" if fav == "no" else "no"
    at = thr = 0.0
    for ts, side, price, count in trades:
        if ts < lo or ts >= hi or side != cheap_side:
            continue
        if abs(price - c) < EPS:
            at += count
        elif price > c + EPS:
            thr += count
    return at, thr


def simulate(snaps, trades, band, lead_win, lot=LOT):
    """One market. Returns None if it never qualified, else a dict with the fill and its terms.

    snaps: the market's snapshots in time order. trades: (ts, taker_side, taker_price, count)."""
    joined = False
    filled = 0.0
    cost = 0.0          # sum of contracts x price paid for the favourite
    fav0 = None
    first_fill = None
    ahead = None
    cur = None          # (fav, c) of the order now resting
    for i, r in enumerate(snaps):
        q = qualifies(r, band, lead_win)
        if q is None:
            cur, ahead = None, None
            continue
        fav, c, size = q
        if fav0 is not None and fav != fav0:
            # The favourite flipped: a real bot holding a fill would not buy the other side.
            if filled > 0:
                break
            fav0 = fav
        fav0 = fav0 or fav
        joined = True
        if cur != (fav, c) or ahead is None:
            ahead = size                       # join at the back of the current best bid
            cur = (fav, c)
        lo = r["ts"]
        nxt = snaps[i + 1]["ts"] if i + 1 < len(snaps) else lo + 20 * 60
        hi = min(nxt, lo + MAX_WINDOW)
        # never fill after the lead window closes (sports: fills only while >= 3h out)
        end_ts = min(t for t in (r["close_ts"], r["exp_ts"]) if t) if (r["close_ts"] or r["exp_ts"]) else None
        if end_ts is not None:
            hi = min(hi, end_ts - lead_win[0])
        if hi <= lo:
            continue
        at, thr = taker_hits(trades, fav, c, lo, hi)
        want = lot - filled
        got = 0.0
        if thr > 0:
            got = want
        else:
            got = min(want, max(0.0, at - ahead))
        ahead = max(0.0, ahead - at)
        if got > 0:
            if first_fill is None:
                first_fill = (lo, c)
            filled += got
            cost += got * (1.0 - c)
        if filled >= lot - EPS:
            break
    if not joined:
        return None
    return dict(fav=fav0, filled=filled, cost=cost, first=first_fill)


def maker_fee(fee_type, n, p):
    """Kalshi maker fee for one order of n contracts at price p, in dollars (rounded up per order)."""
    if n <= 0 or not fee_type or "maker" not in fee_type:
        return 0.0
    return math.ceil(0.0175 * n * p * (1 - p) * 100 - 1e-9) / 100.0


# ------------------------------------------------------------------ tape and results

def init_db(path):
    db = sqlite3.connect(path)
    db.executescript("""
    CREATE TABLE IF NOT EXISTS market(ticker TEXT PRIMARY KEY, series TEXT, result TEXT,
        status TEXT, close_ts REAL, read_ok INTEGER);
    CREATE TABLE IF NOT EXISTS trade(ticker TEXT, trade_id TEXT, ts REAL, side TEXT, price REAL,
        count REAL, PRIMARY KEY(ticker, trade_id));
    CREATE TABLE IF NOT EXISTS series(ticker TEXT PRIMARY KEY, fee_type TEXT);
    """)
    return db


def read_tape(db, by_ticker, budget_s, log=print):
    """Result and every trade from the first snapshot to the end, per market. Resumable."""
    # A market read before it settled has result NULL; read it again so the final score sees it.
    done = {t for (t,) in db.execute(
        "SELECT ticker FROM market WHERE read_ok=1 AND result IS NOT NULL")}
    todo = [t for t in by_ticker if t not in done]
    log(f"tape: {len(by_ticker)} markets, {len(done)} already read, {len(todo)} to read")
    for s in sorted({v[0]["series"] for v in by_ticker.values()}):
        if db.execute("SELECT 1 FROM series WHERE ticker=?", (s,)).fetchone():
            continue
        d, err = T.get(f"/series/{urllib.parse.quote(s)}")
        if not d or not d.get("series"):
            raise RuntimeError(f"series {s} unreadable ({err}); refusing to guess its fee type")
        db.execute("INSERT INTO series VALUES(?,?)", (s, d["series"].get("fee_type")))
        log(f"  {s}: fee_type {d['series'].get('fee_type')}")
    db.commit()
    t0 = time.time()

    def one(tk):
        d, err = T.get(f"/markets/{urllib.parse.quote(tk)}")
        if not d or not d.get("market"):
            return tk, None, None, err
        m = d["market"]
        lo = by_ticker[tk][0]["ts"] - 60
        trades, cursor = [], None
        while True:
            p = {"ticker": tk, "min_ts": int(lo), "limit": 1000}
            if cursor:
                p["cursor"] = cursor
            page, err = T.get("/markets/trades", p)
            if page is None:
                return tk, m, None, err
            trades += page.get("trades") or []
            cursor = page.get("cursor")
            if not cursor or not page.get("trades"):
                break
        return tk, m, trades, None

    failed = 0
    with ThreadPoolExecutor(8) as pool:
        for k in range(0, len(todo), 64):
            if time.time() - t0 > budget_s:
                log(f"tape: budget spent, {len(todo) - k} markets left for the next run")
                break
            for tk, m, trades, err in pool.map(one, todo[k:k + 64]):
                if m is None or trades is None:
                    failed += 1
                    continue
                res = (m.get("result") or "").lower()
                db.execute("INSERT OR REPLACE INTO market VALUES(?,?,?,?,?,1)",
                           (tk, by_ticker[tk][0]["series"], res if res in ("yes", "no") else None,
                            m.get("status"), T.utc(m.get("close_time"))))
                for t in trades:
                    f = T.trade_fields(t)
                    if not f or f[0] != tk:
                        continue
                    _, ts, side, price, count = f
                    db.execute("INSERT OR IGNORE INTO trade VALUES(?,?,?,?,?,?)",
                               (tk, t.get("trade_id") or f"{ts}-{side}-{price}-{count}", ts, side,
                                price, count))
            db.commit()
            log(f"  read {min(k + 64, len(todo))}/{len(todo)}, failed {failed}, "
                f"{time.time() - t0:.0f}s", )
    return failed


# ------------------------------------------------------------------ scoring

ADJ_CELLS = 4


def boot(rows, draws=2000, seed=20261201, alpha=0.05):
    """Per-contract EV and a (1-alpha) interval bootstrapped by DAY. rows: (day, pnl, contracts)."""
    days = {}
    for d, pnl, n in rows:
        a = days.setdefault(d, [0.0, 0.0])
        a[0] += pnl
        a[1] += n
    keys = sorted(days)
    tot_n = sum(v[1] for v in days.values())
    if not keys or tot_n <= 0:
        return None, None, None
    ev = sum(v[0] for v in days.values()) / tot_n
    if len(keys) < 2:
        return ev, None, None
    rng = random.Random(seed)
    xs = []
    for _ in range(draws):
        p = n = 0.0
        for _ in keys:
            v = days[rng.choice(keys)]
            p += v[0]
            n += v[1]
        if n > 0:
            xs.append(p / n)
    xs.sort()
    return ev, xs[int(alpha / 2 * len(xs))], xs[int((1 - alpha / 2) * len(xs)) - 1]


def gap_lines(mk):
    """Why OUR FILLS and TAPE differ. The tape is weighted by contracts, so a few busy markets
    dominate it; our book takes one lot per market. These lines put both on the same footing."""
    def per_ct(rows):
        n = sum(r[2] for r in rows)
        return (sum(r[1] for r in rows) / n * 100) if n else float("nan")

    def mk_weighted(rows):
        xs = [r[1] / r[2] for r in rows if r[2] > 0]
        return (sum(xs) / len(xs) * 100) if xs else float("nan"), len(xs)

    traded = [r for r in mk if r[2] > 0]
    ours = [r for r in traded if r[3]]
    lines = []
    mw, n_mw = mk_weighted(traded)
    lines.append(f"   GAP: tape per contract {per_ct(traded):+.2f}c; tape one-weight-per-market "
                 f"{mw:+.2f}c on {n_mw} markets")
    mw2, n2 = mk_weighted(ours)
    lines.append(f"   GAP: tape on the markets WE filled {per_ct(ours):+.2f}c per contract, "
                 f"{mw2:+.2f}c one-weight-per-market ({n2} markets)")
    if traded:
        vols = sorted(r[2] for r in traded)
        med = vols[len(vols) // 2]
        for lab, sel in (("quiet", lambda r: r[2] < med), ("busy", lambda r: r[2] >= med)):
            sub = [r for r in mk if r[3] and sel(r)]
            n = sum(r[5] for r in sub)
            ev = (sum(r[4] for r in sub) / n * 100) if n else float("nan")
            lines.append(f"   GAP: our fills in {lab} markets (tape volume vs median {med:.0f} ct): "
                         f"{ev:+.2f}c/ct on {len(sub)} markets")
    return lines


def day_of(ts):
    return time.strftime("%Y-%m-%d", time.gmtime(ts))


def score(by_ticker, db, n_files, log=print):
    res = {t: (r, s, c) for t, s, r, c in db.execute("SELECT ticker, series, result, close_ts FROM market")}
    fees = dict(db.execute("SELECT ticker, fee_type FROM series"))
    tapes = {}
    for tk, ts, side, price, count in db.execute("SELECT ticker, ts, side, price, count FROM trade"):
        tapes.setdefault(tk, []).append((ts, side, price, count))
    all_ts = [r["ts"] for v in by_ticker.values() for r in v]
    span_days = (max(all_ts) - min(all_ts)) / 86400 if all_ts else 0
    log(f"snapshots: {n_files} artifacts, {len(all_ts)} rows, {len(by_ticker)} markets, "
        f"{day_of(min(all_ts))} to {day_of(max(all_ts))} ({span_days:.2f} days)")
    log(f"tape: {len(res)} markets read, {sum(1 for v in res.values() if v[0])} settled\n")

    for name, (grp, band, lead_win) in STRATEGIES.items():
        cells = [(name, band, lead_win)] + [(f"  {n}", b, l) for n, b, l in SUBCELLS.get(name, [])]
        for cname, b, lw in cells:
            joined = filled_mk = unresolved = 0
            fills = []      # (day, pnl, contracts, lost_ct, implied_ct, lost_market)
            tape = []       # every cheap-side taker trade in the cell on these markets
            mk = []         # per market: (day, tape pnl, tape ct, we filled?, our pnl, our ct)
            capital = 0.0
            for tk, snaps in by_ticker.items():
                if snaps[0]["grp"] != grp:
                    continue
                trades = tapes.get(tk, [])
                sim = simulate(snaps, trades, b, lw)
                if sim is None:
                    continue
                r = res.get(tk)
                result = r[0] if r else None
                if result is None:
                    unresolved += 1
                    continue
                joined += 1
                close = r[2] or snaps[-1]["close_ts"] or snaps[-1]["ts"]
                day = day_of(close)
                # tape baseline: cheap-side taker buys in the band while the market was in the window
                end_ts = min(t for t in (snaps[0]["close_ts"], snaps[0]["exp_ts"]) if t) if (
                    snaps[0]["close_ts"] or snaps[0]["exp_ts"]) else close
                t_p = t_n = 0.0
                for ts, side, price, count in trades:
                    if not (b[0] - EPS <= price <= b[1] + EPS):
                        continue
                    if not (lw[0] <= end_ts - ts <= lw[1]):
                        continue
                    if ts < snaps[0]["ts"]:
                        continue
                    won = 1.0 if side == result else 0.0
                    fee = maker_fee(fees.get(snaps[0]["series"]), LOT, 1 - price) / LOT
                    tape.append((day, count * (price - won) - fee * count, count))
                    t_p += count * (price - won) - fee * count
                    t_n += count
                if sim["filled"] <= EPS:
                    mk.append((day, t_p, t_n, False, 0.0, 0.0))
                    continue
                filled_mk += 1
                n = sim["filled"]
                c_avg = 1.0 - sim["cost"] / n
                fav_won = result == sim["fav"]
                fee = maker_fee(fees.get(snaps[0]["series"]), n, 1 - c_avg)
                pnl = (n * c_avg if fav_won else -sim["cost"]) - fee
                fills.append((day, pnl, n, 0.0 if fav_won else n, n * c_avg, 0 if fav_won else 1))
                mk.append((day, t_p, t_n, True, pnl, n))
                hold_h = max(0.0, (close - sim["first"][0]) / 3600)
                capital += sim["cost"] * hold_h
            n_ct = sum(f[2] for f in fills)
            lost_ct = sum(f[3] for f in fills)
            implied = sum(f[4] for f in fills)
            pnl = sum(f[1] for f in fills)
            ev, lo, hi = boot([(f[0], f[1], f[2]) for f in fills])
            # Multiple-testing correction: the sports test reads four cells (all, 3-12h 3-5c,
            # 3-12h 6-10c, 12-24h), so Bonferroni puts each at alpha 0.05 / 4.
            _, alo, ahi = boot([(f[0], f[1], f[2]) for f in fills], alpha=0.05 / ADJ_CELLS)
            tev, tlo, thi = boot(tape)
            t_ct = sum(x[2] for x in tape)
            log(f"{cname}")
            log(f"   markets joined {joined}, filled {filled_mk} "
                f"({(filled_mk / joined * 100) if joined else 0:.0f}%), unresolved skipped {unresolved}")
            if n_ct:
                ci = f"[{lo * 100:+.2f}, {hi * 100:+.2f}]" if lo is not None else "[n/a]"
                log(f"   OUR FILLS: {n_ct:.0f} ct, P&L ${pnl:+.2f}, {ev * 100:+.2f}c/ct {ci}, "
                    f"lost {lost_ct:.0f} ct on {sum(f[5] for f in fills)} markets vs {implied:.1f} implied, "
                    f"ratio {(lost_ct / implied) if implied else float('nan'):.2f}")
                if alo is not None:
                    log(f"   adjusted for {ADJ_CELLS} cells tried ({100 - 5 / ADJ_CELLS:.2f}%): "
                        f"[{alo * 100:+.2f}, {ahi * 100:+.2f}]")
                if span_days > 0:
                    log(f"   per day: ${pnl / span_days:+.2f} at lot {LOT}, "
                        f"{n_ct / span_days:.0f} ct/day, avg capital locked ${capital / (span_days * 24):.2f}")
            if fills:
                for line in gap_lines(mk):
                    log(line)
            if fills:
                ds = sorted({f[0] for f in fills})
                cut = ds[len(ds) // 2] if len(ds) > 1 else None
                if cut:
                    h1 = [f for f in fills if f[0] < cut]
                    h2 = [f for f in fills if f[0] >= cut]
                    def ev_of(xs):
                        n = sum(x[2] for x in xs)
                        return (sum(x[1] for x in xs) / n * 100) if n else float("nan")
                    log(f"   halves by close day (split {cut}): {ev_of(h1):+.2f}c on {sum(x[5] for x in h1)} "
                        f"lost markets, then {ev_of(h2):+.2f}c on {sum(x[5] for x in h2)}; days {len(ds)}")
            if t_ct:
                ci = f"[{tlo * 100:+.2f}, {thi * 100:+.2f}]" if tlo is not None else "[n/a]"
                log(f"   TAPE (all makers, same markets): {t_ct:.0f} ct, {tev * 100:+.2f}c/ct {ci}")
            log("")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--snaps", required=True)
    ap.add_argument("--db", default="fill_score.db")
    ap.add_argument("--budget-min", type=float, default=50)
    ap.add_argument("--report", action="store_true", help="score from what is already read")
    a = ap.parse_args()
    by_ticker, n_files = load_snaps(a.snaps)
    if not by_ticker:
        print("no snapshots found")
        return 1
    db = init_db(a.db)
    if not a.report:
        read_tape(db, by_ticker, a.budget_min * 60, log=lambda s: print(s, flush=True))
    score(by_ticker, db, n_files, log=lambda s: print(s, flush=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
