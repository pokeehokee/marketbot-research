import unittest

import top_five as F


class TestReadOnly(unittest.TestCase):
    def test_only_listed_hosts_and_paths(self):
        F.assert_public("https://www.deribit.com/api/v2/public/get_volatility_index_data?currency=BTC")
        F.assert_public("https://data-api.polymarket.com/v2/trades?condition=x")
        for bad in ("https://www.deribit.com/api/v2/private/buy",
                    "https://clob.polymarket.com/order",
                    "https://data-api.polymarket.com/positions",
                    "http://api.exchange.coinbase.com/products/BTC-USD/candles",
                    "https://api.exchange.coinbase.com/orders"):
            with self.assertRaises(RuntimeError):
                F.assert_public(bad)


class TestFold(unittest.TestCase):
    def test_bar_is_keyed_by_end_and_takes_the_last_close(self):
        # 5-min candles keyed by START: 0 closes at 300, 300 closes at 600, 600 closes at 900
        bars = F.fold_10min({0: 100.0, 300: 101.0, 600: 102.0, 900: 103.0})
        d = {e: (c, rv, n) for e, c, rv, n in bars}
        self.assertEqual(d[600][0], 101.0)       # price at 600 is the candle keyed 300
        self.assertEqual(d[1200][0], 103.0)
        self.assertEqual(d[600][2], 1)           # the first candle has no prior close
        self.assertEqual(d[1200][2], 2)

    def test_a_missing_candle_is_left_out_not_zero(self):
        bars = F.fold_10min({0: 100.0, 600: 102.0})
        d = {e: (c, rv, n) for e, c, rv, n in bars}
        self.assertIsNone(d[600][0])             # no candle ends at 600
        self.assertEqual(d[1200][2], 0)          # 600 has no prior close, so no return


class TestGate(unittest.TestCase):
    def test_share_of_prior_prints_on_the_same_side(self):
        tr = [(1, "yes", .5, 10), (2, "no", .5, 30), (3, "yes", .02, 5)]
        sh = F.gate_shares(tr, ns=(2, 10))
        self.assertIsNone(sh[0][2])
        self.assertAlmostEqual(sh[2][2], 10 / 40)

    def test_a_sweep_does_not_inform_itself(self):
        tr = [(1, "no", .5, 10), (5, "yes", .02, 3), (5, "yes", .03, 7)]
        sh = F.gate_shares(tr, ns=(10,))
        self.assertEqual(sh[1][10], 0.0)
        self.assertEqual(sh[2][10], 0.0)         # the print at the same second is excluded

    def test_window_is_the_last_n(self):
        tr = [(i, "yes" if i < 5 else "no", .5, 1) for i in range(10)] + [(20, "yes", .02, 1)]
        self.assertEqual(F.gate_shares(tr, ns=(5,))[-1][5], 0.0)
        self.assertEqual(F.gate_shares(tr, ns=(10,))[-1][10], 0.5)


class TestTailRows(unittest.TestCase):
    def test_bands_ttc_and_acquired_side(self):
        close = 10_000
        raw = [  # NO taker at yes_price 0.98 paid 0.02 for NO
            {"taker_outcome_side": "no", "yes_price_dollars": "0.98", "count_fp": "4",
             "created_time": "1970-01-01T02:31:40Z"},  # ts 9100: 900s before close -> outside 0-15m
            {"taker_outcome_side": "no", "yes_price_dollars": "0.98", "count_fp": "4",
             "created_time": "1970-01-01T02:38:20Z"},  # ts 9500: 500s -> 5-10m
            {"taker_outcome_side": "yes", "yes_price_dollars": "0.50", "count_fp": "9",
             "created_time": "1970-01-01T02:38:00Z"},  # mid price, not a tail
        ]
        rows = F.tail_rows("KXBTC15M", {"ticker": "X", "close_ts": close, "result": "yes"}, raw)
        self.assertEqual(len(rows), 1)
        r = rows[0]
        self.assertEqual(r[4:7], ("no", "01-02", "5-10m"))
        self.assertAlmostEqual(r[-3], 4.0)
        self.assertAlmostEqual(r[-2], 0.08)
        # the earlier prints: one NO at 9100 (4 ct) and one YES at 9480 (9 ct) -> 4/13 < 0.5
        self.assertEqual(r[7:10], (0, 0, 0))


class TestPoly(unittest.TestCase):
    def test_sell_is_the_other_outcome(self):
        self.assertEqual(F.poly_acquired("SELL", "Up", 0.97, ["Up", "Down"]), ("Down", 0.03))
        self.assertEqual(F.poly_acquired("BUY", "Down", 0.03, ["Up", "Down"]), ("Down", 0.03))
        self.assertEqual(F.poly_acquired("SELL", "Maybe", 0.97, ["Up", "Down"]), (None, None))


class TestEmptySide(unittest.TestCase):
    def test_sentinels_are_blank(self):
        self.assertIsNone(F.side_close({"yes_bid": {"close_dollars": "0.0000"}}, "yes_bid"))
        self.assertIsNone(F.side_close({"yes_ask": {"close_dollars": "1.0000"}}, "yes_ask"))
        self.assertEqual(F.side_close({"yes_ask": {"close_dollars": "0.4200"}}, "yes_ask"), 0.42)


class TestEt(unittest.TestCase):
    def test_dst_both_sides(self):
        # 2025-07-01 21:00Z = 17:00 EDT; 2025-12-01 22:00Z = 17:00 EST
        self.assertEqual(F.et_hm(1751403600)[1:], (17, 0))
        self.assertEqual(F.et_hm(1764626400)[1:], (17, 0))


class TestNearestMoney(unittest.TestCase):
    def test_one_market_per_close_nearest_spot_at_open(self):
        close = 1796470200                       # a quarter-hour close; open 900 s earlier
        spot = {(close - 900) // 600 * 600: 100.0}
        ms = [{"ticker": "a", "close_ts": close, "floor": 90.0},
              {"ticker": "b", "close_ts": close, "floor": 101.0},
              {"ticker": "c", "close_ts": close, "floor": None}]
        self.assertEqual([m["ticker"] for m in F.nearest_money(ms, spot)], ["b"])

    def test_no_spot_keeps_every_market(self):
        ms = [{"ticker": "a", "close_ts": 1, "floor": 1.0}]
        self.assertEqual(F.nearest_money(ms, {}), ms)



class TestSliceWindow(unittest.TestCase):
    def test_slices_tile_the_window_without_overlap(self):
        lo0, _ = F.slice_window("2026-10-07", "2026-11-29", 0, 4)
        _, hi3 = F.slice_window("2026-10-07", "2026-11-29", 3, 4)
        self.assertEqual(lo0, 1791331200)              # 2026-10-07T00:00Z
        self.assertEqual(hi3, 1795910400 - 1)          # stops before 2026-11-29T00:00Z
        for i in range(3):
            _, hi = F.slice_window("2026-10-07", "2026-11-29", i, 4)
            lo, _ = F.slice_window("2026-10-07", "2026-11-29", i + 1, 4)
            self.assertEqual(hi + 1, lo)

    def test_a_close_on_a_boundary_lands_in_exactly_one_slice(self):
        b, _ = F.slice_window("2026-10-07", "2026-11-29", 1, 4)
        owners = [i for i in range(4)
                  if F.slice_window("2026-10-07", "2026-11-29", i, 4)[0] <= b
                  <= F.slice_window("2026-10-07", "2026-11-29", i, 4)[1]]
        self.assertEqual(owners, [1])

    def test_bad_slice_refused(self):
        with self.assertRaises(ValueError):
            F.slice_window("2026-10-07", "2026-11-29", 4, 4)


if __name__ == "__main__":
    unittest.main()
