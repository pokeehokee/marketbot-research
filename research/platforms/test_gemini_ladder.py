import os, sys, unittest
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import gemini_ladder as G  # noqa: E402


class Side(unittest.TestCase):
    def test_yes_bid_in_band(self):
        self.assertEqual(G.deep_side(0.93, 0.97), ("yes", 0.93))

    def test_no_bid_is_one_minus_yes_ask(self):
        self.assertEqual(G.deep_side(0.02, 0.06), ("no", 0.94))

    def test_out_of_band_and_empty(self):
        self.assertIsNone(G.deep_side(0.97, 0.99))
        self.assertIsNone(G.deep_side(None, None))


class Entry(unittest.TestCase):
    def test_first_snapshot_inside_the_window_wins(self):
        s = {"X": [(0, 4000, 0.93, 0.97), (1500, 4000, 0.91, 0.95), (2000, 4000, 0.95, 0.98)]}
        e = G.entries(s)["X"]
        self.assertEqual((e["t"], e["p"]), (1500, 0.91))   # t=0 has lead 4000 > 3000

    def test_too_close_to_expiry_never_enters(self):
        self.assertEqual(G.entries({"X": [(3800, 4000, 0.93, 0.97)]}), {})


class Touch(unittest.TestCase):
    e_yes = dict(t=100, exp=1000, side="yes", p=0.93)
    e_no = dict(t=100, exp=1000, side="no", p=0.94)

    def test_taker_sell_at_or_under_our_bid_touches(self):
        self.assertTrue(G.touched(self.e_yes, [(200, 0.93, "sell")]))
        self.assertFalse(G.touched(self.e_yes, [(200, 0.94, "sell")]))

    def test_taker_buy_does_not_fill_a_yes_bid(self):
        self.assertFalse(G.touched(self.e_yes, [(200, 0.90, "buy")]))

    def test_no_bid_filled_by_yes_buy_at_complement(self):
        self.assertTrue(G.touched(self.e_no, [(200, 0.06, "buy")]))
        self.assertFalse(G.touched(self.e_no, [(200, 0.05, "buy")]))

    def test_prints_before_entry_or_after_expiry_ignored(self):
        self.assertFalse(G.touched(self.e_yes, [(50, 0.80, "sell"), (1001, 0.80, "sell")]))


class Boot(unittest.TestCase):
    def test_per_contract_over_days(self):
        ev, lo, hi = G.boot([("a", 0.06, 1), ("b", -0.94, 1)])
        self.assertAlmostEqual(ev, -0.44)
        self.assertLessEqual(lo, hi)


if __name__ == "__main__":
    unittest.main()
