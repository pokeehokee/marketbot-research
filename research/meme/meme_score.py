"""Score the "Grok Bot" overnight meme-coin prompt on rows meme_rec.py wrote at decision time.

Signal (the prompt's rules that free data can check; the rest are listed as UNTESTED):
  universe   launched or migrated <= 6h ago, reserve >= $40k, 5m volume >= $25k
  holders    >= 300, and growing since the previous token read (if two reads exist)
  rug check  top-10 holders < 35%, no mint authority, no freeze authority,
             LP locked/burned (locked_liquidity_percentage >= 90) -- see LOCK_UNKNOWN
  trigger    5m volume > 5x the 1h average per 5m; buys / (buys + sells) in 5m > 70%
  skip       price up > 300% in the last hour
  window     23:00-07:00 Central (05:00-13:00 UTC)
UNTESTED: 3+ of 40 smart-money wallets buying in 10 min, KOL wallets, dev wallet < 5%,
bundled launch, honeypot sell simulation. Nothing below assumes they would have helped.

Exit model, from GeckoTerminal 1-minute OHLCV after the signal (bucket keys are STARTS; entry is
the open of the first bucket starting >= signal time + LATENCY):
  entry      open x (1 + 2.5%) slippage (the prompt's max, which MEV takes), split in 2 parts
  costs      AMM fee 0.25% each way, priority fee + tip $0.05 per swap, exit slippage 1%
  take profit 40% at 2x, 30% at 4x, the rest on a 25% trailing stop from the peak
  hard stop  -12%; time stop 25 minutes; when a bucket touches both a stop and a target,
             the STOP is assumed first (the conservative order)
  gaps       a stop fills at the bucket's LOW when the low is through it, never at the stop
  rug        reserve falls > 70% between snapshots, or price -90% from entry: the remainder
             is worth zero (sells into a pulled pool fail)
Reported separately: win rate, payout multiple (mean exit / entry), profit per $1, rug share.

Run:  python3 -I meme_score.py --rec DIR_OF_ARTIFACTS [--fetch] --out out/score.txt
"""
import argparse, glob, gzip, json, math, os, statistics as st, sys, time, urllib.request, urllib.error
from collections import defaultdict

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import meme_rec as R   # noqa: E402

R.ALLOWED = R.ALLOWED + ("/networks/solana/pools/",)
SLIP_IN, SLIP_OUT, AMM, PRIO = 0.025, 0.01, 0.0025, 0.05
LATENCY = 30
TP = ((2.0, 0.40), (4.0, 0.30))
TRAIL, STOP, TIME_STOP = 0.25, -0.12, 25 * 60
STAKE = 20.0


def rows(pattern):
    for p in sorted(glob.glob(pattern, recursive=True)):
        with gzip.open(p, "rt") as fo:
            for line in fo:
                try:
                    yield json.loads(line)
                except ValueError:
                    continue


def night(ts):
    h = time.gmtime(ts).tm_hour
    return 5 <= h < 13


STAGES = ("universe", "night", "fields", "trigger", "not_pumped", "lock", "token_read",
          "holders_top10", "authorities", "holders_growing")


def signals(pools, tokens, lock_unknown_ok, funnel=None, token_rules=True, trigger=True):
    """First qualifying snapshot per pool. tokens: token -> sorted [(ts, row)].
    funnel: optional dict stage -> set of pool addrs that reached that stage on some snapshot."""
    out, done = [], set()
    f = funnel if funnel is not None else defaultdict(set)

    def hit(stage, a):
        f[stage].add(a)

    for p in sorted(pools, key=lambda r: r["ts"]):
        a = p.get("addr")
        if not a or a in done or not R.universe(p, p["ts"]):
            continue
        hit("universe", a)
        if not night(p["ts"]):
            continue
        hit("night", a)
        h1 = p.get("vol_h1")
        b, s = p.get("buys_m5"), p.get("sells_m5")
        if h1 is None or not b or s is None:
            continue
        hit("fields", a)
        if trigger and not (p["vol_m5"] > 5 * h1 / 12 and b / (b + s) > 0.70):
            continue
        hit("trigger", a)
        if (p.get("chg_h1") or 0) > 300:
            continue
        hit("not_pumped", a)
        lk = p.get("locked")
        if lk is None and not lock_unknown_ok:
            continue
        if lk is not None and lk < 90:
            continue
        hit("lock", a)
        if not token_rules:
            done.add(a)
            out.append(p)
            continue
        tr = [t for ts_, t in tokens.get(p.get("token"), []) if ts_ <= p["ts"] and p["ts"] - ts_ <= 900]
        if not tr:
            continue
        hit("token_read", a)
        t = tr[-1]
        if (t.get("holders") or 0) < 300 or t.get("top10") is None or t["top10"] >= 35:
            continue
        hit("holders_top10", a)
        if t.get("mint_auth") not in (None, "no", "") or t.get("freeze_auth") not in (None, "no", ""):
            continue
        hit("authorities", a)
        prev = [x for ts_, x in tokens.get(p["token"], []) if ts_ < p["ts"] - 120]
        if len(prev) >= 1 and (prev[-1].get("holders") or 0) >= t["holders"]:
            continue
        hit("holders_growing", a)
        done.add(a)
        out.append(p)
    return out


def simulate(candles, t0, reserves=()):
    """candles: sorted [(start, o, h, l, c)]. reserves: [(ts, reserve)] for the rug test.
    Returns dict(exit_value per $1 staked, rugged, held_s)."""
    c = [x for x in candles if x[0] >= t0 + LATENCY]
    if not c:
        return None
    entry = c[0][1] * (1 + SLIP_IN)
    left, value, peak, tp_i = 1.0, 0.0, entry, 0
    r0 = next((r for ts_, r in reserves if ts_ <= c[0][0]), None)
    for k, o, h, l, cl in c:
        if k - c[0][0] > TIME_STOP:
            value += left * o / entry * (1 - SLIP_OUT)
            return {"x": value, "rug": False, "held": k - c[0][0]}
        rv = [r for ts_, r in reserves if k <= ts_ < k + 60]
        if (r0 and rv and min(rv) < 0.3 * r0) or l <= entry * 0.10:
            return {"x": value, "rug": True, "held": k - c[0][0]}
        stop = max(entry * (1 + STOP), peak * (1 - TRAIL) if tp_i >= len(TP) else 0)
        if l <= stop:   # stop first, filled at the worse of stop and low
            value += left * min(stop, max(l, 0)) / entry * (1 - SLIP_OUT) if o > stop else left * o / entry * (1 - SLIP_OUT)
            return {"x": value, "rug": False, "held": k - c[0][0]}
        while tp_i < len(TP) and h >= entry * TP[tp_i][0]:
            value += TP[tp_i][1] * TP[tp_i][0] * (1 - SLIP_OUT)
            left -= TP[tp_i][1]
            tp_i += 1
        peak = max(peak, h)
    value += left * c[-1][4] / entry * (1 - SLIP_OUT)
    return {"x": value, "rug": False, "held": c[-1][0] - c[0][0]}


MAX_X = 20.0          # exit value per $1: above this the candles, not the trade, are wrong
MAX_ENTRY_GAP = 180   # first 1-minute bucket must start within 3 min of signal + latency
PRICE_BAND = (0.5, 2.0)


def entry_sane(candles, t0, ref_price):
    """(ok, reason). GeckoTerminal omits minutes with no trades, so the first bucket after a
    signal can be hours later; and a single bad print can make the entry price near zero.
    Both turned a random control into +30,000% per $1 on the first run (2026-12-04)."""
    c = [x for x in candles if x[0] >= t0 + LATENCY]
    if not c:
        return False, "no candle after the signal"
    if c[0][0] - (t0 + LATENCY) > MAX_ENTRY_GAP:
        return False, "first candle too late"
    if not ref_price or ref_price <= 0:
        return False, "no recorded price"
    r = c[0][1] / ref_price
    if not PRICE_BAND[0] <= r <= PRICE_BAND[1]:
        return False, "entry candle far from the recorded price"
    return True, ""


def net(x, stake=STAKE):
    """Per $1 after AMM fees each way and priority fees on 2 entries + up to 3 exits."""
    return x * (1 - AMM) * (1 - AMM) - 5 * PRIO / stake


def boot_day(byday, n=4000, seed=7):
    """byday: day -> [profit per $1]. Mean per trade, CI resampling whole days."""
    import random
    ks = sorted(byday)
    allv = [x for k in ks for x in byday[k]]
    rnd = random.Random(seed)
    sims = []
    for _ in range(n):
        pick = [x for _ in ks for x in byday[rnd.choice(ks)]]
        sims.append(st.mean(pick))
    sims.sort()
    return st.mean(allv), sims[int(0.025 * n)], sims[int(0.975 * n) - 1]


def fetch_ohlcv(cl, addr, t0):
    r = cl.get(f"/networks/solana/pools/{addr}/ohlcv/minute",
               {"aggregate": 1, "before_timestamp": t0 + 3 * 3600, "limit": 300, "currency": "usd"})
    lst = (((r or {}).get("data") or {}).get("attributes") or {}).get("ohlcv_list") or []
    return sorted((int(x[0]), float(x[1]), float(x[2]), float(x[3]), float(x[4])) for x in lst)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--rec", required=True)
    ap.add_argument("--cache", default=os.path.join(HERE, "ohlcv_cache.json"))
    ap.add_argument("--fetch", action="store_true")
    a = ap.parse_args()
    pools = list(rows(os.path.join(a.rec, "**", "pools.jsonl.gz")))
    toks = defaultdict(list)
    for t in rows(os.path.join(a.rec, "**", "tokens.jsonl.gz")):
        toks[t["token"]].append((t["ts"], t))
    for v in toks.values():
        v.sort(key=lambda x: x[0])
    res = defaultdict(list)
    for p in pools:
        if p.get("reserve") is not None:
            res[p["addr"]].append((p["ts"], p["reserve"]))
    days = sorted({time.strftime("%Y-%m-%d", time.gmtime(p["ts"])) for p in pools})
    print(f"rows {len(pools)} pools {len(res)} token reads {sum(map(len, toks.values()))} days {days}")
    uni = {p["addr"] for p in pools if R.universe(p, p["ts"])}
    print(f"pools ever in the prompt's universe: {len(uni)}")
    utok = {p.get("token") for p in pools if p["addr"] in uni}
    print(f"their tokens with any holder/authority read: {sum(1 for t in utok if t in toks)} of {len(utok)}")
    for k in ("vol_h1", "buys_m5", "sells_m5", "chg_h1", "locked"):
        n = sum(1 for p in pools if p["addr"] in uni and p.get(k) is None)
        print(f"  universe snapshots missing {k}: {n}")
    cache = json.load(open(a.cache)) if os.path.exists(a.cache) else {}
    cl = R.Client() if a.fetch else None
    variants = (
        ("LP lock required", dict(lock_unknown_ok=False)),
        ("LP lock unknown allowed", dict(lock_unknown_ok=True)),
        # The recorder read holders/top-10/authorities for too few tokens to meet any trigger, so
        # these two test only the part of the prompt the data reaches, and say so.
        ("TRIGGER ONLY (holder, top-10, authority rules NOT applied: no reads)",
         dict(lock_unknown_ok=True, token_rules=False)),
        ("CONTROL: night-window universe pools, no trigger (random 120, seed 7)",
         dict(lock_unknown_ok=True, token_rules=False, trigger=False)),
    )
    for label, kw in variants:
        fun = defaultdict(set)
        sig = signals(pools, toks, funnel=fun, **kw)
        if not kw.get("trigger", True):
            rnd = __import__("random").Random(7)
            sig = rnd.sample(sig, min(120, len(sig)))
        print(f"\n{label} funnel (distinct pools reaching each stage on any snapshot): "
              + ", ".join(f"{k} {len(fun[k])}" for k in STAGES))
        out, refused = [], defaultdict(int)
        for p in sig:
            key = f"{p['addr']}:{p['ts']}"
            if key not in cache and cl:
                cache[key] = fetch_ohlcv(cl, p["addr"], p["ts"])
            cs = cache.get(key)
            if not cs:
                continue
            ok, why = entry_sane([tuple(x) for x in cs], p["ts"], p.get("price"))
            if not ok:
                refused[why] += 1
                continue
            s = simulate([tuple(x) for x in cs], p["ts"], sorted(res[p["addr"]]))
            if s and s["x"] > MAX_X:
                refused["exit above the sanity ceiling"] += 1
                print(f"  REFUSED {p['addr']} x={s['x']:.1f}: above {MAX_X}x, a $20 stake cannot "
                      f"take that out of a ${p.get('reserve') or 0:,.0f} pool in 25 minutes")
                continue
            if s:
                out.append((p, s))
        print(f"\n{label}: signals {len(sig)}, simulated {len(out)}, refused {dict(refused)}")
        if not out:
            continue
        days_all = sorted({time.strftime("%Y-%m-%d", time.gmtime(p["ts"])) for p, _ in out})
        cut = days_all[: max(1, int(len(days_all) * 0.6))]
        for stake in (STAKE, 5.0):
            for part, keep in (("all days", None), ("train (first 60% of days)", True),
                               ("holdout (the rest)", False)):
                sel = [(p, s) for p, s in out if keep is None or
                       (time.strftime("%Y-%m-%d", time.gmtime(p["ts"])) in cut) == keep]
                if not sel:
                    print(f"  ${stake:.0f} {part}: no trades")
                    continue
                xs = [net(s["x"], stake) for _, s in sel]
                win = sum(x > 1 for x in xs) / len(xs)
                rug = sum(s["rug"] for _, s in sel) / len(sel)
                byday = defaultdict(list)
                for (p, s), x in zip(sel, xs):
                    byday[time.strftime("%Y-%m-%d", time.gmtime(p["ts"]))].append(x - 1)
                ev, lo, hi = boot_day(byday)
                print(f"  ${stake:.0f} {part}: n={len(xs)} days={len(byday)} win {win:.0%}  "
                      f"multiple {st.mean(xs):.3f} (median {st.median(xs):.3f})  profit per $1 {ev:+.3f} [{lo:+.3f}, {hi:+.3f}]  "
                      f"rugged {rug:.0%}  median hold {st.median(s['held'] for _, s in sel) / 60:.0f} min")
        byday = defaultdict(list)
        for p, s in out:
            byday[time.strftime("%Y-%m-%d", time.gmtime(p["ts"]))].append(net(s["x"]) - 1)
        for d, v in sorted(byday.items()):
            print(f"    {d}: n={len(v)} per $1 {st.mean(v):+.3f}")
    json.dump(cache, open(a.cache, "w"))


if __name__ == "__main__":
    main()
