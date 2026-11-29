import math, os, sys, unittest
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import common as cm  # noqa: E402


class TestLookahead(unittest.TestCase):
    def test_a_close_is_known_only_once_its_bucket_ended(self):
        keys = [0, 60, 120, 180]
        closes = [1, 2, 3, 4]
        k, c = cm.known_closes(closes, keys, 180, 10)
        self.assertEqual(k, [0, 60, 120])          # key 180 closes at 240: not yet known at 180
        k, c = cm.known_closes(closes, keys, 239, 10)
        self.assertEqual(k, [0, 60, 120])
        k, c = cm.known_closes(closes, keys, 240, 10)
        self.assertEqual(k, [0, 60, 120, 180])

    def test_kalshi_candle_must_have_ended(self):
        cs = [{"end_period_ts": 100}, {"end_period_ts": 160}]
        self.assertEqual(cm.candle_at(cs, 159)["end_period_ts"], 100)
        self.assertEqual(cm.candle_at(cs, 160)["end_period_ts"], 160)
        self.assertIsNone(cm.candle_at(cs, 99))


class TestPricing(unittest.TestCase):
    def test_candle_sigma_matches_the_app(self):
        keys = list(range(0, 16 * 60 + 1, 60))
        closes = [100 * math.exp(0.001 * (i % 2)) for i in range(len(keys))]
        s = cm.candle_sigma(keys, closes)
        self.assertAlmostEqual(s, math.sqrt(0.001 ** 2 / 60), places=12)

    def test_empty_book_is_not_a_price(self):
        self.assertIsNone(cm.rest_price({"yes_bid": {"close_dollars": "0.0000"}}, "yes"))
        self.assertIsNone(cm.rest_price({"yes_ask": {"close_dollars": "1.0000"}}, "no"))
        self.assertAlmostEqual(cm.rest_price({"yes_ask": {"close_dollars": "0.0500"}}, "no"), 0.95)

    def test_historical_candle_is_in_dollars(self):
        self.assertAlmostEqual(cm.candle_close({"yes_ask": {"close": "0.0200"}}, "yes_ask"), 0.02)

    def test_taker_fee_per_order(self):
        self.assertAlmostEqual(cm.taker_fee(50, 0.02), 0.07)      # the CLAUDE.md worked example
        self.assertAlmostEqual(cm.taker_fee(1, 0.5), 0.02)


class TestSelection(unittest.TestCase):
    def test_dearest_one_side_per_ticker_and_side_cap(self):
        c = [{"ticker": f"Y{i}", "side": "yes", "entry": 0.90 + i / 100} for i in range(6)]
        c += [{"ticker": "N0", "side": "no", "entry": 0.91}]
        out = cm.select(c, 8, 4)
        self.assertEqual(sum(1 for x in out if x["side"] == "yes"), 4)
        self.assertAlmostEqual(out[0]["entry"], 0.95)
        self.assertIn("N0", [x["ticker"] for x in out])


class TestProfile(unittest.TestCase):
    def test_a_return_belongs_to_the_minute_it_spans(self):
        # closes jump only between key 120 and key 180: that return spans the minute starting 180
        keys = [0, 60, 120, 180, 240]
        closes = [1.0, 1.0, 1.0, math.e, math.e]
        p = cm.fit_profile(keys, closes, 0, 10 ** 9, winsor=1.0)
        self.assertTrue(all(v >= 0 for v in p.values()))
        k = cm.season_key(180)
        self.assertGreater(p.get(k, 0), 0)

    def test_halves_are_embargoed(self):
        days = [f"d{i:02d}" for i in range(10)]
        a, b = cm.halves(days)
        self.assertFalse(a & b)
        self.assertEqual(len(a) + len(b), 8)


if __name__ == "__main__":
    unittest.main()
