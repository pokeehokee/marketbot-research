import os, sys, unittest
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import pmus_ladder as M  # noqa: E402


class Slug(unittest.TestCase):
    def test_close_time_from_slug(self):
        self.assertEqual(M.close_of("cpc-btc-above-hr-2026-12-03-0100z-53600"), 1796259600.0)
        self.assertIsNone(M.close_of("cpc-btc-range-hr-2026-12-03-0100z-53600"))


class Winner(unittest.TestCase):
    def test_reads_a_settlement_price(self):
        self.assertEqual(M.winner({"settlement": {"settlementPx": {"value": "1.0000"}}}), "yes")
        self.assertEqual(M.winner({"settlePrice": 0}), "no")

    def test_reads_the_gateway_shape(self):
        self.assertEqual(M.winner({"slug": "x", "settlement": 1}), "yes")
        self.assertEqual(M.winner({"slug": "x", "settlement": 0}), "no")
        self.assertIsNone(M.winner({"slug": "x", "settlement": 0.5}))

    def test_unreadable_is_none_not_a_loss(self):
        self.assertIsNone(M.winner({}))
        self.assertIsNone(M.winner({"error": "HTTP 404"}))


class Touch(unittest.TestCase):
    def s(self, **k):
        d = dict(last=None, last_t=None, low=None, low_t=None, high=None, high_t=None)
        d.update(k)
        return d

    def test_long_bid_touched_by_a_later_trade_at_or_under(self):
        e = dict(t=100, side="yes", p=0.93)
        self.assertTrue(M.touched(e, [self.s(last=0.93, last_t=150)]))
        self.assertFalse(M.touched(e, [self.s(last=0.93, last_t=50)]))
        self.assertTrue(M.touched(e, [self.s(low=0.90, low_t=120)]))

    def test_short_bid_touched_by_a_trade_at_the_complement(self):
        e = dict(t=100, side="no", p=0.94)
        self.assertTrue(M.touched(e, [self.s(high=0.06, high_t=150)]))
        self.assertFalse(M.touched(e, [self.s(last=0.05, last_t=150)]))


if __name__ == "__main__":
    unittest.main()
