"""H1: does an hour-of-day volatility profile improve the KXBTCD deep-ITM ladder?

Public prices only (Coinbase BTC-USD 1-minute candles, Kalshi public market data and
candlesticks). Places nothing, reads no account. Three parts:

  A  realised BTC vol by ET hour and 5-minute bucket (8:30 data, 9:30 stock open), with
     a split-half stability check;
  B  forecast test: does a seasonal rescale of the ladder's trailing 15-minute vol forecast
     the vol to the top of the hour better than the trailing figure alone, and does it fix
     the tail calibration the fair_min gate depends on;
  C  population replay of the live ladder on settled KXBTCD hours under the flat gate (live)
     against hour-conditioned variants, Delta $/day with CIs clustered by event-hour and day.

Zero lookahead: a Coinbase close is used only once its bucket has ENDED (key + 60 <= mark);
a Kalshi candle only once its period has ended (end_period_ts <= mark); the seasonal profile
is fitted only on minutes BEFORE the replay window, with a one-day embargo.

    python hour_vol.py [--days 58] [--prior 300] [--max-hours 99999] [--leads 2700,1800,900,420]
"""
import argparse, json, math, os, sqlite3, statistics, sys, time
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import common as cm  # noqa: E402
import net  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
DB = os.path.join(HERE, "cache", "hv.db")
MON = ["JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"]

# The live book (LiveSettings.kt / CLAUDE.md, 2026-11-29)
LOT, MAX_OPEN, PER_SIDE = 7, 8, 4
BAND_LO, BAND_HI, FAIR_MIN = 0.90, 0.96, 0.97
TTC_MIN, TTC_MAX = 300, 3000
SKIP = {3, 10, 21, 23}
WIN = 2000          # strikes within $2000 of spot are fetched; checked against the band below
N_TRIALS = 93       # 91 in research/screen/trials.csv + H1 + H2


def db():
    os.makedirs(os.path.dirname(DB), exist_ok=True)
    c = sqlite3.connect(DB)
    c.executescript("""
    CREATE TABLE IF NOT EXISTS cb(ts INTEGER PRIMARY KEY, close REAL);
    CREATE TABLE IF NOT EXISTS cb_done(start INTEGER PRIMARY KEY);
    CREATE TABLE IF NOT EXISTS ev(event TEXT PRIMARY KEY, src TEXT, n INTEGER, js TEXT);
    CREATE TABLE IF NOT EXISTS cand(ticker TEXT PRIMARY KEY, js TEXT);
    """)
    return c


# ---------------- Coinbase ----------------

def fetch_coinbase(c, lo, hi):
    span = 299 * 60
    t = lo - lo % span
    todo = []
    while t < hi:
        if not c.execute("SELECT 1 FROM cb_done WHERE start=?", (t,)).fetchone():
            todo.append(t)
        t += span
    print(f"coinbase: {len(todo)} chunks to fetch", flush=True)
    for i, t in enumerate(todo):
        d, e = net.get("coinbase", "/products/BTC-USD/candles", {"granularity": 60, "start": t, "end": t + span})
        if d is None:
            print("  coinbase miss", t, e, flush=True)
            continue
        c.executemany("INSERT OR REPLACE INTO cb VALUES(?,?)", [(int(r[0]), float(r[4])) for r in d])
        if t + span < time.time() - 600:
            c.execute("INSERT OR REPLACE INTO cb_done VALUES(?)", (t,))
        if i % 200 == 0:
            c.commit(); print(f"  {i}/{len(todo)}", flush=True)
    c.commit()


def load_cb(c):
    rows = c.execute("SELECT ts, close FROM cb ORDER BY ts").fetchall()
    return [r[0] for r in rows], [r[1] for r in rows]


# ---------------- Part A ----------------

def part_a(keys, closes, lo, hi):
    print("\n== A. Realised BTC vol by ET hour (1-minute log returns, %/hour) ==")
    mid = (lo + hi) // 2
    acc = {}
    for i in range(1, len(keys)):
        if keys[i] - keys[i - 1] != 60 or not (lo <= keys[i] < hi):
            continue
        r = math.log(closes[i] / closes[i - 1])
        d = cm.et(keys[i])
        wk = 1 if d.weekday() >= 5 else 0
        half = 0 if keys[i] < mid else 1
        for k in ((wk, d.hour, half), (wk, d.hour, 2), ("b", wk, (d.hour * 60 + d.minute) // 5)):
            s = acc.setdefault(k, [0.0, 0]); s[0] += r * r; s[1] += 1
    hv = lambda k: math.sqrt(60 * acc[k][0] / acc[k][1]) * 100 if k in acc and acc[k][1] else float("nan")
    print(f"window {cm.et_day(lo)} to {cm.et_day(hi)}; minutes {sum(v[1] for k, v in acc.items() if len(k) == 3 and k[2] == 2):,}")
    print("ET hour | weekday all  H1    H2  | weekend all")
    for h in range(24):
        print(f"  {h:02d}    |  {hv((0,h,2)):.3f}  {hv((0,h,0)):.3f} {hv((0,h,1)):.3f} |  {hv((1,h,2)):.3f}")
    a = [hv((0, h, 0)) for h in range(24)]; b = [hv((0, h, 1)) for h in range(24)]
    print(f"split-half stability of the weekday profile: corr {statistics.correlation(a, b):.2f}")
    med = statistics.median(hv(("b", 0, j)) for j in range(288) if ("b", 0, j) in acc)
    print(f"weekday 5-minute buckets against the median bucket ({med:.3f}%/h):")
    for hhmm in ("08:20", "08:25", "08:30", "08:35", "08:40", "09:25", "09:30", "09:35", "09:40", "09:45", "10:00", "14:00", "16:00"):
        h, m = map(int, hhmm.split(":")); j = (h * 60 + m) // 5
        print(f"  {hhmm}  {hv(('b',0,j)):.3f}  x{hv(('b',0,j))/med:.2f}")


# ---------------- Part B ----------------

def part_b(keys, closes, profile, lo, hi):
    print("\n== B. Forecasting vol to the top of the hour: trailing 15-min (live) vs seasonal rescale ==")
    import bisect
    idx = {k: i for i, k in enumerate(keys)}
    Z = 1.880794            # Phi^-1(0.97): a strike exactly at fair_min
    rows = []               # (day, close_hour, qlike0, qlike1, lnratio0, lnratio1, tail0, tail1)
    t = lo - lo % 600
    while t < hi:
        close = t - t % 3600 + 3600
        ttc = close - t
        if TTC_MIN <= ttc <= TTC_MAX:
            kk, cc = cm.known_closes(closes, keys, t, 16)
            s0 = cm.candle_sigma(kk, cc)
            i0, i1 = idx.get(t - 60), idx.get(close - 60)
            if s0 and i0 is not None and i1 is not None and i1 - i0 == (close - t) // 60:
                rv = sum(math.log(closes[j + 1] / closes[j]) ** 2 for j in range(i0, i1))
                s1 = cm.hour_sigma(profile, s0, t, close)
                if rv > 0 and s1:
                    f0, f1 = s0 * s0 * ttc, s1 * s1 * ttc
                    move = math.log(closes[i1] / closes[i0])
                    q = lambda f: rv / f - math.log(rv / f) - 1
                    rows.append((cm.et_day(t), cm.et(close).hour, q(f0), q(f1), math.log(rv / f0), math.log(rv / f1),
                                 (move / math.sqrt(f0) < -Z) + (move / math.sqrt(f0) > Z),
                                 (move / math.sqrt(f1) < -Z) + (move / math.sqrt(f1) > Z)))
        t += 600
    print(f"{len(rows):,} forecasts on a 10-minute grid, {len(set(r[0] for r in rows))} days, out of sample")
    days = {}
    for r in rows:
        days.setdefault(r[0], []).append(r)
    cl = list(days.values())
    dq = lambda g: sum(x[3] - x[2] for d in g for x in d) / sum(len(d) for d in g)
    lo_, hi_ = cm.boot_ci(cl, dq)
    print(f"QLIKE trailing {sum(r[2] for r in rows)/len(rows):.4f}  seasonal {sum(r[3] for r in rows)/len(rows):.4f}"
          f"  diff (seasonal - trailing) {dq(cl):+.4f} [{lo_:+.4f}, {hi_:+.4f}] (negative = seasonal better; day-clustered)")
    print("tail exceedance |move| > 1.88 sd (a strike at fair_min; 6.0% two-sided if the model is calibrated):")
    print("close ET | n    | trailing | seasonal | mean ln(RV/F) trailing  seasonal")
    for h in range(24):
        g = [r for r in rows if r[1] == h]
        if g:
            print(f"   {h:02d}    | {len(g):4d} |  {100*sum(r[6] for r in g)/len(g):5.1f}%  |  {100*sum(r[7] for r in g)/len(g):5.1f}%  |"
                  f"   {sum(r[4] for r in g)/len(g):+.2f}   {sum(r[5] for r in g)/len(g):+.2f}")
    print(f"   all    | {len(rows)} |  {100*sum(r[6] for r in rows)/len(rows):5.1f}%  |  {100*sum(r[7] for r in rows)/len(rows):5.1f}%")


# ---------------- Part C: Kalshi ----------------

def event_tickers(lo, hi):
    """Every hourly KXBTCD event ticker in [lo, hi): the ticker names the ET close hour."""
    out, t = [], lo - lo % 3600 + 3600
    while t < hi:
        d = cm.et(t)
        out.append((f"KXBTCD-{d:%y}{MON[d.month-1]}{d:%d}{d:%H}", t))
        t += 3600
    return out


def load_event(c, ev):
    r = c.execute("SELECT src, js FROM ev WHERE event=?", (ev,)).fetchone()
    if r:
        return r[0], json.loads(r[1])
    for src, path in (("live", "/markets"), ("hist", "/historical/markets")):
        ms, err = net.pages(path, "markets", {"event_ticker": ev, "limit": 1000})
        ms = [m for m in ms if m.get("event_ticker") == ev and m.get("result") in ("yes", "no")]
        if ms:
            keep = [{k: m.get(k) for k in ("ticker", "floor_strike", "result", "close_time", "strike_type")} for m in ms]
            c.execute("INSERT OR REPLACE INTO ev VALUES(?,?,?,?)", (ev, src, len(keep), json.dumps(keep)))
            c.commit()
            return src, keep
    c.execute("INSERT OR REPLACE INTO ev VALUES(?,?,?,?)", (ev, "none", 0, "[]")); c.commit()
    return "none", []


def load_candles(c, src, ticker, close_ts):
    r = c.execute("SELECT js FROM cand WHERE ticker=?", (ticker,)).fetchone()
    if r:
        return json.loads(r[0])
    q = {"start_ts": close_ts - TTC_MAX - 900, "end_ts": close_ts - TTC_MIN, "period_interval": 1}
    paths = [f"/series/KXBTCD/markets/{ticker}/candlesticks", f"/historical/markets/{ticker}/candlesticks"]
    if src == "hist":
        paths.reverse()
    for p in paths:
        d, e = net.get("kalshi", p, q)
        if d is not None:
            cs = [[x.get("end_period_ts"), cm.candle_close(x, "yes_bid"), cm.candle_close(x, "yes_ask")]
                  for x in d.get("candlesticks") or []]
            c.execute("INSERT OR REPLACE INTO cand VALUES(?,?)", (ticker, json.dumps(cs)))
            return cs
    return None


def rest(cs, mark, side):
    ok = [x for x in cs if x[0] is not None and x[0] <= mark]
    if not ok:
        return None
    x = max(ok, key=lambda x: x[0])
    if side == "yes":
        return x[1] if x[1] is not None and 0 < x[1] < 1 else None
    return round(1 - x[2], 4) if x[2] is not None and 0 < x[2] < 1 else None


POLICIES = ["live", "hour_gate", "no_gate", "season_skip", "quiet_more_slots", "quiet_lower_band", "unskip_hour_gate", "unskip_live"]
DIAG = {"unskip_live"}   # diagnostic only: not a candidate, not counted as a cell


def choose(policy, cands, factor, f_q90, f_med, close_h):
    """cands: dicts with entry, fair0, fair1, side, ticker. Returns the selected list."""
    skip = close_h in SKIP
    gate, mo, ps, blo = "fair0", MAX_OPEN, PER_SIDE, BAND_LO
    if policy == "hour_gate":
        gate = "fair1"
    elif policy == "no_gate":
        gate = None
    elif policy == "season_skip":
        skip = factor is not None and factor >= f_q90
    elif policy == "quiet_more_slots" and factor is not None and factor <= f_med:
        mo, ps = 12, 6
    elif policy == "quiet_lower_band" and factor is not None and factor <= f_med:
        blo = 0.85
    elif policy == "unskip_hour_gate":
        skip, gate = False, "fair1"
    elif policy == "unskip_live":
        skip = False
    if skip:
        return []
    ok = [x for x in cands if blo - 1e-9 <= x["entry"] <= BAND_HI + 1e-9 and (gate is None or (x[gate] or 0) >= FAIR_MIN)]
    return cm.select(ok, mo, ps)


def part_c(c, keys, closes, profile, lo, hi, leads, max_hours, f_q90, f_med, med_var):
    print("\n== C. Ladder replay on settled KXBTCD hours (population: every quoted bid fills) ==")
    evs = event_tickers(lo, hi)
    print(f"{len(evs)} hourly events in the window", flush=True)
    res = {}            # (ev) -> {policy: [ (pnl$, lost_ct, implied_ct, ct) per lead ]}
    meta, far, n_done, miss = {}, 0.0, 0, {}
    for ev, close in evs:
        if n_done >= max_hours:
            break
        src, ms = load_event(c, ev)
        if not ms:
            miss[cm.et(close).hour] = miss.get(cm.et(close).hour, 0) + 1
            continue
        kk, cc = cm.known_closes(closes, keys, close - TTC_MAX, 1)
        if not cc:
            continue
        s_ref = cc[-1]
        near = [m for m in ms if m.get("floor_strike") and m.get("strike_type") in ("greater", "greater_or_equal", None)
                and abs(m["floor_strike"] - s_ref) <= WIN]
        cs_by = {}
        for m in near:
            cs = load_candles(c, src, m["ticker"], close)
            if cs is not None:
                cs_by[m["ticker"]] = cs
        c.commit()
        n_done += 1
        close_h = cm.et(close).hour
        per = {p: [] for p in POLICIES}
        for L in leads:
            mark = close - L
            kk, cc = cm.known_closes(closes, keys, mark, 16)
            if len(cc) < 16:
                continue
            spot = cc[-1]
            s0 = cm.candle_sigma(kk, cc)
            s1 = cm.hour_sigma(profile, s0, mark, close)
            fac = cm.season_factor(profile, mark, close, med_var)
            cands = []
            for m in near:
                cs = cs_by.get(m["ticker"])
                if not cs:
                    continue
                k = m["floor_strike"]
                fy0, fy1 = cm.fair_yes(spot, k, s0, L), cm.fair_yes(spot, k, s1, L)
                for side in ("yes", "no"):
                    p = rest(cs, mark, side)
                    if p is None or not (0.85 - 1e-9 <= p <= BAND_HI + 1e-9):
                        continue
                    f0 = None if fy0 is None else (fy0 if side == "yes" else 1 - fy0)
                    f1 = None if fy1 is None else (fy1 if side == "yes" else 1 - fy1)
                    won = (m["result"] == "yes") == (side == "yes")
                    if p >= BAND_LO:
                        far = max(far, abs(k - spot))
                    cands.append({"ticker": m["ticker"], "side": side, "entry": p, "fair0": f0, "fair1": f1, "won": won})
            for pol in POLICIES:
                sel = choose(pol, cands, fac, f_q90, f_med, close_h)
                per[pol].append((sum(LOT * cm.pnl_ct(x["entry"], x["won"]) for x in sel),
                                 sum(LOT for x in sel if not x["won"]), sum(LOT * (1 - x["entry"]) for x in sel), LOT * len(sel)))
        if per["live"]:
            res[ev] = per
            meta[ev] = (cm.et_day(close), close_h)
        if n_done % 50 == 0:
            print(f"  {n_done} hours replayed", flush=True)
    print(f"replayed {len(res)} event-hours; events not found by ET close hour: {dict(sorted(miss.items()))}")
    print(f"furthest in-band strike from spot: ${far:.0f} (fetch window ${WIN})" + ("  WINDOW CLIPS THE BAND" if far > WIN - 100 else "  ok"))
    return res, meta


def avg_over_leads(per, pol):
    xs = per[pol]
    if not xs:
        return (0.0, 0.0, 0.0, 0.0)
    return tuple(sum(x[i] for x in xs) / len(xs) for i in range(4))


def dsr(daily, n_trials):
    """Deflated Sharpe (Bailey & Lopez de Prado 2014), null variance 1/(T-1)."""
    from statistics import NormalDist
    T = len(daily)
    if T < 5:
        return None
    m = sum(daily) / T
    sd = statistics.pstdev(daily)
    if sd == 0:
        return None
    sr = m / sd
    sk = sum((x - m) ** 3 for x in daily) / T / sd ** 3
    ku = sum((x - m) ** 4 for x in daily) / T / sd ** 4
    N, g = NormalDist(), 0.5772156649015329
    v = 1.0 / (T - 1)
    sr0 = math.sqrt(v) * ((1 - g) * N.inv_cdf(1 - 1 / n_trials) + g * N.inv_cdf(1 - 1 / (n_trials * math.e)))
    den = 1 - sk * sr + (ku - 1) / 4 * sr * sr
    return N.cdf((sr - sr0) * math.sqrt(T - 1) / math.sqrt(max(den, 1e-9)))


def score(res, meta):
    print("\n== C. Results: lot 7, maker fee 0 (fee_type quadratic), averaged over the leads ==")
    evs = sorted(res)
    days = sorted(set(meta[e][0] for e in evs))
    nd = len(days)
    h1, h2 = cm.halves(days)
    base = {e: avg_over_leads(res[e], "live") for e in evs}
    print(f"{len(evs)} event-hours, {nd} days; halves {len(h1)}+{len(h2)} days with a one-day embargo")
    b = [base[e] for e in evs if meta[e][1] not in SKIP]
    lost, imp, ct = sum(x[1] for x in b), sum(x[2] for x in b), sum(x[3] for x in b)
    print(f"live replay: ${sum(x[0] for x in b)/nd:+.2f}/day, {100*sum(x[0] for x in b)/ct:+.2f}c/contract, "
          f"lost {lost:.0f} of {ct:.0f} contracts, implied {imp:.1f}, ratio {lost/imp:.2f}  (account realised 0.75)")
    print("policy            | Delta $/day vs live | 95% by event-hour | 95% by day        | H1 / H2 $/day   | lost ct  ratio  | DSR(N=93)")
    for pol in [p for p in POLICIES[1:] if p not in DIAG]:
        d = {e: avg_over_leads(res[e], pol)[0] - base[e][0] for e in evs}
        tot = sum(d.values()) / nd
        ci_h = cm.boot_ci([[d[e]] for e in evs], lambda g: sum(x[0] for x in g) * len(evs) / len(g) / nd)
        byday = {}
        for e in evs:
            byday.setdefault(meta[e][0], []).append(d[e])
        cl = list(byday.values())
        ci_d = cm.boot_ci(cl, lambda g: sum(sum(x) for x in g) / len(g))
        hh = [sum(d[e] for e in evs if meta[e][0] in hs) / max(1, len(hs)) for hs in (h1, h2)]
        q = [avg_over_leads(res[e], pol) for e in evs]
        lo_, im_ = sum(x[1] for x in q), sum(x[2] for x in q)
        daily = [sum(byday.get(dy, [0.0])) for dy in days]
        z = dsr(daily, N_TRIALS)
        print(f"{pol:17s} | {tot:+8.2f}           | [{ci_h[0]:+.2f}, {ci_h[1]:+.2f}]   | [{ci_d[0]:+.2f}, {ci_d[1]:+.2f}]   |"
              f" {hh[0]:+.2f} / {hh[1]:+.2f}  | {lo_:6.0f}  {lo_/im_ if im_ else float('nan'):.2f}  | {z if z is None else round(z, 3)}")
    print("\nper ET close hour with the skip list lifted ($/day over the whole window):")
    print("hour | hours | live gate $/day | hour gate $/day | lost ct live | lost ct hour gate")
    for h in range(24):
        es = [e for e in evs if meta[e][1] == h]
        if not es:
            continue
        f = lambda pol, i=0: sum(avg_over_leads(res[e], pol)[i] for e in es) / (nd if i == 0 else 1)
        print(f"  {h:02d} | {len(es):4d}  | {f('unskip_live'):+8.2f}        | {f('unskip_hour_gate'):+8.2f}        | "
              f"{f('unskip_live', 1):5.0f}        | {f('unskip_hour_gate', 1):5.0f}" + ("   (skipped live)" if h in SKIP else ""))


def main(argv):
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=58)
    ap.add_argument("--prior", type=int, default=300, help="days of Coinbase history before the replay window for the profile")
    ap.add_argument("--max-hours", type=int, default=99999)
    ap.add_argument("--leads", default="2700,1800,900,420")
    ap.add_argument("--skip-c", action="store_true")
    a = ap.parse_args(argv)
    now = int(time.time())
    hi = now - now % 3600 - 3600                 # last fully settled hour, roughly
    lo = hi - a.days * 86400
    plo = lo - a.prior * 86400
    c = db()
    fetch_coinbase(c, plo - 3600, hi + 600)
    keys, closes = load_cb(c)
    print(f"coinbase minutes cached: {len(keys):,}")
    part_a(keys, closes, plo, hi)
    profile = cm.fit_profile(keys, closes, plo, lo - 86400)       # one-day embargo before the replay window
    vals = sorted(profile.values())
    med_var = vals[len(vals) // 2]
    # factor distribution over the profile's own forward windows, from the fitting period only
    facs = []
    t = plo + 86400
    while t < lo - 86400:
        close = t - t % 3600 + 3600
        if TTC_MIN <= close - t <= TTC_MAX:
            f = cm.season_factor(profile, t, close, med_var)
            if f:
                facs.append(f)
        t += 1800
    facs.sort()
    f_med, f_q90 = facs[len(facs) // 2], facs[int(0.9 * len(facs))]
    print(f"\nprofile fitted {cm.et_day(plo)} to {cm.et_day(lo - 86400)}; season factor median {f_med:.2f}, p90 {f_q90:.2f}")
    part_b(keys, closes, profile, lo, hi)
    if a.skip_c:
        return 0
    leads = [int(x) for x in a.leads.split(",")]
    res, meta = part_c(c, keys, closes, profile, lo, hi, leads, a.max_hours, f_q90, f_med, med_var)
    if res:
        score(res, meta)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
