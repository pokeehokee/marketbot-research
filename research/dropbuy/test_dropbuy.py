"""Tests for the B-01F rule and scorer (stdlib unittest, no network)."""
import os, sys, unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import net  # noqa: E402
import rule as R  # noqa: E402
import drop_buy as D  # noqa: E402

C = 1_800_000_000 - 1_800_000_000 % 3600   # a top of the hour


def candle(end, yb, ya, ybl=None, yah=None):
    return [end, yb, ya, yb if ybl is None else ybl, ya if yah is None else yah]


class Prices(unittest.TestCase):
    def test_empty_side_is_missing_not_a_price(self):
        for v in (0.0, 1.0, None, "0.0000", "1.0000"):
            self.assertIsNone(R._price(v))

    def test_no_side_is_derived_from_the_yes_book(self):
        c = candle(C - 600, 0.04, 0.06, 0.03, 0.08)
        self.assertAlmostEqual(R.side_bid(c, "no"), 0.94)
        self.assertAlmostEqual(R.side_ask(c, "no"), 0.96)
        self.assertAlmostEqual(R.side_ask_worst(c, "no"), 0.97)   # 1 - yes_bid low
        self.assertAlmostEqual(R.side_ask_worst(c, "yes"), 0.08)  # yes_ask high

    def test_taker_fee_is_per_order_and_rounds_up(self):
        self.assertAlmostEqual(R.taker_fee(7, 0.70), 0.11)   # 0.07*7*0.7*0.3 = 10.29c -> 11c
        self.assertAlmostEqual(R.taker_fee(7, 0.50), 0.13)   # 12.25c -> 13c
        self.assertAlmostEqual(R.taker_fee(1, 0.99), 0.01)

    def test_order_pnl(self):
        self.assertAlmostEqual(R.order_pnl(0.70, True), 7 * 0.30 - 0.11)
        self.assertAlmostEqual(R.order_pnl(0.70, False), -7 * 0.70 - 0.11)


class TheRule(unittest.TestCase):
    def path(self, bids, start=C - 2900, step=60, spread=0.02):
        return [candle(start + i * step, b, round(b + spread, 4)) for i, b in enumerate(bids)]

    def test_reference_is_the_first_in_band_bid_and_never_resets(self):
        cs = self.path([0.85, 0.93, 0.95, 0.80, 0.74, 0.70])
        e = R.entries(cs, C, "yes")
        self.assertEqual(e["ref"], 0.93)
        self.assertEqual(e["trig_bid"], 0.70)   # 0.93 - 0.20 = 0.73; 0.74 does not trigger

    def test_entry_is_the_next_candles_ask_not_the_trigger_candles(self):
        cs = self.path([0.94, 0.70, 0.66])
        e = R.entries(cs, C, "yes")
        self.assertEqual(e["trig_end"], C - 2840)
        self.assertEqual(e["entry_end"], C - 2780)
        self.assertAlmostEqual(e["ask"], 0.68)
        self.assertAlmostEqual(e["ask_same"], 0.72)

    def test_no_lookahead_reference_window(self):
        early = [candle(C - 3060, 0.95, 0.97)]            # ends before C-3000: not a reference
        late = [candle(C - 240, 0.95, 0.97)]              # ends after C-300: not a reference
        self.assertIsNone(R.entries(early + self.path([0.70]), C, "yes"))
        self.assertIsNone(R.entries(late, C, "yes"))

    def test_trigger_after_close_minus_120_is_ignored(self):
        cs = [candle(C - 1000, 0.95, 0.97), candle(C - 60, 0.50, 0.52)]
        self.assertIsNone(R.entries(cs, C, "yes"))

    def test_trigger_with_no_entry_candle_is_no_ask(self):
        cs = [candle(C - 1000, 0.95, 0.97), candle(C - 120, 0.70, 0.72)]
        e = R.entries(cs, C, "yes")
        self.assertIsNotNone(e)
        self.assertIsNone(e["ask"])

    def test_one_entry_per_market_the_earlier_side(self):
        cs = self.path([0.93, 0.70, 0.60])
        x = R.market_entry(cs, C)
        self.assertEqual(x["side"], "yes")

    def test_no_side_triggers(self):
        # yes bid 0.04/ask 0.06 -> NO bid 0.94; then yes ask 0.30 -> NO bid 0.70
        cs = [candle(C - 2000, 0.04, 0.06), candle(C - 1500, 0.20, 0.30), candle(C - 1440, 0.25, 0.35)]
        x = R.market_entry(cs, C)
        self.assertEqual(x["side"], "no")
        self.assertAlmostEqual(x["ask"], 0.75)

    def test_skip_hours_are_et(self):
        from datetime import datetime
        t = int(datetime(2026, 12, 8, 10, 0, tzinfo=R.ET).timestamp())
        self.assertTrue(R.skipped(t))
        self.assertFalse(R.skipped(t + 3600))


class Scoring(unittest.TestCase):
    def tr(self, ev, day, won, ask=0.70):
        return {"event": ev, "day": day, "won": won, "ask": ask, "pnl": R.order_pnl(ask, won)}

    def test_event_of(self):
        self.assertEqual(R.event_of("KXBTCD-26DEC0614-T44999.99"), "KXBTCD-26DEC0614")

    def test_cr1_matches_a_hand_case(self):
        r, lo, hi, g = R.cr1([("a", 1.0, 1), ("b", -1.0, 1), ("c", 3.0, 1)])
        self.assertAlmostEqual(r, 1.0)
        self.assertEqual(g, 3)
        se = ((3 / 2) * ((0) ** 2 + (-2) ** 2 + (2) ** 2) / 9) ** 0.5
        self.assertAlmostEqual(hi - r, R.Z95 * se)

    def test_halves_embargo_one_day(self):
        days = [f"2026-12-{d:02d}" for d in range(1, 11)]
        self.assertEqual(R.halves(days), ("2026-12-05", "2026-12-07"))

    def test_losing_print_sums_the_event(self):
        t = [self.tr("A", "d1", False), self.tr("A", "d1", True), self.tr("B", "d1", True)]
        # A: -4.90-0.11 + 2.10-0.11 < 0
        self.assertEqual(R.losing_prints(t), 1)

    def test_not_yet_before_the_bar(self):
        t = [self.tr(f"E{i}", f"2026-12-{7 + i % 5:02d}", i % 3 == 0) for i in range(40)]
        state, why, st = R.verdict(t, "2026-12-20")
        self.assertEqual(state, "NOT YET")

    def test_not_yet_with_enough_days_but_few_losing_prints(self):
        t = [self.tr(f"E{d}", f"2026-12-{7 + d:02d}", d % 4 != 0) for d in range(20)]
        state, why, st = R.verdict(t, "2026-12-28")
        self.assertLess(st["losing_prints"], R.MIN_LOSING_PRINTS)
        self.assertEqual(state, "NOT YET", why)

    def test_deadline_forces_a_verdict(self):
        t = [self.tr(f"E{i}", f"2026-12-{7 + i % 5:02d}", True) for i in range(10)]
        state, _, _ = R.verdict(t, R.VERDICT_DEADLINE)
        self.assertNotEqual(state, "NOT YET")

    def test_negative_full_window_fails(self):
        t = []
        for d in range(20):
            for k in range(3):
                t.append(self.tr(f"E{d}{k}", f"2026-12-{7 + d:02d}", k == 0))   # loses 2 of 3 at 0.70
        state, why, _ = R.verdict(t, "2026-12-31")
        self.assertEqual(state, "FAIL")

    def test_weak_half_holds_rather_than_passes(self):
        t = []
        for d in range(32):
            day = f"2027-01-{1 + d:02d}" if d < 31 else "2027-02-01"
            strong = d < 16
            for k in range(6):
                won = k != 0 if strong else (k not in (0, 1, 2) or (d % 2 == 0 and k == 2))
                t.append(self.tr(f"E{d}{k}", day, won, ask=0.55 if strong else 0.50))
        state, why, st = R.verdict(t, "2027-01-20")
        self.assertGreaterEqual(st["losing_prints"], R.MIN_LOSING_PRINTS)
        a, b, h1, h2 = st["halves"]
        self.assertGreater(h2[0], 0)
        self.assertLessEqual(h2[1], 0)
        self.assertEqual(state, "HOLDING", why)

    def test_pass_requires_thirty_losing_prints(self):
        t = []
        for d in range(31):
            for k in range(6):
                t.append(self.tr(f"E{d}{k}", f"2027-01-{1 + d:02d}" if d < 31 else "x", not (k == 0), ask=0.55))
        state, why, st = R.verdict(t, "2027-01-31")
        self.assertEqual(st["losing_prints"], 31)
        self.assertEqual(state, "PASS", why)

    def test_trailing_vol_uses_only_known_closes(self):
        keys = [C - 3600 + 60 * i for i in range(61)]
        closes = [100.0 * (1.001 ** i) for i in range(61)]
        v_known = R.trailing_vol(keys, closes, C)            # key C is not yet closed at C
        closes2 = closes[:-1] + [1e9]                        # a wild close at key C
        self.assertAlmostEqual(R.trailing_vol(keys, closes2, C), v_known)

    def test_dsr_defined_on_a_series(self):
        x = R.dsr([1.0, 2.0, -0.5, 1.5, 0.8, 1.1], R.N_TESTED)
        self.assertTrue(0.0 <= x <= 1.0)


class ReadOnly(unittest.TestCase):
    def test_writes_are_refused(self):
        for h, p in (("kalshi", "/portfolio/orders"), ("kalshi", "/portfolio/balance"),
                     ("kalshi", "/markets/../portfolio/orders"), ("kalshi", "/exchange/status"),
                     ("coinbase", "/orders"), ("evil", "/markets")):
            with self.assertRaises(RuntimeError, msg=f"{h}{p}"):
                net.assert_read_only(h, p)

    def test_reads_are_allowed(self):
        for h, p in (("kalshi", "/markets?event_ticker=X"), ("kalshi", "/markets/trades?ticker=X"),
                     ("kalshi", "/series/KXBTCD/markets/KXBTCD-26DEC0614-T1/candlesticks"),
                     ("kalshi", "/historical/markets/KXBTCD-X/candlesticks"), ("kalshi", "/historical/trades"),
                     ("coinbase", "/products/BTC-USD/candles")):
            net.assert_read_only(h, p)


class Fetcher(unittest.TestCase):
    def test_event_tickers_name_the_et_close_hour(self):
        from datetime import datetime, timezone
        t = int(datetime(2026, 12, 6, 19, 0, tzinfo=timezone.utc).timestamp())   # 14:00 ET
        evs = D.events(t, t + 3600)
        self.assertEqual(evs, [("KXBTCD-26DEC0614", t)])

    def test_candle_field_reads_both_tiers(self):
        self.assertEqual(D._f({"yes_bid": {"close_dollars": "0.9400"}}, "yes_bid", "close"), 0.94)
        self.assertEqual(D._f({"yes_bid": {"low": "0.9100"}}, "yes_bid", "low"), 0.91)
        self.assertIsNone(D._f({}, "yes_bid", "close"))


if __name__ == "__main__":
    unittest.main()
