"""H2: does the S&P 500's first hour predict where it closes, better than Kalshi's price at 10:30 ET?

Kalshi KXINX (S&P 500 daily range, settles on the official close, fee_type quadratic,
fee_multiplier 1) against Yahoo's public ^GSPC 60-minute bars. Places nothing, reads no account.

  1  descriptive: realised P(close > the 10:30 price) by first-hour direction and position in
     the opening range, against the market's own implied probability at 10:30;
  2  model trade: a rest-of-day distribution scaled by the opening range, with (M1) and without
     (M0, the control) a first-hour drift term, fitted on one embargoed half and traded on the
     other at the ask with the taker fee; both folds;
  3  breakout: at the first later hourly close outside the opening range, buy the brackets
     beyond it, against the market's implied probability.

Zero lookahead: the 9:30 bar's high, low and close are known at 10:30; a Kalshi candle is used
only once its period has ended, and a quote older than MAX_AGE seconds counts as missing.

    python spx_orb.py [--max-days 9999]
"""
import argparse, json, math, os, sqlite3, statistics, sys, time
from statistics import NormalDist

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import common as cm  # noqa: E402
import net  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
DB = os.path.join(HERE, "cache", "spx.db")
MON = ["JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"]
BAND = 0.03          # brackets within 3% of the 10:30 price are fetched
MAX_AGE = 1800
EDGE = 0.03          # model probability must beat the price paid plus fee by 3c
LOT = 10
N = NormalDist()


def db():
    os.makedirs(os.path.dirname(DB), exist_ok=True)
    c = sqlite3.connect(DB)
    c.executescript("""
    CREATE TABLE IF NOT EXISTS ev(event TEXT PRIMARY KEY, src TEXT, js TEXT);
    CREATE TABLE IF NOT EXISTS cand(ticker TEXT PRIMARY KEY, js TEXT);
    """)
    return c


def bars():
    d, e = net.get("yahoo", "/v8/finance/chart/^GSPC", {"interval": "60m", "range": "730d"})
    if d is None:
        d, e = net.get("yahoo2", "/v8/finance/chart/^GSPC", {"interval": "60m", "range": "730d"})
    r = d["chart"]["result"][0]
    q = r["indicators"]["quote"][0]
    days = {}
    for i, t in enumerate(r["timestamp"]):
        o, h, l, cl = q["open"][i], q["high"][i], q["low"][i], q["close"][i]
        if None in (o, h, l, cl):
            continue
        dt = cm.et(t)
        days.setdefault(dt.strftime("%Y-%m-%d"), []).append((t, dt.hour * 60 + dt.minute, o, h, l, cl))
    out = {}
    for day, bs in days.items():
        bs.sort()
        if bs[0][1] != 570:            # first bar must start 09:30 ET
            continue
        out[day] = bs
    return out


def interval(m):
    st, f, cap = m.get("strike_type"), m.get("floor_strike"), m.get("cap_strike")
    if st == "between" and f is not None and cap is not None:
        return float(f), float(cap) + 1e-4
    if st in ("less", "less_or_equal") and cap is not None:
        return -math.inf, float(cap)
    if st in ("greater", "greater_or_equal") and f is not None:
        return float(f), math.inf
    return None


def load_event(c, ev):
    r = c.execute("SELECT src, js FROM ev WHERE event=?", (ev,)).fetchone()
    if r:
        return r[0], json.loads(r[1])
    for src, path in (("live", "/markets"), ("hist", "/historical/markets")):
        ms, err = net.pages(path, "markets", {"event_ticker": ev, "limit": 1000})
        ms = [m for m in ms if m.get("event_ticker") == ev and m.get("result") in ("yes", "no")]
        if ms:
            keep = [{k: m.get(k) for k in ("ticker", "floor_strike", "cap_strike", "strike_type", "result",
                                           "expiration_value", "close_time")} for m in ms]
            c.execute("INSERT OR REPLACE INTO ev VALUES(?,?,?)", (ev, src, json.dumps(keep))); c.commit()
            return src, keep
    c.execute("INSERT OR REPLACE INTO ev VALUES(?,?,?)", (ev, "none", "[]")); c.commit()
    return "none", []


def load_candles(c, src, ticker, lo, hi):
    r = c.execute("SELECT js FROM cand WHERE ticker=?", (ticker,)).fetchone()
    if r:
        return json.loads(r[0])
    paths = [f"/series/KXINX/markets/{ticker}/candlesticks", f"/historical/markets/{ticker}/candlesticks"]
    if src == "hist":
        paths.reverse()
    for p in paths:
        d, e = net.get("kalshi", p, {"start_ts": int(lo), "end_ts": int(hi), "period_interval": 1})
        if d is not None:
            cs = [[x.get("end_period_ts"), cm.candle_close(x, "yes_bid"), cm.candle_close(x, "yes_ask")]
                  for x in d.get("candlesticks") or []]
            c.execute("INSERT OR REPLACE INTO cand VALUES(?,?)", (ticker, json.dumps(cs)))
            return cs
    return None


def quote(cs, mark):
    """(bid, ask, age) of the last candle ending at or before mark; empty sides -> None."""
    ok = [x for x in cs or [] if x[0] is not None and x[0] <= mark]
    if not ok:
        return None
    x = max(ok, key=lambda x: x[0])
    if mark - x[0] > MAX_AGE:
        return None
    bid = x[1] if x[1] is not None and 0 < x[1] < 1 else None
    ask = x[2] if x[2] is not None and 0 < x[2] < 1 else None
    return bid, ask, mark - x[0]


def implied_dist(mk, mark):
    """Normalised market probability per fetched bracket at mark, from mids; None if the book is too thin."""
    q = {}
    for m in mk:
        z = quote(m["cs"], mark)
        if z is None:
            continue
        bid, ask, _ = z
        if bid is not None and ask is not None:
            q[m["ticker"]] = (bid + ask) / 2
        elif ask is not None:
            q[m["ticker"]] = ask / 2
    s = sum(q.values())
    if not (0.6 <= s <= 1.4):
        return None
    return {k: v / s for k, v in q.items()}


def p_above(mk, q, level):
    tot = 0.0
    for m in mk:
        if m["ticker"] not in q:
            continue
        lo, hi = m["iv"]
        if lo >= level:
            tot += q[m["ticker"]]
        elif hi > level and math.isfinite(lo) and math.isfinite(hi):
            tot += q[m["ticker"]] * (hi - level) / (hi - lo)
    return tot


def build(c, max_days):
    bs = bars()
    print(f"yahoo ^GSPC: {len(bs)} trading days with a 09:30 first bar, {min(bs)} to {max(bs)}", flush=True)
    days, miss = [], 0
    for day in sorted(bs)[-max_days:]:
        y, mo, dd = day.split("-")
        ev = f"KXINX-{y[2:]}{MON[int(mo)-1]}{dd}H1600"
        src, ms = load_event(c, ev)
        if not ms:
            miss += 1
            continue
        b0 = bs[day][0]
        O, H, L, C = b0[2], b0[3], b0[4], b0[5]
        mark = b0[0] + 3600
        xs = [m.get("expiration_value") for m in ms if m.get("expiration_value")]
        if not xs:
            continue
        X = float(xs[0])
        mk = []
        for m in ms:
            iv = interval(m)
            if iv is None:
                continue
            if iv[1] < C * (1 - BAND) or iv[0] > C * (1 + BAND):
                continue
            cs = load_candles(c, src, m["ticker"], int(mark - 3600), int(b0[0] + 6.5 * 3600))
            if cs is None:
                continue
            mk.append({"ticker": m["ticker"], "iv": iv, "yes": m["result"] == "yes", "cs": cs})
        c.commit()
        later = [(b[0] + 3600, b[5]) for b in bs[day][1:] if b[0] + 3600 <= b0[0] + 6.5 * 3600 - 60]
        days.append({"day": day, "O": O, "H": H, "L": L, "C": C, "X": X, "mark": mark, "mk": mk, "later": later})
        if len(days) % 50 == 0:
            print(f"  {len(days)} days built", flush=True)
    print(f"{len(days)} days with a settled KXINX H1600 event; {miss} trading days had none", flush=True)
    return days


def boot_mean(xs, n=4000):
    return cm.boot_ci([[x] for x in xs], lambda g: sum(v[0] for v in g) / len(g), n)


def descriptive(days):
    print("\n== 1. Does the first hour say where the close is, beyond what the 10:30 price already says? ==")
    rows, bad, ages = [], 0, []
    for d in days:
        q = implied_dist(d["mk"], d["mark"])
        if q is None:
            bad += 1
            continue
        for m in d["mk"]:
            z = quote(m["cs"], d["mark"])
            if z:
                ages.append(z[2])
        w = math.log(d["H"] / d["L"])
        pos = (d["C"] - d["L"]) / (d["H"] - d["L"]) if d["H"] > d["L"] else 0.5
        rows.append({"day": d["day"], "dir": 1 if d["C"] > d["O"] else -1, "pos": pos, "w": w,
                     "r1": math.log(d["C"] / d["O"]), "r2": math.log(d["X"] / d["C"]),
                     "up": 1.0 if d["X"] > d["C"] else 0.0, "imp": p_above(d["mk"], q, d["C"])})
    print(f"{len(rows)} days with a readable book at 10:30 ({bad} too thin); quote age median {statistics.median(ages) if ages else 0:.0f}s")
    if len(rows) < 30:
        return rows
    def line(label, g):
        if not g:
            return
        diff = [x["up"] - x["imp"] for x in g]
        lo, hi = boot_mean(diff)
        print(f"  {label:28s} n {len(g):4d}  realised {sum(x['up'] for x in g)/len(g):.3f}  market {sum(x['imp'] for x in g)/len(g):.3f}"
              f"  diff {sum(diff)/len(diff):+.3f} [{lo:+.3f}, {hi:+.3f}]")
    line("all", rows)
    line("first hour up", [x for x in rows if x["dir"] > 0])
    line("first hour down", [x for x in rows if x["dir"] < 0])
    for a, b, lab in ((0, 1/3, "10:30 price in bottom third"), (1/3, 2/3, "middle third"), (2/3, 1.01, "top third")):
        line(lab, [x for x in rows if a <= x["pos"] < b])
    ws = sorted(x["w"] for x in rows)
    t1, t2 = ws[len(ws)//3], ws[2*len(ws)//3]
    line("narrow opening range", [x for x in rows if x["w"] < t1])
    line("wide opening range", [x for x in rows if x["w"] >= t2])
    r1, r2 = [x["r1"] for x in rows], [x["r2"] for x in rows]
    rho = statistics.correlation(r1, r2)
    pairs = [[(a, b)] for a, b in zip(r1, r2)]
    lo, hi = cm.boot_ci(pairs, lambda g: statistics.correlation([p[0][0] for p in g], [p[0][1] for p in g]))
    print(f"  corr(first-hour return, 10:30-to-close return) {rho:+.3f} [{lo:+.3f}, {hi:+.3f}]")
    return rows


def fit(train, drift):
    if drift:
        # OLS r2 = b1 * r1 + b2 * (pos - 0.5) * w, no intercept
        X = [(x["r1"], (x["pos"] - 0.5) * x["w"]) for x in train]
        y = [x["r2"] for x in train]
        a11 = sum(u * u for u, _ in X); a12 = sum(u * v for u, v in X); a22 = sum(v * v for _, v in X)
        c1 = sum(u * t for (u, _), t in zip(X, y)); c2 = sum(v * t for (_, v), t in zip(X, y))
        det = a11 * a22 - a12 * a12
        b1, b2 = (c1 * a22 - c2 * a12) / det, (a11 * c2 - a12 * c1) / det
    else:
        b1 = b2 = 0.0
    res = [x["r2"] - b1 * x["r1"] - b2 * (x["pos"] - 0.5) * x["w"] for x in train]
    a = math.sqrt(sum(r * r for r in res) / sum(x["w"] ** 2 for x in train))
    return b1, b2, a


def trade(d, x, params):
    b1, b2, a = params
    mu = b1 * x["r1"] + b2 * (x["pos"] - 0.5) * x["w"]
    s = a * x["w"]
    out = []
    for m in d["mk"]:
        z = quote(m["cs"], d["mark"])
        if z is None:
            continue
        bid, ask, _ = z
        lo, hi = m["iv"]
        cdf = lambda v: 0.0 if v == -math.inf else (1.0 if v == math.inf else N.cdf((math.log(v / d["C"]) - mu) / s))
        p = cdf(hi) - cdf(lo)
        if ask is not None and p - ask - cm.taker_fee(LOT, ask) / LOT >= EDGE:
            out.append((ask, m["yes"], cm.taker_fee(LOT, ask)))
        if bid is not None and (1 - p) - (1 - bid) - cm.taker_fee(LOT, 1 - bid) / LOT >= EDGE:
            out.append((round(1 - bid, 4), not m["yes"], cm.taker_fee(LOT, 1 - bid)))
    return out


def logscore(d, x, params, q):
    b1, b2, a = params
    mu = b1 * x["r1"] + b2 * (x["pos"] - 0.5) * x["w"]; s = a * x["w"]
    for m in d["mk"]:
        if m["yes"]:
            lo, hi = m["iv"]
            cdf = lambda v: 0.0 if v == -math.inf else (1.0 if v == math.inf else N.cdf((math.log(v / d["C"]) - mu) / s))
            pm = max(1e-4, cdf(hi) - cdf(lo))
            qm = max(1e-4, q.get(m["ticker"], 0.0))
            return math.log(pm) - math.log(qm)
    return None


def model_test(days, rows):
    print("\n== 2. Trade the model at the ask, taker fee, lot 10, two embargoed folds ==")
    by = {d["day"]: d for d in days}
    rows = [x for x in rows if x["w"] > 0]
    h1, h2 = cm.halves([x["day"] for x in rows])
    res = {}
    for name, drift in (("M0 range-scaled vol, no drift (control)", False), ("M1 + first-hour drift", True)):
        per_day, ls = {}, []
        for tr, te in ((h1, h2), (h2, h1)):
            prm = fit([x for x in rows if x["day"] in tr], drift)
            print(f"  {name[:2]} fit on {len(tr)} days: b1 {prm[0]:+.3f} b2 {prm[1]:+.3f} a {prm[2]:.3f}")
            for x in rows:
                if x["day"] not in te:
                    continue
                d = by[x["day"]]
                t = trade(d, x, prm)
                per_day[x["day"]] = t
                q = implied_dist(d["mk"], d["mark"])
                if q:
                    v = logscore(d, x, prm, q)
                    if v is not None:
                        ls.append(v)
        res[name] = per_day
        tr_all = [t for v in per_day.values() for t in v]
        ct = LOT * len(tr_all)
        pnl = sum(LOT * cm.pnl_ct(p, w) - f for p, w, f in tr_all)
        lost = sum(1 for p, w, f in tr_all if not w)
        imp = sum(1 - p for p, w, f in tr_all)
        cl = [[sum(LOT * cm.pnl_ct(p, w) - f for p, w, f in v)] for v in per_day.values()]
        lo, hi = cm.boot_ci(cl, lambda g: sum(x[0] for x in g) / len(g))
        cpc = 100 * pnl / ct if ct else float("nan")
        lsl, lsh = boot_mean(ls) if ls else (float("nan"), float("nan"))
        print(f"  {name}: {len(tr_all)} orders on {sum(1 for v in per_day.values() if v)} of {len(per_day)} days, "
              f"{cpc:+.2f}c/contract, ${pnl/len(per_day):+.2f}/day [{lo:+.2f}, {hi:+.2f}], lost {lost} of {len(tr_all)} (implied {imp:.1f})")
        print(f"     log score vs the market on the realised bracket: {sum(ls)/max(1,len(ls)):+.3f} [{lsl:+.3f}, {lsh:+.3f}] (positive = model better)")
        daily = [cl_[0] for cl_ in cl]
        from hour_vol import dsr
        z = dsr(daily, 93)
        print(f"     DSR (N=93): {None if z is None else round(z, 3)}")
    a, b = res["M0 range-scaled vol, no drift (control)"], res["M1 + first-hour drift"]
    dd = [[sum(LOT * cm.pnl_ct(p, w) - f for p, w, f in b.get(k, [])) - sum(LOT * cm.pnl_ct(p, w) - f for p, w, f in a.get(k, []))] for k in a]
    lo, hi = cm.boot_ci(dd, lambda g: sum(x[0] for x in g) / len(g))
    print(f"  M1 - M0 (what the first hour adds): ${sum(x[0] for x in dd)/len(dd):+.2f}/day [{lo:+.2f}, {hi:+.2f}]")


def breakout(days):
    print("\n== 3. Opening-range breakout: first later hourly close outside the range, buy the brackets beyond it ==")
    rows = []
    for d in days:
        for mark, px in d["later"]:
            if px > d["H"] or px < d["L"]:
                up = px > d["H"]
                lvl = d["H"] if up else d["L"]
                q = implied_dist(d["mk"], mark)
                if q is None:
                    break
                imp = p_above(d["mk"], q, lvl) if up else 1 - p_above(d["mk"], q, lvl)
                hit = 1.0 if ((d["X"] >= lvl) if up else (d["X"] <= lvl)) else 0.0
                legs, cost, fee, pay = 0, 0.0, 0.0, 0.0
                for m in d["mk"]:
                    lo, hi = m["iv"]
                    if (up and lo >= lvl) or ((not up) and hi <= lvl):
                        z = quote(m["cs"], mark)
                        if z is None or z[1] is None:
                            continue
                        legs += 1; cost += z[1]; fee += cm.taker_fee(LOT, z[1]) / LOT
                        pay += 1.0 if m["yes"] else 0.0
                rows.append({"day": d["day"], "up": up, "imp": imp, "hit": hit, "legs": legs,
                             "pnl": (pay - cost - fee) if legs else None, "cost": cost})
                break
    print(f"{len(rows)} breakout days of {len(days)}")
    if len(rows) < 20:
        return
    for lab, g in (("all", rows), ("upside", [r for r in rows if r["up"]]), ("downside", [r for r in rows if not r["up"]])):
        if not g:
            continue
        diff = [r["hit"] - r["imp"] for r in g]
        lo, hi = boot_mean(diff)
        print(f"  {lab:9s} n {len(g):4d} close beyond the range {sum(r['hit'] for r in g)/len(g):.3f}  market {sum(r['imp'] for r in g)/len(g):.3f}"
              f"  diff {sum(diff)/len(diff):+.3f} [{lo:+.3f}, {hi:+.3f}]")
    tr = [r for r in rows if r["pnl"] is not None]
    if tr:
        lo, hi = boot_mean([r["pnl"] for r in tr])
        h1, h2 = cm.halves([r["day"] for r in tr])
        hh = [sum(r["pnl"] for r in tr if r["day"] in hs) / max(1, sum(1 for r in tr if r["day"] in hs)) for hs in (h1, h2)]
        print(f"  buying every bracket beyond the range at the ask, per $1 of payout: {sum(r['pnl'] for r in tr)/len(tr):+.4f} "
              f"[{lo:+.4f}, {hi:+.4f}] on {len(tr)} days (mean cost {sum(r['cost'] for r in tr)/len(tr):.3f}); halves {hh[0]:+.4f} / {hh[1]:+.4f}")


def main(argv):
    ap = argparse.ArgumentParser()
    ap.add_argument("--max-days", type=int, default=9999)
    a = ap.parse_args(argv)
    c = db()
    days = build(c, a.max_days)
    # sanity: the market's own result agrees with the expiration value it published
    bad = sum(1 for d in days for m in d["mk"] if m["yes"] != (m["iv"][0] <= d["X"] < m["iv"][1]))
    print(f"result vs expiration_value disagreements: {bad} of {sum(len(d['mk']) for d in days)} brackets")
    rows = descriptive(days)
    if len(rows) >= 30:
        model_test(days, rows)
    breakout(days)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
