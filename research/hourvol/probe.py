"""What the two studies can reach, before either is run. Prints facts, scores nothing."""
import calendar, sys, time, os
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import net  # noqa: E402


def ts(s):
    return calendar.timegm(time.strptime(s[:19] + "Z", "%Y-%m-%dT%H:%M:%SZ"))


def main():
    p, e = net.get("kalshi", "/historical/cutoff"); print("cutoff", p, e)
    for s in ("KXINX", "KXINXU", "KXINXD", "KXINXY", "KXBTCD"):
        p, e = net.get("kalshi", f"/series/{s}")
        ser = (p or {}).get("series") or {}
        print(s, e, {k: ser.get(k) for k in ("title", "frequency", "fee_type", "fee_multiplier", "settlement_sources")})
    rows, err = net.pages("/series", "series", {"limit": 1000})
    for r in rows:
        blob = " ".join(str(r.get(k) or "") for k in ("ticker", "title"))
        if "S&P" in blob or "INX" in r.get("ticker", "") or "SPX" in blob:
            print("  series", r.get("ticker"), r.get("frequency"), r.get("fee_type"), r.get("fee_multiplier"), r.get("title"))
    for s in ("KXINX", "KXINXU"):
        for path in ("/markets", "/historical/markets"):
            q = {"series_ticker": s, "limit": 1000}
            if path == "/markets":
                q["status"] = "settled"
            ms, err = net.pages(path, "markets", q, cap=60)
            closes = sorted(ts(m["close_time"]) for m in ms if m.get("close_time"))
            ev = {m.get("event_ticker") for m in ms}
            print(s, path, len(ms), "markets", len(ev), "events", err,
                  time.strftime("%Y-%m-%d", time.gmtime(closes[0])) if closes else None,
                  time.strftime("%Y-%m-%d", time.gmtime(closes[-1])) if closes else None)
            if ms:
                m = ms[len(ms) // 2]
                print("   sample", {k: m.get(k) for k in ("ticker", "event_ticker", "strike_type", "floor_strike", "cap_strike",
                                                       "open_time", "close_time", "result", "expiration_value", "yes_sub_title")})
                for cpath in (f"/series/{s}/markets/{m['ticker']}/candlesticks", f"/historical/markets/{m['ticker']}/candlesticks"):
                    c1 = ts(m["close_time"])
                    d, e = net.get("kalshi", cpath, {"start_ts": c1 - 6 * 3600, "end_ts": c1, "period_interval": 1})
                    cs = (d or {}).get("candlesticks") or []
                    print("   candles", cpath.split("/")[1], e, len(cs), cs[len(cs) // 2] if cs else None)
    # KXBTCD: candles for a market ~45 and ~10 days old
    for back in (10, 45, 90):
        hi = int(time.time()) - back * 86400
        q = {"series_ticker": "KXBTCD", "limit": 50, "min_close_ts": hi - 7200, "max_close_ts": hi}
        for path in ("/markets", "/historical/markets"):
            if path == "/markets":
                q["status"] = "settled"
            else:
                q.pop("status", None)
            d, e = net.get("kalshi", path, q)
            ms = (d or {}).get("markets") or []
            print("KXBTCD", back, "days back", path, e, len(ms))
            if ms:
                m = ms[0]; c1 = ts(m["close_time"])
                for cpath in (f"/series/KXBTCD/markets/{m['ticker']}/candlesticks", f"/historical/markets/{m['ticker']}/candlesticks"):
                    d2, e2 = net.get("kalshi", cpath, {"start_ts": c1 - 3600, "end_ts": c1, "period_interval": 1})
                    cs = (d2 or {}).get("candlesticks") or []
                    print("   candles", cpath.split("/")[1], e2, len(cs), cs[-1] if cs else None)
    # Coinbase depth
    for back in (30, 200, 400):
        t = int(time.time()) - back * 86400
        d, e = net.get("coinbase", "/products/BTC-USD/candles", {"granularity": 60, "start": t, "end": t + 300 * 60})
        print("coinbase", back, "days back", e, len(d or []), (d or [None])[0])
    for host in ("yahoo", "yahoo2"):
        for sym in ("^GSPC", "SPY", "ES=F"):
            for iv, rg in (("60m", "730d"), ("5m", "60d"), ("1m", "7d")):
                d, e = net.get(host, f"/v8/finance/chart/{sym}", {"interval": iv, "range": rg})
                r = (((d or {}).get("chart") or {}).get("result") or [None])[0]
                t = (r or {}).get("timestamp") or []
                print(host, sym, iv, rg, e, len(t), time.strftime("%Y-%m-%d %H:%M", time.gmtime(t[0])) if t else None,
                      time.strftime("%Y-%m-%d %H:%M", time.gmtime(t[-1])) if t else None,
                      ((r or {}).get("meta") or {}).get("exchangeTimezoneName"))
        if host == "yahoo":
            break


if __name__ == "__main__":
    main()
