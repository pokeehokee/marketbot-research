"""Data pull for the five short-timeframe BTC tests (edge-discovery 86, trials M-01..M-06).

Every pull is read-only and unauthenticated. Each job writes one gzipped CSV under out/, small
enough to commit, and the scoring is done from those files with fees.py, splits.py and
cluster_stats.py so the method is the playbook's.

  --job coinbase        BTC-USD 5-min candles (Bitstamp if Coinbase refuses), folded to 10-min
                        bars: end_ts, close at end_ts, sum of squared 5-min log returns.
  --job deribit         Deribit BTC DVOL, hourly: end_ts, close.
  --job kalshi-candles  KXBTC15M 1-min candles for (a) the 16:45 and 17:00 ET closes (M-01) and
                        (b) every on-the-hour close, with the KXBTCD strikes either side of its
                        start price over the same 15 minutes (M-02).
  --job kalshi-tail     The crypto 15m tape: taker trades at 1-10c with 1-15 min to close, each
                        tagged with the toxicity gate at N=10/20/50 (M-04, M-06), aggregated.
  --job poly-15m / poly-5m
                        Polymarket btc-updown taker trades in the last 15 minutes, by the
                        outcome the taker ACQUIRED (a SELL of x is the other outcome at 1-x).

Traps carried from CLAUDE.md:
  * Candle keys are the bucket START; a candle's close is the price at key + granularity. Every
    file here is keyed by END time and says so in its header.
  * A taker trade's side is the outcome acquired, never the direction of the order.
  * An empty book side (bid 0.00, ask 1.00) is stored blank, never as a price.
  * A failed read is retried and then recorded as missing, never as zero.
"""
import argparse, calendar, csv, datetime, gzip, json, math, os, sqlite3, sys, time
import urllib.error, urllib.parse, urllib.request
from concurrent.futures import ThreadPoolExecutor

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import taker_flow_screen as T  # noqa: E402  (Kalshi reads, read-only guard, throttle)

try:
    from zoneinfo import ZoneInfo
    ET = ZoneInfo("America/New_York")
except Exception:  # pragma: no cover
    ET = None

OUT = os.path.join(HERE, "out")
CRYPTO15 = ("KXBTC15M", "KXETH15M", "KXSOL15M", "KXXRP15M", "KXDOGE15M")

# --- other hosts: a read-only whitelist like Kalshi's -------------------------------------------
OTHER = {
    "api.exchange.coinbase.com": ("/products/BTC-USD/candles",),
    "www.bitstamp.net": ("/api/v2/ohlc/btcusd/",),
    "www.deribit.com": ("/api/v2/public/get_volatility_index_data",),
    "gamma-api.polymarket.com": ("/markets", "/events"),
    "data-api.polymarket.com": ("/v2/trades",),
}


def assert_public(url):
    u = urllib.parse.urlsplit(url)
    if u.scheme != "https" or u.hostname not in OTHER:
        raise RuntimeError(f"refusing a host not on the list: {url}")
    if not any(u.path == p or u.path.startswith(p) for p in OTHER[u.hostname]):
        raise RuntimeError(f"refusing a path not on the list: {url}")


def fetch(url, params=None, nap=0.12, _sleep=time.sleep):
    """GET JSON from a whitelisted public host. (payload, err); retried on 429/5xx."""
    if params:
        url = url + "?" + urllib.parse.urlencode(params)
    assert_public(url)
    last = None
    for wait in (0, 1, 3, 8, 20, 45):
        if wait:
            _sleep(wait)
        _sleep(nap)
        try:
            r = urllib.request.urlopen(urllib.request.Request(
                url, headers={"User-Agent": "research", "Accept": "application/json"}), timeout=40)
            return json.load(r), None
        except urllib.error.HTTPError as e:
            last = f"HTTP {e.code}"
            if e.code not in (429, 500, 502, 503, 504):
                return None, last
        except Exception as e:
            last = f"{type(e).__name__}: {e}"
    return None, last


def write_gz(path, header, rows, note):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with gzip.open(path, "wt", newline="") as f:
        f.write(f"# {note}\n")
        w = csv.writer(f)
        w.writerow(header)
        n = 0
        for r in rows:
            w.writerow(["" if v is None else v for v in r])
            n += 1
    return n


def day_ts(s):
    return calendar.timegm(time.strptime(s, "%Y-%m-%d"))


# --- spot ----------------------------------------------------------------------------------------
def fold_10min(candles5):
    """{start_ts: close} of 5-min candles -> [(end_ts, close, rv, n)] of 10-min bars.

    A 5-min candle keyed k closes at k+300. The 10-min bar ending at e takes its close from the
    candle keyed e-300, and its rv from the log returns of the candles keyed e-600 and e-300
    against the close before each. A missing candle leaves its return out, never zero."""
    out = {}
    for k in sorted(candles5):
        end = (k + 300 + 599) // 600 * 600          # the 10-min bar this candle's close falls in
        prev = candles5.get(k - 300)
        r2 = None
        if prev and candles5[k] > 0 and prev > 0:
            r2 = math.log(candles5[k] / prev) ** 2
        close, rv, n = out.get(end, (None, 0.0, 0))
        if k + 300 == end:
            close = candles5[k]
        if r2 is not None:
            rv += r2; n += 1
        out[end] = (close, rv, n)
    return [(e, c, round(rv, 12), n) for e, (c, rv, n) in sorted(out.items())]


def job_coinbase(start, log):
    lo = day_ts(start); hi = int(time.time()) // 300 * 300 - 300
    c5, src = {}, "coinbase"
    t, misses = lo, 0
    while t < hi:
        end = min(t + 300 * 300, hi)
        d, err = fetch("https://api.exchange.coinbase.com/products/BTC-USD/candles",
                       {"granularity": 300, "start": t, "end": end}, nap=0.2)
        if d is None:
            misses += 1
            log(f"coinbase {t}: {err}")
            if misses >= 5 and not c5:
                src = "bitstamp"; break
        else:
            for row in d:
                c5[int(row[0])] = float(row[4])
        t = end
    if src == "bitstamp":
        log("coinbase refused this runner; using Bitstamp 5-min OHLC")
        t = lo
        while t < hi:
            d, err = fetch("https://www.bitstamp.net/api/v2/ohlc/btcusd/",
                           {"step": 300, "limit": 1000, "start": t}, nap=0.2)
            rows = ((d or {}).get("data") or {}).get("ohlc") or []
            if not rows:
                log(f"bitstamp {t}: {err or 'empty'}"); t += 300 * 1000; continue
            for row in rows:
                c5[int(row["timestamp"])] = float(row["close"])
            t = max(int(r["timestamp"]) for r in rows) + 300
    bars = fold_10min(c5)
    log(f"{src}: {len(c5)} 5-min candles, {len(bars)} 10-min bars, {misses} failed reads")
    return write_gz(os.path.join(OUT, "topfive-spot.csv.gz"), ["end_ts", "close", "rv5", "n5"], bars,
                    f"source={src}; keyed by END time; close is the price at end_ts; rv5 = sum of "
                    f"squared 5-min log returns ending inside the bar")


def job_deribit(start, log):
    lo = day_ts(start) * 1000; hi = int(time.time()) * 1000
    rows, end = {}, hi
    while end > lo:
        d, err = fetch("https://www.deribit.com/api/v2/public/get_volatility_index_data",
                       {"currency": "BTC", "start_timestamp": lo, "end_timestamp": end,
                        "resolution": 3600}, nap=0.25)
        res = (d or {}).get("result") or {}
        data = res.get("data") or []
        if not data:
            log(f"deribit {end}: {err or 'empty'}"); break
        for ts, o, h, l, c in data:
            rows[int(ts) // 1000 + 3600] = float(c)
        cont = res.get("continuation")
        if not cont or int(cont) >= end:
            break
        end = int(cont)
    log(f"deribit DVOL: {len(rows)} hours")
    return write_gz(os.path.join(OUT, "topfive-dvol.csv.gz"), ["end_ts", "dvol"], sorted(rows.items()),
                    "Deribit BTC DVOL hourly; keyed by END time (period start + 3600); dvol = close")


# --- Kalshi ----------------------------------------------------------------------------------------
def kalshi_cutoffs(log):
    p, err = T.get("/historical/cutoff")
    if not p:
        raise RuntimeError(f"cutoff unreadable ({err})")
    log(f"cutoff: {p}")
    return T.utc(p.get("market_settled_ts")), T.utc(p.get("trades_created_ts"))


def paged(path, params, key, log):
    out, cursor = [], None
    while True:
        q = dict(params)
        if cursor:
            q["cursor"] = cursor
        d, err = T.get(path, q)
        if d is None:
            log(f"{path} {params}: {err}")
            return None
        out += d.get(key) or []
        cursor = d.get("cursor")
        if not cursor or not d.get(key):
            return out


def list_settled(series, lo, hi, mcut, log, extra=None):
    """Settled markets of a series closing in [lo, hi], both tiers, deduped by ticker."""
    seen = {}
    paths = ["/markets"] + (["/historical/markets"] if mcut and lo < mcut else [])
    for path in paths:
        params = {"series_ticker": series, "min_close_ts": int(lo), "max_close_ts": int(hi), "limit": 1000}
        params.update(extra or {})
        if path == "/markets":
            params["status"] = "settled"
        rows = paged(path, params, "markets", log)
        if rows is None:
            raise RuntimeError(f"listing {series} on {path} failed; refusing a partial listing")
        for m in rows:
            seen.setdefault(m["ticker"], m)
    return list(seen.values())


def mkt_row(m):
    res = (m.get("result") or "").lower()
    return {"ticker": m["ticker"], "event": m.get("event_ticker"), "close_ts": T.utc(m.get("close_time")),
            "result": res if res in ("yes", "no") else None,
            "floor": T.num(m, "floor_strike"), "cap": T.num(m, "cap_strike"),
            "strike_type": m.get("strike_type")}


def candles(series, ticker, lo, hi, mcut):
    """1-min candles in [lo, hi], live tier then historical. (rows, tier) or (None, err)."""
    params = {"start_ts": int(lo), "end_ts": int(hi), "period_interval": 1}
    tries = [f"/series/{series}/markets/{urllib.parse.quote(ticker)}/candlesticks",
             f"/historical/markets/{urllib.parse.quote(ticker)}/candlesticks"]
    if mcut and hi < mcut:
        tries.reverse()
    last = None
    for path in tries:
        d, err = T.get(path, params)
        if d is not None and d.get("candlesticks"):
            return d["candlesticks"], path.split("/")[1]
        last = err or "empty"
    return None, last


def side_close(k, side):
    v = (k.get(side) or {}).get("close_dollars")
    try:
        v = float(v)
    except (TypeError, ValueError):
        return None
    if side == "yes_bid" and v <= 0.0001:
        return None          # no bid: the empty-side sentinel, not a price
    if side == "yes_ask" and v >= 0.9999:
        return None
    return v


def candle_rows(m, cs):
    out = []
    for k in cs:
        out.append((m["ticker"], int(m["close_ts"]), m["result"], m["floor"], m["cap"], m["strike_type"],
                    int(k["end_period_ts"]), side_close(k, "yes_bid"), side_close(k, "yes_ask"),
                    T.num(k.get("price") or {}, "close_dollars"), T.num(k, "volume_fp", "volume")))
    return out


def et_hm(ts):
    """(weekday, hour, minute) in New York time; Monday is 0."""
    d = datetime.datetime.fromtimestamp(ts, ET)
    return d.weekday(), d.hour, d.minute


def load_spot(path=None):
    """{end_ts: close} of the 10-min Coinbase bars; {} when not pulled."""
    path = path or os.path.join(OUT, "topfive-spot.csv.gz")
    if not os.path.exists(path):
        return {}
    with gzip.open(path, "rt") as f:
        rows = csv.DictReader(l for l in f if not l.startswith("#"))
        return {int(r["end_ts"]): float(r["close"]) for r in rows if r.get("close")}


def nearest_money(ms, spot):
    """One market per close: the floor nearest spot at the last bar ending at or before the open.
    With no spot, keep every market (the old behaviour)."""
    if not spot:
        return ms
    by = {}
    for m in ms:
        if m["floor"] is None:
            continue
        opn = int(m["close_ts"]) - 900
        p = spot.get(opn // 600 * 600)
        if p is None:
            continue
        d = abs(m["floor"] - p)
        if m["close_ts"] not in by or d < by[m["close_ts"]][0]:
            by[m["close_ts"]] = (d, m)
    return [v[1] for v in by.values()]


def job_kalshi_candles(days, budget_min, log):
    start = time.time()
    mcut, _ = kalshi_cutoffs(log)
    hi = int(time.time()) // 3600 * 3600 - 3600
    lo = hi - days * 86400
    # The historical tier does not honour min_close_ts/max_close_ts (run c1 read 33,746 KXBTC15M
    # markets, about a year, for a 90-day ask, and every pre-cutoff hour listed all of KXBTCD).
    # So read the live tier only, from the market cutoff on, and filter by close time here too.
    if mcut and lo < mcut:
        log(f"starting at the market cutoff {mcut} instead of {lo}: the historical tier ignores the range")
        lo = int(mcut)
    ms = [mkt_row(m) for m in list_settled("KXBTC15M", lo, hi, mcut, log)]
    ms = [m for m in ms if m["result"] and m["close_ts"] and lo <= m["close_ts"] <= hi]
    log(f"KXBTC15M: {len(ms)} settled markets over {days} days")
    # KXBTC15M lists several strikes per window. Keep the one nearest the money at the window's
    # open, judged from Coinbase spot at or before the open (no lookahead), so each test reads one
    # market per close and the KXBTCD strikes are read once an hour.
    spot = load_spot()
    ms = nearest_money(ms, spot)
    log(f"one market per close, nearest the money at open: {len(ms)}")
    cme = [m for m in ms if et_hm(int(m["close_ts"]))[0] < 5 and et_hm(int(m["close_ts"]))[1:] in ((16, 45), (17, 0))]
    hourly = [m for m in ms if int(m["close_ts"]) % 3600 == 0]
    log(f"CME windows: {len(cme)}; on-the-hour windows: {len(hourly)}")
    rows, sp_rows, missing = [], [], 0
    cme_t = {m["ticker"] for m in cme}
    pool = ThreadPoolExecutor(max_workers=8)

    def one15(m):
        cs, tier = candles("KXBTC15M", m["ticker"], m["close_ts"] - 960, m["close_ts"], mcut)
        return m, cs, tier

    for m, cs, tier in pool.map(one15, sorted(cme + [h for h in hourly if h["ticker"] not in cme_t],
                                              key=lambda x: -x["close_ts"])):
        if cs is None:
            missing += 1
            continue
        rows += [("cme" if m["ticker"] in cme_t else "hour",) + r for r in candle_rows(m, cs)]
        if time.time() - start > budget_min * 60 * 0.5:
            log("half the budget spent on 15m candles; moving on"); break

    def strikes(m):
        try:
            return strikes_inner(m)
        except Exception as e:        # one hour's listing failing must not lose the run
            log(f"strikes {m['ticker']}: {e}")
            return []

    def strikes_inner(m):
        S, close = m["floor"], m["close_ts"]
        if S is None:
            return []
        lst = list_settled("KXBTCD", close - 1, close + 1, mcut, log)
        ks = sorted([k for k in (mkt_row(x) for x in lst if x.get("floor_strike") is not None)
                     if k["result"] and k["close_ts"] == close], key=lambda x: x["floor"])
        below = [k for k in ks if k["floor"] < S][-2:]
        above = [k for k in ks if k["floor"] >= S][:2]
        out = []
        for k in below + above:
            cs, tier = candles("KXBTCD", k["ticker"], close - 960, close, mcut)
            if cs:
                out += [("btcd:" + m["ticker"],) + r for r in candle_rows(k, cs)]
        return out

    done = 0
    for r in pool.map(strikes, sorted(hourly, key=lambda x: -x["close_ts"])):
        sp_rows += r
        done += 1
        if time.time() - start > budget_min * 60:
            log("budget reached on KXBTCD strikes"); break
    pool.shutdown(wait=False)
    log(f"candles: {len(rows)} 15m rows, {len(sp_rows)} KXBTCD rows over {done} hours, {missing} 15m markets without candles")
    hdr = ["set", "ticker", "close_ts", "result", "floor", "cap", "strike_type", "end_ts", "yes_bid", "yes_ask",
           "last", "volume"]
    return write_gz(os.path.join(OUT, "topfive-kalshi-candles.csv.gz"), hdr, rows + sp_rows,
                    "1-min candles keyed by END time (end_period_ts); empty book sides blank; "
                    "set=cme|hour for KXBTC15M, btcd:<15m ticker> for the KXBTCD strikes of that hour")


# --- the toxicity gate ----------------------------------------------------------------------------
TAIL_BANDS = ((0.0, 0.025, "01-02"), (0.025, 0.055, "03-05"), (0.055, 0.105, "06-10"))
TTC_B = ((0, 60, "<1m"), (60, 300, "1-5m"), (300, 600, "5-10m"), (600, 900, "10-15m"))


def band_of(p):
    for a, b, n in TAIL_BANDS:
        if a <= p < b:
            return n
    return None


def ttc_of(s):
    for a, b, n in TTC_B:
        if a <= s < b:
            return n
    return None


def gate_shares(trades, ns=(10, 20, 50)):
    """trades: [(ts, side, price, count)] ascending. For each index, {N: share of taker contracts
    in the previous N prints, strictly earlier in time, that acquired the same side}; None when no
    earlier print exists. Prints sharing a timestamp are one sweep and never inform each other."""
    out, first_at = [], {}
    for i, (ts, *_r) in enumerate(trades):
        first_at.setdefault(ts, i)
    for i, (ts, side, _p, _c) in enumerate(trades):
        j = first_at[ts]                      # prints before j are strictly earlier
        sh = {}
        for n in ns:
            prior = trades[max(0, j - n):j]
            tot = sum(c for _, _, _, c in prior)
            sh[n] = None if tot <= 0 else sum(c for _, s, _, c in prior if s == side) / tot
        out.append(sh)
    return out


def tail_rows(series, m, raw):
    """Aggregate one market's taker trades at 1-10c with 0-15 min to close."""
    tr = []
    for t in raw:
        f = T.trade_fields(t)
        if f:
            tr.append((f[1], f[2], f[3], f[4]))
    tr.sort(key=lambda x: x[0])
    shares = gate_shares(tr)
    agg = {}
    close = m["close_ts"]
    for (ts, side, price, count), sh in zip(tr, shares):
        b, tb = band_of(price), ttc_of(close - ts)
        if b is None or tb is None:
            continue
        g = tuple("" if sh[n] is None else int(sh[n] >= 0.5) for n in (10, 20, 50))
        k = (series, m["ticker"], int(close), m["result"], side, b, tb) + g
        a = agg.setdefault(k, [0.0, 0.0, 0])
        a[0] += count; a[1] += price * count; a[2] += 1
    return [k + (round(v[0], 4), round(v[1], 6), v[2]) for k, v in agg.items()]


def job_kalshi_tail(days, budget_min, dbpath, log, series=CRYPTO15, lo=None, hi=None):
    """With lo and hi given, the window is fixed and clamped to the live tier (the historical tier
    ignores the close range on its listing, which is what sank the first 90-day pull)."""
    start = time.time()
    c = sqlite3.connect(dbpath)
    c.executescript("""CREATE TABLE IF NOT EXISTS mk(ticker TEXT PRIMARY KEY, series TEXT, close_ts REAL,
        result TEXT, done INTEGER DEFAULT 0);
        CREATE TABLE IF NOT EXISTS agg(series TEXT, ticker TEXT, close_ts INTEGER, result TEXT, side TEXT,
        band TEXT, ttc TEXT, g10 TEXT, g20 TEXT, g50 TEXT, contracts REAL, paid REAL, trades INTEGER);""")
    mcut, tcut = kalshi_cutoffs(log)
    if lo is None or hi is None:
        hi = int(time.time()) // 3600 * 3600 - 3600
        lo = hi - days * 86400
    else:
        floor_ = max(x for x in (mcut, tcut, 0) if x is not None)
        if lo < floor_:
            log(f"starting at the live-tier cutoff {floor_} instead of {lo}")
            lo = int(floor_)
    log(f"window {lo} to {hi}, series {','.join(series)}")
    for s in series:
        if c.execute("SELECT COUNT(*) FROM mk WHERE series=?", (s,)).fetchone()[0]:
            continue
        ms = [mkt_row(m) for m in list_settled(s, lo, hi, mcut, log)]
        for m in ms:
            if m["result"] and m["close_ts"] and lo <= m["close_ts"] <= hi:
                c.execute("INSERT OR IGNORE INTO mk(ticker, series, close_ts, result) VALUES(?,?,?,?)",
                          (m["ticker"], s, m["close_ts"], m["result"]))
        c.commit()
        log(f"{s}: {len(ms)} settled")
    todo = c.execute("SELECT ticker, series, close_ts, result FROM mk WHERE done=0 ORDER BY close_ts DESC").fetchall()
    log(f"{len(todo)} markets to read")

    def one(row):
        tk, s, close, res = row
        lo_ = close - 900
        trades = []
        tiers = []
        if tcut is None or close >= tcut:
            tiers.append(("/markets/trades", max(lo_, tcut or lo_)))
        if tcut is not None and lo_ < tcut:
            tiers.append(("/historical/trades", lo_))
        for path, st in tiers:
            got = paged(path, {"ticker": tk, "min_ts": int(st), "max_ts": int(close) + 1, "limit": 1000},
                        "trades", log)
            if got is None:
                return row, None
            trades += got
        return row, trades

    pool = ThreadPoolExecutor(max_workers=8)
    n, failed, i = 0, 0, 0
    while i < len(todo):
        if time.time() - start > budget_min * 60:
            log("budget reached; a re-run resumes"); break
        chunk = todo[i:i + 64]; i += 64
        for row, trades in pool.map(one, chunk):
            if trades is None:
                failed += 1; continue
            tk, s, close, res = row
            dedup = {t.get("trade_id") or json.dumps(t, sort_keys=True): t for t in trades}
            for r in tail_rows(s, {"ticker": tk, "close_ts": close, "result": res}, dedup.values()):
                c.execute("INSERT INTO agg VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)", r)
            c.execute("UPDATE mk SET done=1 WHERE ticker=?", (tk,))
            n += 1
        c.commit()
        if n and n % 2000 < 64:
            log(f"{n} markets read, {failed} failed, {(time.time()-start)/60:.0f} min")
    pool.shutdown(wait=False)
    left = c.execute("SELECT COUNT(*) FROM mk WHERE done=0").fetchone()[0]
    log(f"read {n}, failed {failed}, unread {left}")
    return left


def slice_window(from_date, to_date, i, k):
    """[lo, hi] of slice i of k equal parts of [from_date, to_date), UTC midnights, closes inclusive
    at lo and exclusive at hi so adjacent slices never share a market."""
    d0 = int(datetime.datetime.fromisoformat(from_date).replace(tzinfo=datetime.timezone.utc).timestamp())
    d1 = int(datetime.datetime.fromisoformat(to_date).replace(tzinfo=datetime.timezone.utc).timestamp())
    if not (0 <= i < k) or d1 <= d0:
        raise ValueError("bad slice")
    step = (d1 - d0) / k
    lo = d0 + int(round(i * step))
    hi = d0 + int(round((i + 1) * step)) - 1
    return lo, hi


def export_tail(dbpath, log, name="topfive-kalshi-tail.csv.gz"):
    c = sqlite3.connect(dbpath)
    rows = c.execute("SELECT * FROM agg").fetchall()
    cov = c.execute("SELECT series, COUNT(*), SUM(done), MIN(close_ts), MAX(close_ts) FROM mk GROUP BY series").fetchall()
    for r in cov:
        log(f"coverage {r}")
    hdr = ["series", "ticker", "close_ts", "result", "taker_side", "band", "ttc", "g10", "g20", "g50",
           "contracts", "paid", "trades"]
    return write_gz(os.path.join(OUT, name), hdr, rows,
                    "taker trades at 1-10c, 0-15 min to close; taker_side = outcome ACQUIRED; gN = 1 when "
                    ">= 50% of taker contracts in the previous N strictly earlier prints acquired the same "
                    "side, blank when none; markets read: " +
                    "; ".join(f"{s} {d}/{t}" for s, t, d, *_ in cov))


# --- Polymarket ------------------------------------------------------------------------------------
def poly_acquired(side, outcome, price, outcomes):
    """(outcome acquired, price paid). A taker SELL of x at p acquires the other outcome at 1-p."""
    if side == "BUY":
        return outcome, price
    if side == "SELL" and len(outcomes) == 2 and outcome in outcomes:
        return outcomes[1 - outcomes.index(outcome)], round(1.0 - price, 6)
    return None, None


ORDER_SEEN, TRUNCATED = {}, [0]
GAMMA_WAY = {}


def gamma_market(slug):
    """The market for a slug, closed or not. Gamma's /markets lists open markets unless asked for
    closed ones, so each way is tried and the one that answers is counted in GAMMA_WAY."""
    ways = (("/markets", {"slug": slug, "closed": "true"}), ("/markets", {"slug": slug}),
            ("/events", {"slug": slug, "closed": "true"}), ("/events", {"slug": slug}))
    last = None
    for path, q in ways:
        d, err = fetch("https://gamma-api.polymarket.com" + path, q, nap=0.05)
        last = err or last
        rows = d if isinstance(d, list) else ([d] if isinstance(d, dict) and d else [])
        if not rows:
            continue
        r = rows[0]
        if path == "/events":
            ms = r.get("markets") or []
            if not ms:
                continue
            r = ms[0]
        key = path + ("+closed" if "closed" in q else "")
        GAMMA_WAY[key] = GAMMA_WAY.get(key, 0) + 1
        return r, None
    return None, last


def gamma_probe(log):
    """Log the slugs of the newest closed markets, to see how short Up/Down windows are named."""
    d, err = fetch("https://gamma-api.polymarket.com/markets",
                   {"closed": "true", "limit": 100, "order": "endDate", "ascending": "false"}, nap=0.05)
    slugs = [x.get("slug") for x in (d or []) if isinstance(x, dict)]
    log(f"gamma newest closed: {err or ''} {[s for s in slugs if s and ('updown' in s or 'up-or-down' in s)][:12]}")
    log(f"gamma newest closed (any): {slugs[:15]}")


def poly_window(kind, start_ts, log):
    period = 300 if kind == "5m" else 900
    slug = f"btc-updown-{kind}-{start_ts}"
    m, err = gamma_market(slug)
    if m is None:
        return None, f"gamma {slug}: {err or 'not found'}"
    try:
        outcomes = json.loads(m.get("outcomes") or "[]")
        prices = [float(x) for x in json.loads(m.get("outcomePrices") or "[]")]
    except (ValueError, TypeError):
        return None, f"{slug}: unreadable outcomes"
    if len(outcomes) != 2 or sorted(prices) != [0.0, 1.0]:
        return None, f"{slug}: unresolved {prices}"
    winner = outcomes[prices.index(1.0)]
    cid = m.get("conditionId")
    close = start_ts + period
    # Data API v2 (v1 /trades answers 410 now): cursor pages of up to 1000, taker side only.
    agg, cursor, pages = {}, None, 0
    order = None
    while True:
        q = {"condition": cid, "taker_only": "true", "limit": 1000}
        if cursor:
            q["cursor"] = cursor
        t, err = fetch("https://data-api.polymarket.com/v2/trades", q, nap=0.05)
        if t is None:
            return None, f"trades {slug}: {err}"
        rows = (t.get("data") or []) if isinstance(t, dict) else []
        pages += 1
        if order is None and len(rows) > 1:
            a0, a1 = int(rows[0].get("timestamp") or 0), int(rows[-1].get("timestamp") or 0)
            order = "desc" if a0 >= a1 else "asc"
            ORDER_SEEN[order] = ORDER_SEEN.get(order, 0) + 1
        for x in rows:
            ts = int(x.get("timestamp") or 0)
            acq, p = poly_acquired(x.get("side"), x.get("outcome"), float(x.get("price") or 0), outcomes)
            b, tb = (band_of(p), ttc_of(close - ts)) if acq else (None, None)
            if b is None or tb is None:
                continue
            size = float(x.get("size") or 0)
            k = (kind, slug, close, winner, acq, b, tb)
            a = agg.setdefault(k, [0.0, 0.0, 0])
            a[0] += size; a[1] += p * size; a[2] += 1
        pg = (t.get("pagination") or {}) if isinstance(t, dict) else {}
        cursor = pg.get("next_cursor")
        if not pg.get("has_more") or not cursor:
            break
        if pages >= 30:
            TRUNCATED[0] += 1
            break
    return [k + (round(v[0], 4), round(v[1], 6), v[2]) for k, v in agg.items()], None


def job_poly(kind, days, budget_min, dbpath, log):
    start = time.time()
    period = 300 if kind == "5m" else 900
    c = sqlite3.connect(dbpath)
    c.executescript("""CREATE TABLE IF NOT EXISTS win(start INTEGER PRIMARY KEY, status TEXT);
        CREATE TABLE IF NOT EXISTS agg(kind TEXT, slug TEXT, close_ts INTEGER, winner TEXT, acquired TEXT,
        band TEXT, ttc TEXT, contracts REAL, paid REAL, trades INTEGER);""")
    hi = (int(time.time()) - 86400) // period * period
    lo = hi - days * 86400
    done = {r[0] for r in c.execute("SELECT start FROM win WHERE status='ok'")}
    todo = [s for s in range(hi, lo, -period) if s not in done]
    log(f"poly {kind}: {len(todo)} windows to read")
    gamma_probe(log)
    for s in todo[:3]:
        r, err = poly_window(kind, s, log)
        log(f"probe {kind} {s}: {'ok ' + str(len(r)) + ' rows' if r is not None else err}")
    pool = ThreadPoolExecutor(max_workers=6)
    i, n, bad = 0, 0, 0
    while i < len(todo):
        if time.time() - start > budget_min * 60:
            log("budget reached; a re-run resumes"); break
        chunk = todo[i:i + 60]; i += 60
        for s, (rows, err) in zip(chunk, pool.map(lambda s: poly_window(kind, s, log), chunk)):
            if rows is None:
                bad += 1
                status = err[:120]
                if bad <= 20 or bad % 200 == 0:
                    log(err)
            else:
                status = "ok"; n += 1
                for r in rows:
                    c.execute("INSERT INTO agg VALUES(?,?,?,?,?,?,?,?,?,?)", r)
            c.execute("INSERT OR REPLACE INTO win VALUES(?,?)", (s, status))
        c.commit()
        if n == 0 and bad >= 600:
            log("600 windows and none found: the slug scheme is wrong; stopping"); break
    pool.shutdown(wait=False)
    log(f"poly {kind}: {n} windows read, {bad} skipped; page order {ORDER_SEEN}; "
        f"windows cut at the offset cap {TRUNCATED[0]}; gamma lookups that answered {GAMMA_WAY}")
    rows = c.execute("SELECT * FROM agg").fetchall()
    okc = c.execute("SELECT COUNT(*) FROM win WHERE status='ok'").fetchone()[0]
    return write_gz(os.path.join(OUT, f"topfive-poly-{kind}.csv.gz"),
                    ["kind", "slug", "close_ts", "winner", "acquired", "band", "ttc", "contracts", "paid", "trades"],
                    rows, f"Polymarket btc-updown-{kind} taker trades (takerOnly), acquired = outcome the taker "
                          f"ACQUIRED (SELL of x -> other outcome at 1-x); windows read ok: {okc}")


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--job", required=True,
                    choices=["coinbase", "deribit", "kalshi-candles", "kalshi-tail", "kalshi-tail-slice",
                             "poly-15m", "poly-5m"])
    ap.add_argument("--series", default=None, help="kalshi-tail-slice: one 15m series")
    ap.add_argument("--from-date", default="2026-10-07", help="kalshi-tail-slice: window start, UTC midnight")
    ap.add_argument("--to-date", default="2026-11-29", help="kalshi-tail-slice: window end, UTC midnight")
    ap.add_argument("--slice", type=int, default=0)
    ap.add_argument("--slices", type=int, default=1)
    ap.add_argument("--start", default="2021-01-01")
    ap.add_argument("--days", type=int, default=60)
    ap.add_argument("--budget-min", type=float, default=300)
    ap.add_argument("--db", default=None)
    ap.add_argument("--export-only", action="store_true")
    a = ap.parse_args(argv)
    log = lambda s: print(time.strftime("%H:%M:%S"), s, flush=True)
    if a.job == "coinbase":
        log(f"rows {job_coinbase(a.start, log)}")
    elif a.job == "deribit":
        log(f"rows {job_deribit('2021-03-01', log)}")
    elif a.job == "kalshi-candles":
        log(f"rows {job_kalshi_candles(a.days, a.budget_min, log)}")
    elif a.job == "kalshi-tail-slice":
        if a.series not in CRYPTO15:
            raise SystemExit(f"--series must be one of {CRYPTO15}")
        lo, hi = slice_window(a.from_date, a.to_date, a.slice, a.slices)
        tag = f"{a.series}-{a.slice}"
        db = a.db or os.path.join(HERE, f"topfive_tail_{tag}.db")
        if not a.export_only:
            job_kalshi_tail(0, a.budget_min, db, log, series=(a.series,), lo=lo, hi=hi)
        log(f"rows {export_tail(db, log, f'topfive-tail53-{tag}.csv.gz')}")
    elif a.job == "kalshi-tail":
        db = a.db or os.path.join(HERE, "topfive_tail.db")
        if not a.export_only:
            job_kalshi_tail(a.days, a.budget_min, db, log)
        log(f"rows {export_tail(db, log)}")
    else:
        kind = a.job.split("-")[1]
        db = a.db or os.path.join(HERE, f"topfive_poly_{kind}.db")
        log(f"rows {job_poly(kind, a.days, a.budget_min, db, log)}")


if __name__ == "__main__":
    main()
