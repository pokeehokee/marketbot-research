"""B-01F: buy a KXBTCD strike-side after its bid drops 20c, forward paper test (PREREG.md).

Public prices only: Kalshi public market listings, 1-minute candlesticks and public trades,
and Coinbase BTC-USD 1-minute candles. No key, no account, nothing is placed. The rule and the
scoring are in rule.py; this file only fetches and writes.

    python drop_buy.py forward              # closes from 2026-12-06T14:00Z to two hours ago
    python drop_buy.py instrument           # the same scorer on 2026-10-27 .. 2026-12-05 closes

A missed day is not lost: candles and results stay readable, so the next run reads the gap.
"""
import argparse, csv, gzip, json, os, sqlite3, statistics, sys, time
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import net  # noqa: E402
import rule as R  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(HERE, "out")
MON = ["JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"]
WIN = 3500            # strikes within $3500 of spot at C-3000 are read (was 2500: the instrument run reached $2310); checked below
SETTLE_LAG = 2 * 3600
RETRY_NONE = 3 * 86400  # an event with no result yet is asked again for three days
INSTRUMENT = (int(datetime(2026, 10, 27, tzinfo=timezone.utc).timestamp()),
              int(datetime(2026, 12, 6, tzinfo=timezone.utc).timestamp()))


def db(mode):
    os.makedirs(os.path.join(HERE, "cache"), exist_ok=True)
    c = sqlite3.connect(os.path.join(HERE, "cache", f"{mode}.db"))
    c.executescript("""
    CREATE TABLE IF NOT EXISTS ev(event TEXT PRIMARY KEY, src TEXT, js TEXT, at INTEGER);
    CREATE TABLE IF NOT EXISTS cand(ticker TEXT PRIMARY KEY, js TEXT);
    CREATE TABLE IF NOT EXISTS tape(ticker TEXT PRIMARY KEY, js TEXT);
    CREATE TABLE IF NOT EXISTS cb(ts INTEGER PRIMARY KEY, close REAL);
    CREATE TABLE IF NOT EXISTS cb_done(start INTEGER PRIMARY KEY);
    """)
    return c


def events(lo, hi):
    out, t = [], lo - lo % 3600 + (3600 if lo % 3600 else 0)
    while t < hi:
        d = R.et(t)
        out.append((f"KXBTCD-{d:%y}{MON[d.month - 1]}{d:%d}{d:%H}", t))
        t += 3600
    return out


def load_event(c, ev, close, now):
    r = c.execute("SELECT src, js FROM ev WHERE event=?", (ev,)).fetchone()
    if r and (r[0] != "none" or close < now - RETRY_NONE):
        return r[0], json.loads(r[1])
    for src, path in (("live", "/markets"), ("hist", "/historical/markets")):
        ms, err = net.pages(path, "markets", {"event_ticker": ev, "limit": 1000})
        ms = [m for m in ms if m.get("event_ticker") == ev and m.get("result") in ("yes", "no")]
        if ms:
            keep = [{k: m.get(k) for k in ("ticker", "floor_strike", "result", "strike_type")} for m in ms]
            c.execute("INSERT OR REPLACE INTO ev VALUES(?,?,?,?)", (ev, src, json.dumps(keep), int(now)))
            c.commit()
            return src, keep
    c.execute("INSERT OR REPLACE INTO ev VALUES(?,?,?,?)", (ev, "none", "[]", int(now)))
    c.commit()
    return "none", []


def _f(x, side, which):
    """A field of one candlestick in dollars: live tier `<which>_dollars`, historical `<which>`."""
    d = x.get(side) or {}
    v = d.get(which + "_dollars", d.get(which))
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def load_candles(c, src, ticker, close):
    r = c.execute("SELECT js FROM cand WHERE ticker=?", (ticker,)).fetchone()
    if r:
        return json.loads(r[0])
    q = {"start_ts": close - R.TTC_MAX - 120, "end_ts": close, "period_interval": 1}
    paths = [f"/series/KXBTCD/markets/{ticker}/candlesticks", f"/historical/markets/{ticker}/candlesticks"]
    if src == "hist":
        paths.reverse()
    for p in paths:
        d, e = net.get("kalshi", p, q)
        if d is not None and d.get("candlesticks") is not None:
            cs = [[x.get("end_period_ts"), _f(x, "yes_bid", "close"), _f(x, "yes_ask", "close"),
                   _f(x, "yes_bid", "low"), _f(x, "yes_ask", "high")] for x in d["candlesticks"]]
            c.execute("INSERT OR REPLACE INTO cand VALUES(?,?)", (ticker, json.dumps(cs)))
            return cs
    return None


def tape_backed(c, ticker, side, price, entry_end):
    """>= 7 contracts taken on our side at or under our price within 60 s of the entry minute's end.
    None when the tape could not be read."""
    r = c.execute("SELECT js FROM tape WHERE ticker=?", (ticker,)).fetchone()
    if r:
        rows = json.loads(r[0])
    else:
        q = {"ticker": ticker, "min_ts": entry_end - 60, "max_ts": entry_end + 60, "limit": 1000}
        rows = None
        for path in ("/markets/trades", "/historical/trades"):
            got, err = net.pages(path, "trades", q, cap=20)
            if err is None:
                rows = got
                if got:
                    break
        if rows is None:
            return None
        c.execute("INSERT OR REPLACE INTO tape VALUES(?,?)", (ticker, json.dumps(rows)))
    n = 0.0
    for t in rows:
        ts = t.get("created_time")
        try:
            ts = datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()
        except Exception:
            continue
        if not (entry_end - 60 <= ts <= entry_end + 60):
            continue
        taker = t.get("taker_outcome_side") or t.get("taker_side")
        if taker != side:
            continue
        p = t.get(f"{side}_price_dollars")
        try:
            p = float(p)
        except (TypeError, ValueError):
            continue
        if p <= price + R.EPS:
            n += float(t.get("count_fp") or t.get("count") or 0)
    return n >= R.LOT


def fetch_coinbase(c, marks):
    span = 299 * 60
    need = set()
    for m in marks:
        for t in (m - 3700, m):
            need.add(t - t % span)
    for t in sorted(need):
        if c.execute("SELECT 1 FROM cb_done WHERE start=?", (t,)).fetchone():
            continue
        d, e = net.get("coinbase", "/products/BTC-USD/candles", {"granularity": 60, "start": t, "end": t + span})
        if d is None:
            print("  coinbase miss", t, e, flush=True)
            continue
        c.executemany("INSERT OR REPLACE INTO cb VALUES(?,?)", [(int(r[0]), float(r[4])) for r in d])
        if t + span < time.time() - 600:
            c.execute("INSERT OR REPLACE INTO cb_done VALUES(?)", (t,))
    c.commit()
    rows = c.execute("SELECT ts, close FROM cb ORDER BY ts").fetchall()
    return [r[0] for r in rows], [r[1] for r in rows]


def spot_at(keys, closes, mark):
    import bisect
    i = bisect.bisect_right(keys, mark - 60)
    return closes[i - 1] if i else None


def run(mode, budget_min):
    now = time.time()
    lo, hi = (R.FORWARD_START, int(now) - SETTLE_LAG) if mode == "forward" else INSTRUMENT
    c = db(mode)
    evs = [(e, t) for e, t in events(lo, hi) if not R.skipped(t)]
    print(f"{mode}: {len(evs)} unskipped hourly events with closes in the window", flush=True)
    keys, closes = fetch_coinbase(c, [t - R.TTC_MAX for _, t in evs])
    trades, cover, far, deadline = [], {"events": 0, "settled": 0, "markets": 0, "no_candles": 0, "no_spot": 0}, 0.0, now + budget_min * 60
    for i, (ev, close) in enumerate(evs):
        if time.time() > deadline:
            print(f"budget spent after {i} of {len(evs)} events; the next run resumes", flush=True)
            break
        cover["events"] += 1
        src, ms = load_event(c, ev, close, now)
        if not ms:
            continue
        cover["settled"] += 1
        spot = spot_at(keys, closes, close - R.TTC_MAX)
        if spot is None:
            cover["no_spot"] += 1
            continue
        near = [m for m in ms if m.get("floor_strike") and m.get("strike_type") in ("greater", "greater_or_equal", None)
                and abs(m["floor_strike"] - spot) <= WIN]
        for m in near:
            cs = load_candles(c, src, m["ticker"], close)
            if cs is None:
                cover["no_candles"] += 1
                continue
            cover["markets"] += 1
            x = R.market_entry(cs, close)
            for s in ("yes", "no"):
                e = R.entries(cs, close, s)
                if e:
                    far = max(far, abs(m["floor_strike"] - spot))
            if not x:
                continue
            won = (m["result"] == "yes") == (x["side"] == "yes")
            t = {"event": ev, "ticker": m["ticker"], "close": close, "day": R.et_day(close), "hour_et": R.et(close).hour,
                 "side": x["side"], "ref": x["ref"], "trig_bid": x["trig_bid"], "trig_ttc": close - x["trig_end"],
                 "ask": x["ask"], "ask_same": x["ask_same"], "ask_worst": x["ask_worst"], "won": won}
            if x["ask"] is None:
                t["status"] = "no ask"
            else:
                t["status"] = "entered"
                t["pnl"] = R.order_pnl(x["ask"], won)
                t["tape"] = tape_backed(c, m["ticker"], x["side"], x["ask"], x["entry_end"])
            t["vol"] = R.trailing_vol(keys, closes, x["trig_end"]) if x["trig_end"] else None
            trades.append(t)
        c.commit()
        if i % 50 == 0:
            print(f"  {i}/{len(evs)} events, {len(trades)} triggers", flush=True)
    keys, closes = fetch_coinbase(c, [t["close"] - t["trig_ttc"] for t in trades])
    for t in trades:
        if t.get("vol") is None:
            t["vol"] = R.trailing_vol(keys, closes, t["close"] - t["trig_ttc"])
    c.commit()
    return trades, cover, far


def fmt(ci):
    if ci is None:
        return "n/a"
    r, a, b, g = ci
    return f"{100 * r / 1:+.2f}c/ct [{100 * a:+.2f}, {100 * b:+.2f}] over {g} prints"


def pct(ci):
    # cr1 is pnl dollars over contracts: x100 is cents per contract
    return fmt(ci)


def report(mode, trades, cover, far, today):
    ent = [t for t in trades if t["status"] == "entered"]
    L = []
    p = L.append
    p(f"B-01F buy the 20c drop on KXBTCD, {mode} run, read {datetime.now(timezone.utc):%Y-%m-%d %H:%MZ}")
    p("Rule: research/dropbuy/PREREG.md (frozen 2026-12-06 11:40Z). Paper only; nothing is placed.")
    p(f"Coverage: {cover['events']} unskipped event-hours read, {cover['settled']} settled, "
      f"{cover['markets']} markets with candles, {cover['no_candles']} without, {cover['no_spot']} without spot")
    p(f"Window check: the furthest triggering strike sat ${far:.0f} from spot at C-3000 (fetch window ${WIN})"
      + ("  WINDOW MAY CLIP" if far > WIN - 300 else "  ok"))
    p(f"Triggers {len(trades)}, entered {len(ent)}, no ask {len(trades) - len(ent)}")
    if mode == "forward":
        state, why, st = R.verdict([{**t} for t in ent], today)
        p("")
        p(f"VERDICT: {state} ({'; '.join(why)})")
    else:
        _, _, st = R.verdict([{**t} for t in ent], "9999-12-31")
        p("")
        p("Instrument check only: NOT part of the verdict. B-01 read +6.1c [+0.3, +11.8] on ladder fills.")
    p(f"Losing prints {st['losing_prints']} (need {R.MIN_LOSING_PRINTS}), settle-days {st['days']} (need {R.MIN_DAYS}), "
      f"prints {st['prints']}, deadline {R.VERDICT_DEADLINE}")
    p(f"Full window: {pct(st['full'])}")
    if st["halves"]:
        a, b, h1, h2 = st["halves"]
        p(f"H1 (before {a}): {pct(h1)}")
        p(f"H2 (from {b}):   {pct(h2)}")
    lr = st["loss_ratio"]
    p(f"Loss ratio (lost contracts / implied at the price paid): {'n/a' if lr is None else f'{lr:.2f}'} (PASS needs < 0.9)")
    if ent:
        tot = sum(t["pnl"] for t in ent)
        days = sorted({t["day"] for t in ent})
        p(f"Total ${tot:+.2f} on {len(ent) * R.LOT} contracts, {sum(1 for t in ent if t['won'])}/{len(ent)} won, "
          f"{len(ent) / max(1, len(days)):.1f} entries per settle-day, mean entry {statistics.mean(t['ask'] for t in ent):.3f}")
        daily = {}
        for t in ent:
            daily[t["day"]] = daily.get(t["day"], 0.0) + t["pnl"]
        d1, d2 = R.dsr(list(daily.values()), R.N_TESTED), R.dsr(list(daily.values()), R.N_CELLS)
        p(f"DSR (reported, not gating): {'n/a' if d1 is None else f'{d1:.3f}'} at N {R.N_TESTED}, "
          f"{'n/a' if d2 is None else f'{d2:.3f}'} at N {R.N_CELLS}")
        p("")
        p("Sensitivities (reported, not gating):")
        same = [(t["event"], R.order_pnl(t["ask_same"], t["won"]), R.LOT) for t in ent if t["ask_same"] is not None]
        p(f"  entry at the trigger candle's own ask: {pct(R.cr1(same))}")
        worst = [(t["event"], R.order_pnl(t["ask_worst"], t["won"]), R.LOT) for t in ent if t["ask_worst"] is not None]
        p(f"  entry at the worst ask in the entry minute: {pct(R.cr1(worst))}")
        tb = [t for t in ent if t["tape"] is not None]
        if tb:
            yes = [t for t in tb if t["tape"]]
            p(f"  tape-backed entries: {len(yes)} of {len(tb)} read ({100 * len(yes) / len(tb):.0f}%); "
              f"on those alone {pct(R.cr1([(t['event'], t['pnl'], R.LOT) for t in yes]))}")
        vs = [t for t in ent if t["vol"] is not None]
        if len(vs) >= 4:
            med = statistics.median(t["vol"] for t in vs)
            calm = [t for t in vs if t["vol"] <= med]
            wild = [t for t in vs if t["vol"] > med]
            p(f"  calm vs wild (60-min realised vol at trigger, split at median {100 * med:.2f}%):")
            p(f"    calm {len(calm)}: {pct(R.cr1([(t['event'], t['pnl'], R.LOT) for t in calm]))}")
            p(f"    wild {len(wild)}: {pct(R.cr1([(t['event'], t['pnl'], R.LOT) for t in wild]))}")
    return "\n".join(L) + "\n"


def write_trades(path, trades):
    cols = ["event", "ticker", "day", "hour_et", "side", "ref", "trig_bid", "trig_ttc", "status", "ask", "ask_same",
            "ask_worst", "won", "pnl", "tape", "vol"]
    op = gzip.open if path.endswith(".gz") else open
    with op(path, "wt", newline="") as f:
        w = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        for t in sorted(trades, key=lambda t: (t["close"], t["ticker"])):
            w.writerow(t)


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("mode", choices=["forward", "instrument"])
    ap.add_argument("--budget-min", type=float, default=100)
    a = ap.parse_args(argv)
    trades, cover, far = run(a.mode, a.budget_min)
    os.makedirs(OUT, exist_ok=True)
    today = datetime.now(R.ET).strftime("%Y-%m-%d")
    txt = report(a.mode, trades, cover, far, today)
    with open(os.path.join(OUT, f"score-{a.mode}.txt"), "w") as f:
        f.write(txt)
    write_trades(os.path.join(OUT, f"trades-{a.mode}.csv" + (".gz" if a.mode == "instrument" else "")), trades)
    print(txt)


if __name__ == "__main__":
    main()
