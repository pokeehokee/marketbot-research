"""P6 revisited: the deep-ITM ladder on Polymarket US's hourly BTC 'above' markets.

P6 was closed on 2026-11-25 because the gateway listed no BTC markets. By 2026-12-03 it lists an
hourly ladder (`cpc-btc-above-hr-YYYY-MM-DD-HHMMz-STRIKE`), recorded every ~10 minutes in
pm_us_books (the 150 soonest-ending markets). Same pre-registered rules as gemini_ladder.py:
  entry   first snapshot with lead to the hour in [300, 3000] s and a deep-side bid in
          [0.90, 0.96]. Long bid = best bid; short bid = 1 - best offer (offers sell the long).
  price   maker at the bid; PM US makers pay nothing (taker 0.0695 C p (1-p) is not paid)
  outcome the market's own settlement from GET /v1/markets/{slug}/settlement, never derived
Touch diagnostic: PM US has no public trades. Later snapshots of the same market carry
stats.lastTradePx / lowPx / highPx with their set times, so a long bid at p counts as touched
when a later snapshot shows a trade at <= p set after entry (last trade, or a new session low);
a short bid at q when one shows >= 1 - q (last trade, or a new session high). Trades between
snapshots that are neither the last nor a new extreme are invisible, so this UNDER-counts
touches, and queue position is ignored, so it OVER-counts fills.

Run (CI only, the gateway is not reachable from a sandbox):
  python3 -I pmus_ladder.py --dir DIR_WITH_pm_us_books --cache settle.json
"""
import argparse, csv, glob, gzip, json, os, random, re, sys, time
from collections import defaultdict
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import gemini_ladder as G  # noqa: E402

csv.field_size_limit(1 << 30)
SLUG = re.compile(r"^cpc-btc-above-hr-(\d{4})-(\d\d)-(\d\d)-(\d\d)(\d\d)z-(\d+)$")
GATE = "https://gateway.polymarket.us/v1/markets"


def close_of(slug):
    m = SLUG.match(slug)
    if not m:
        return None
    y, mo, d, h, mi, _ = (int(x) for x in m.groups())
    return datetime(y, mo, d, h, mi, tzinfo=timezone.utc).timestamp()


def px(x):
    try:
        return float((x or {}).get("value"))
    except (TypeError, ValueError):
        return None


def tsec(s):
    if not s:
        return None
    s = re.sub(r"(\.\d{6})\d*", r"\1", s)
    return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()


def parse(raw):
    md = (json.loads(raw) or {}).get("marketData") or {}
    bids = [px(b.get("px")) for b in md.get("bids") or [] if px(b.get("px")) is not None]
    offs = [px(b.get("px")) for b in md.get("offers") or [] if px(b.get("px")) is not None]
    st = md.get("stats") or {}
    return dict(bid=max(bids) if bids else None, ask=min(offs) if offs else None,
                last=px(st.get("lastTradePx")), last_t=tsec(st.get("lastTradeSetTime")),
                low=px(st.get("lowPx")), low_t=tsec(st.get("lowSetTime")),
                high=px(st.get("highPx")), high_t=tsec(st.get("highSetTime")))


def touched(e, later):
    for s in later:
        if e["side"] == "yes":
            if s["last"] is not None and s["last_t"] and s["last_t"] > e["t"] and s["last"] <= e["p"] + 1e-9:
                return True
            if s["low"] is not None and s["low_t"] and s["low_t"] > e["t"] and s["low"] <= e["p"] + 1e-9:
                return True
        else:
            lim = 1 - e["p"] - 1e-9
            if s["last"] is not None and s["last_t"] and s["last_t"] > e["t"] and s["last"] >= lim:
                return True
            if s["high"] is not None and s["high_t"] and s["high_t"] > e["t"] and s["high"] >= lim:
                return True
    return False


def winner(js):
    """'yes' if the long side settled at 1, 'no' at 0, None if not readable. The gateway answers
    {"slug": ..., "settlement": 0|1} (read 2026-12-04); a nested price shape is also accepted."""
    if isinstance(js, dict) and isinstance(js.get("settlement"), (int, float, str)) \
            and not isinstance(js.get("settlement"), bool):
        try:
            v = float(js["settlement"])
        except ValueError:
            v = None
        if v is not None:
            return "yes" if v >= 0.99 else "no" if v <= 0.01 else None
    found = []

    def walk(o, path=""):
        if isinstance(o, dict):
            for k, v in o.items():
                walk(v, path + "." + k)
        elif isinstance(o, list):
            for i, v in enumerate(o):
                walk(v, path + f"[{i}]")
        else:
            if "settle" in path.lower() and ("value" in path.lower() or "px" in path.lower() or "price" in path.lower()):
                try:
                    found.append(float(o))
                except (TypeError, ValueError):
                    pass
    walk(js)
    for v in found:
        if v >= 0.99:
            return "yes"
        if v <= 0.01:
            return "no"
    return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", required=True)
    ap.add_argument("--cache", default="pmus_settle.json")
    ap.add_argument("--no-fetch", action="store_true")
    ap.add_argument("--budget-s", type=float, default=2700,
                    help="stop reading settlements after this long; the cache resumes next run")
    a = ap.parse_args()
    snaps = defaultdict(list)
    for p in sorted(glob.glob(os.path.join(a.dir, "pm_us_books-*.csv.gz"))):
        with gzip.open(p, "rt") as fo:
            for r in csv.DictReader(fo):
                c = close_of(r["slug"])
                if c is None:
                    continue
                try:
                    s = parse(r["raw"])
                except ValueError:
                    continue
                s["t"] = float(r["fetched"])
                snaps[r["slug"]].append(s)
    ent = {}
    for slug, v in snaps.items():
        v.sort(key=lambda s: s["t"])
        c = close_of(slug)
        for i, s in enumerate(v):
            if not G.TTC[0] <= c - s["t"] <= G.TTC[1]:
                continue
            d = G.deep_side(s["bid"], s["ask"])
            if d:
                ent[slug] = dict(t=s["t"], exp=c, side=d[0], p=d[1], later=v[i + 1:])
                break
    print(f"hourly BTC markets recorded {len(snaps)}, with a ladder entry {len(ent)}", flush=True)
    cache = json.load(open(a.cache)) if os.path.exists(a.cache) else {}
    if not a.no_fetch:
        import probe as P
        shown = 0
        fetched = 0
        t_start = time.time()
        order = sorted(ent)
        random.Random(7).shuffle(order)   # a partial read is a random sample, not the first days
        for slug in order:
            if slug in cache and cache[slug] is not None:
                continue
            if time.time() - t_start > a.budget_s:
                print(f"  time budget reached after {fetched} reads; re-run to read the rest", flush=True)
                break
            try:
                js = P.get(f"{GATE}/{slug}/settlement")
            except RuntimeError as e:
                js = {"error": str(e)[:120]}
            if shown < 3:
                print("settlement sample", slug, json.dumps(js)[:600], flush=True)
                shown += 1
            cache[slug] = js
            fetched += 1
            if fetched % 200 == 0:   # checkpoint, so a job timeout resumes instead of starting over
                json.dump(cache, open(a.cache, "w"))
                print(f"  settlements read {fetched}", flush=True)
        json.dump(cache, open(a.cache, "w"))
    rows = []
    unread = 0
    for slug, e in ent.items():
        w = winner(cache.get(slug))
        if w is None:
            unread += 1
            continue
        et = datetime.fromtimestamp(e["exp"], G.ET).hour
        rows.append(dict(sym=slug, day=datetime.fromtimestamp(e["exp"], timezone.utc).strftime("%Y-%m-%d"),
                         p=e["p"], side=e["side"], won=(w == e["side"]), et_hour=et, rec=True,
                         touch=touched(e, e["later"])))
    print(f"settlement readable for {len(rows)}, unreadable {unread}")
    # Control: the settlement must agree with the market's own last quote before close. A side
    # convention flipped (1 meaning NO) would show up here as near-total disagreement.
    agree = n = 0
    for slug, e in ent.items():
        w = winner(cache.get(slug))
        last = [x for x in snaps[slug] if x["bid"] is not None and x["ask"] is not None
                and e["exp"] - x["t"] <= 900]
        if w is None or not last:
            continue
        mid = (last[-1]["bid"] + last[-1]["ask"]) / 2
        if mid >= 0.85 or mid <= 0.15:
            n += 1
            agree += (mid >= 0.85) == (w == "yes")
    print(f"control: settlement agrees with the last quote inside 15 min in {agree} of {n}")
    if n and agree / n < 0.95:
        print("REFUSING to score: the settlement convention does not match the books")
        return
    live = [r for r in rows if r["et_hour"] not in G.SKIP_ET]
    G.report("ladder config (skip 3/10/21/23 ET), maker fee 0", live)
    G.report("all hours", rows)
    for s in ("yes", "no"):
        G.report(f"  side {s}", [r for r in live if r["side"] == s])
    tch = [r for r in live if r["touch"]]
    print(f"\ntouch diagnostic: {len(tch)} of {len(live)} entries seen touched ({len(tch) / max(1, len(live)):.0%})")
    G.report("  touched (fills, queue ignored)", tch)
    G.report("  not seen touched", [r for r in live if not r["touch"]])


if __name__ == "__main__":
    main()
