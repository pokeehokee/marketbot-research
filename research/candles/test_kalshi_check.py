import os, sys, unittest
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import kalshi_check as K


class TestPricing(unittest.TestCase):
    def test_fee_at_50c_is_2c(self):
        self.assertAlmostEqual(K.taker_fee(0.50), 0.02)

    def test_fee_at_44c(self):
        self.assertAlmostEqual(K.taker_fee(0.44), 0.02)   # 7*.44*.56 = 1.72 -> 2c

    def test_down_buys_no_at_one_minus_bid(self):
        self.assertEqual(K.price(-1, 0.45, 0.48), (0.55, 0.52))
        self.assertEqual(K.price(1, 0.45, 0.48), (0.48, 0.45))

    def test_entry_takes_first_two_sided_minute_inside_two_minutes(self):
        opn = 1_000_000_200
        cs = [
            {"end_period_ts": opn, "yes_bid": {"close_dollars": "0.40"}, "yes_ask": {"close_dollars": "0.42"}},
            {"end_period_ts": opn + 60, "yes_bid": {"close_dollars": "0"}, "yes_ask": {"close_dollars": "0.50"}},
            {"end_period_ts": opn + 120, "yes_bid": {"close_dollars": "0.47"}, "yes_ask": {"close_dollars": "0.49"}},
            {"end_period_ts": opn + 180, "yes_bid": {"close_dollars": "0.10"}, "yes_ask": {"close_dollars": "0.12"}},
        ]
        self.assertEqual(K.entry(cs, opn), (0.47, 0.49))     # not the candle ending AT the open

    def test_no_entry_after_two_minutes(self):
        opn = 1_000_000_200
        cs = [{"end_period_ts": opn + 180, "yes_bid": {"close_dollars": "0.47"},
               "yes_ask": {"close_dollars": "0.49"}}]
        self.assertIsNone(K.entry(cs, opn))

    def test_pick_market_nearest_open_price(self):
        ms = [{"ticker": "a", "close_ts": 1800, "floor": 100.0, "result": "yes"},
              {"ticker": "b", "close_ts": 1800, "floor": 105.0, "result": "no"}]
        self.assertEqual([m["ticker"] for m in K.pick_market(ms, {900: 104.0})], ["b"])


class TestKeep(unittest.TestCase):
    def test_merge_keeps_old_and_adds_new(self):
        import tempfile
        p = os.path.join(tempfile.mkdtemp(), "k.csv")
        a = [({"ticker": "A", "close_ts": 1800, "result": "yes"}, (0.40, 0.42))]
        b = [({"ticker": "B", "close_ts": 2700, "result": "no"}, (0.50, 0.52)),
             ({"ticker": "A", "close_ts": 1800, "result": "yes"}, (0.40, 0.42))]
        K.keep(a, lambda s: None, p)
        out = K.keep(b, lambda s: None, p)
        self.assertEqual(sorted(m["ticker"] for m, _ in out), ["A", "B"])
        self.assertEqual(dict((m["ticker"], q) for m, q in out)["A"], (0.40, 0.42))


if __name__ == "__main__":
    unittest.main()
