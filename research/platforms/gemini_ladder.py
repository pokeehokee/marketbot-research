"""P1: does the Kalshi deep-ITM ladder's trade pay on Gemini's hourly BTC strikes?

Pre-registered before any outcome was read (2026-12-04), mirroring the live Kalshi ladder:
  universe   settled Gemini BTC 'above' contracts (hourly events, Lukka index), deduped by symbol
  entry      the FIRST recorded listing snapshot (every ~10 min) whose lead to the contract's
             expiry is inside [300, 3000] s and whose deep-side BID is inside [0.90, 0.96]
  side       YES when the YES bid is in band (pay the YES bid); NO when the NO bid, which is
             1 - YES ask (`sell_no` in the listing), is in band (pay that)
  price      we are a maker resting at the bid, so the entry price IS the bid; Gemini waives
             maker fees until 2026-12-31, so fee = 0 (reported again with a 1c/contract fee
             as a stress line, because the waiver ends)
  outcome    the contract's own resolution from Gemini's settled listing; never derived
  skip hours the live ladder skips 03, 10, 21 and 23 ET closes; reported with and without
Pass bar (the repo's): >= 30 lost contracts, loss ratio <= 0.90 counted in CONTRACTS, EV 95%
interval clustered by expiry DAY above zero, both halves of the days positive.

Fill diagnostic: trades are recorded only for the 120 soonest-expiring crypto symbols per run,
so a missing print can mean "not recorded". For symbols that HAVE prints, a YES bid at p is
touched by a taker SELL at <= p, a NO bid at q by a taker BUY of YES at >= 1 - q, after the
entry snapshot and before expiry. Queue position is not modelled, so "touched" is an upper bound
on fills. Population EV vs touched-only EV is the adverse-selection read.

Run:  python3 -I gemini_ladder.py --dir DIR_WITH_RELEASE_ASSETS
"""
import argparse, csv, glob, gzip, os, random, statistics as st
from collections import defaultdict
from datetime import datetime, timezone, timedelta

BAND = (0.90, 0.96)
TTC = (300, 3000)
SKIP_ET = {3, 10, 21, 23}
ET = timezone(timedelta(hours=-5))   # EST throughout the sample (Nov 26 - Dec), no DST change


def ts(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()


def fnum(s):
    try:
        return float(s)
    except (TypeError, ValueError):
        return None


def read(pattern):
    for p in sorted(glob.glob(pattern)):
        with gzip.open(p, "rt") as fo:
            yield from csv.DictReader(fo)


def is_btc_hourly(r):
    return r.get("category") == "Crypto" and r["event"].startswith("BTC") and r.get("strike_type") == "above"


def deep_side(bid, ask):
    """(side, price) for the deep-ITM side a maker would bid, or None."""
    if bid is not None and BAND[0] <= bid <= BAND[1]:
        return ("yes", bid)
    if ask is not None and BAND[0] <= round(1 - ask, 4) <= BAND[1]:
        return ("no", round(1 - ask, 4))
    return None


def entries(snaps):
    """snaps: symbol -> [(t, exp, bid, ask)]. First qualifying snapshot per symbol."""
    out = {}
    for sym, v in snaps.items():
        for t, exp, bid, ask in sorted(v, key=lambda x: x[0]):
            lead = exp - t
            if not TTC[0] <= lead <= TTC[1]:
                continue
            d = deep_side(bid, ask)
            if d:
                out[sym] = dict(t=t, exp=exp, side=d[0], p=d[1], lead=lead)
                break
    return out


def touched(e, prints):
    """prints: [(t, price, taker)] for this symbol."""
    for t, px, tk in prints:
        if not e["t"] <= t <= e["exp"]:
            continue
        if e["side"] == "yes" and tk == "sell" and px <= e["p"] + 1e-9:
            return True
        if e["side"] == "no" and tk == "buy" and px >= 1 - e["p"] - 1e-9:
            return True
    return False


def boot(rows, n=4000, seed=7):
    """rows: [(day, pnl_sum, contracts)] -> (ev, lo, hi) per contract, resampling days."""
    days = defaultdict(lambda: [0.0, 0])
    for d, p, c in rows:
        days[d][0] += p
        days[d][1] += c
    ks = list(days)
    tot = sum(days[k][0] for k in ks) / max(1, sum(days[k][1] for k in ks))
    rnd = random.Random(seed)
    sims = []
    for _ in range(n):
        pick = [days[rnd.choice(ks)] for _ in ks]
        c = sum(x[1] for x in pick)
        sims.append(sum(x[0] for x in pick) / c if c else 0.0)
    sims.sort()
    return tot, sims[int(0.025 * n)], sims[int(0.975 * n) - 1]


def report(name, rows, fee=0.0):
    """rows: [dict(day, p, won, et_hour)] one contract each."""
    if not rows:
        print(f"{name}: no entries")
        return
    pnl = [(r["day"], (1 - r["p"] if r["won"] else -r["p"]) - fee, 1) for r in rows]
    lost = sum(not r["won"] for r in rows)
    implied = sum(1 - r["p"] for r in rows)
    ev, lo, hi = boot(pnl)
    days = sorted({r["day"] for r in rows})
    half = days[: len(days) // 2], days[len(days) // 2:]
    hv = []
    for h in half:
        s = [x for x in pnl if x[0] in h]
        hv.append(sum(x[1] for x in s) / len(s) * 100 if s else float("nan"))
    print(f"{name}: n={len(rows)} days={len(days)} lost={lost} implied={implied:.1f} "
          f"ratio={lost / implied if implied else float('nan'):.2f} "
          f"EV={ev * 100:+.2f}c [{lo * 100:+.2f}, {hi * 100:+.2f}] halves {hv[0]:+.2f}c / {hv[1]:+.2f}c "
          f"per day {sum(x[1] for x in pnl) / len(days):+.2f} $/contract-lot")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", required=True)
    a = ap.parse_args()
    snaps = defaultdict(list)
    for r in read(os.path.join(a.dir, "gemini-*.csv.gz")):
        if not is_btc_hourly(r):
            continue
        snaps[r["symbol"]].append((ts(r["ts"]), ts(r["contract_expiry"]), fnum(r["bid"]), fnum(r["ask"])))
    res = {}
    for r in read(os.path.join(a.dir, "gemini_settled-*.csv.gz")):
        if r["event"].startswith("BTC") and r.get("strike_type") == "above" and r["resolution"] in ("yes", "no"):
            res[r["symbol"]] = r["resolution"]
    prints = defaultdict(list)
    seen = set()
    for r in read(os.path.join(a.dir, "gemini_trades-*.csv.gz")):
        if r["tid"] in seen:
            continue
        seen.add(r["tid"])
        prints[r["symbol"]].append((int(r["timestampms"]) / 1000, float(r["price"]), r["taker"]))
    ent = entries(snaps)
    print(f"BTC hourly symbols seen {len(snaps)}, settled with a resolution {len(res)}, "
          f"with a ladder entry {len(ent)}, entry AND resolution {sum(s in res for s in ent)}")
    rows = []
    for sym, e in ent.items():
        if sym not in res:
            continue
        et = datetime.fromtimestamp(e["exp"], ET).hour
        rows.append(dict(sym=sym, day=datetime.fromtimestamp(e["exp"], timezone.utc).strftime("%Y-%m-%d"),
                         p=e["p"], side=e["side"], won=(res[sym] == e["side"]), et_hour=et,
                         rec=sym in prints, touch=touched(e, prints.get(sym, []))))
    live = [r for r in rows if r["et_hour"] not in SKIP_ET]
    report("ladder config (skip 3/10/21/23 ET), fee 0", live)
    report("same, 1c/contract maker fee (after the waiver)", live, fee=0.01)
    report("all hours, fee 0", rows)
    for s in ("yes", "no"):
        report(f"  side {s}", [r for r in live if r["side"] == s])
    for lo, hi in ((0.90, 0.92), (0.92, 0.94), (0.94, 0.955), (0.955, 0.961)):
        report(f"  band {lo:.3f}-{hi:.3f}", [r for r in live if lo <= r["p"] < hi])
    rec = [r for r in live if r["rec"]]
    tch = [r for r in rec if r["touch"]]
    print(f"\nfill diagnostic: {len(rec)} of {len(live)} entries have recorded prints; "
          f"{len(tch)} touched ({len(tch) / len(rec):.0%} of recorded)" if rec else "\nno prints recorded")
    report("  touched only (fills, queue ignored)", tch)
    report("  recorded but untouched", [r for r in rec if not r["touch"]])
    by_ev = defaultdict(int)
    for r in live:
        by_ev[r["sym"].split("-")[1]] += 1
    print(f"entries per event-hour: median {st.median(by_ev.values()) if by_ev else 0}, "
          f"max {max(by_ev.values()) if by_ev else 0}, event-hours {len(by_ev)}")


if __name__ == "__main__":
    main()
