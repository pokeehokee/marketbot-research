import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import score_fills as S  # noqa: E402

H = 3600
BAND, WIN = (0.03, 0.10), (3 * H, 24 * H)


def snap(ts, yes_ask=None, ask_sz=None, yes_bid=None, bid_sz=None, close=100 * H):
    return dict(ticker="T", ts=ts, grp="sports", series="S", event="E", close_ts=close, exp_ts=None,
                lead=close - ts, yes_bid=yes_bid, yes_bid_size=bid_sz, yes_ask=yes_ask,
                yes_ask_size=ask_sz)


class Quote(unittest.TestCase):
    def test_cheap_yes_rests_a_no_bid_behind_the_ask_size(self):
        self.assertEqual(S.quote(snap(0, yes_ask=0.06, ask_sz=500, yes_bid=0.05, bid_sz=9)),
                         ("no", 0.06, 500))

    def test_cheap_no_rests_a_yes_bid_behind_the_bid_size(self):
        self.assertEqual(S.quote(snap(0, yes_ask=0.95, ask_sz=7, yes_bid=0.93, bid_sz=300)),
                         ("yes", 0.07, 300))

    def test_empty_book_is_no_quote(self):
        self.assertIsNone(S.quote(snap(0)))


class Fill(unittest.TestCase):
    base = 80 * H

    def snaps(self, n=3, ask_sz=100):
        return [snap(self.base + i * 1200, yes_ask=0.06, ask_sz=ask_sz) for i in range(n)]

    def test_volume_inside_the_queue_does_not_fill(self):
        tr = [(self.base + 10, "yes", 0.06, 100)]
        self.assertEqual(S.simulate(self.snaps(1), tr, BAND, WIN)["filled"], 0)

    def test_volume_past_the_queue_fills(self):
        tr = [(self.base + 10, "yes", 0.06, 103)]
        self.assertEqual(S.simulate(self.snaps(1), tr, BAND, WIN)["filled"], 3)

    def test_queue_position_carries_over_at_the_same_price(self):
        tr = [(self.base + 10, "yes", 0.06, 90), (self.base + 1210, "yes", 0.06, 15)]
        self.assertEqual(S.simulate(self.snaps(2), tr, BAND, WIN)["filled"], 5)

    def test_a_trade_through_our_level_fills_the_rest(self):
        tr = [(self.base + 10, "yes", 0.07, 1)]
        self.assertEqual(S.simulate(self.snaps(1), tr, BAND, WIN)["filled"], 5)

    def test_a_better_priced_trade_does_not_touch_us(self):
        tr = [(self.base + 10, "yes", 0.05, 1000)]
        self.assertEqual(S.simulate(self.snaps(1), tr, BAND, WIN)["filled"], 0)

    def test_the_favourite_buyer_never_fills_us(self):
        tr = [(self.base + 10, "no", 0.94, 1000)]
        self.assertEqual(S.simulate(self.snaps(1), tr, BAND, WIN)["filled"], 0)

    def test_no_fill_after_the_lead_window_closes(self):
        close = self.base + 3 * H + 600   # window ends 600 s after the join
        s = [snap(self.base, yes_ask=0.06, ask_sz=0, close=close)]
        tr = [(self.base + 900, "yes", 0.06, 50)]
        self.assertEqual(S.simulate(s, tr, BAND, WIN)["filled"], 0)

    def test_out_of_band_never_joins(self):
        s = [snap(self.base, yes_ask=0.20, ask_sz=0)]
        self.assertIsNone(S.simulate(s, [], BAND, WIN))


class Fee(unittest.TestCase):
    def test_no_maker_fee_on_quadratic(self):
        self.assertEqual(S.maker_fee("quadratic", 5, 0.94), 0.0)

    def test_maker_fee_rounds_up_per_order(self):
        self.assertAlmostEqual(S.maker_fee("quadratic_with_maker_fees", 5, 0.94), 0.01)


class Boot(unittest.TestCase):
    def test_ev_is_per_contract_over_all_days(self):
        ev, lo, hi = S.boot([("a", 1.0, 10), ("b", -1.0, 30)])
        self.assertAlmostEqual(ev, 0.0)
        self.assertLessEqual(lo, hi)


if __name__ == "__main__":
    unittest.main()
