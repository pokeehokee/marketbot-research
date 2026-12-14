import os, sys, unittest
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import candle_methods as C

G = C.G


def bars_from(closes, start=1_700_000_000 // G * G, opens=None, highs=None, lows=None, vol=1.0):
    out = []
    for i, c in enumerate(closes):
        o = opens[i] if opens else (closes[i - 1] if i else c)
        h = highs[i] if highs else max(o, c)
        l = lows[i] if lows else min(o, c)
        out.append((start + i * G, o, h, l, c, vol))
    return out


class TestOutcome(unittest.TestCase):
    def test_next_close_strictly_higher(self):
        b = bars_from([100, 101, 101, 99])
        self.assertEqual(C.outcome(b, 0, 1), 1)
        self.assertEqual(C.outcome(b, 1, 1), -1)   # equal is not up
        self.assertEqual(C.outcome(b, 2, 1), -1)

    def test_gap_drops_signal(self):
        b = bars_from([100, 101])
        b[1] = (b[1][0] + G, *b[1][1:])          # 30-minute hole
        self.assertIsNone(C.outcome(b, 0, 1))

    def test_last_bar_has_no_outcome(self):
        b = bars_from([100, 101])
        self.assertIsNone(C.outcome(b, 1, 1))


class TestNoLookahead(unittest.TestCase):
    def test_signals_use_only_bars_up_to_i(self):
        closes = [100 + (i % 7) * 3 - (i % 5) * 2 for i in range(400)]
        b = bars_from(closes)
        full = {s for s in C.signals(b) if s[0] < 300}
        cut = set(C.signals(b[:300]))
        self.assertEqual(full, cut)


class TestPatterns(unittest.TestCase):
    def test_bullish_engulfing(self):
        b = bars_from([100, 99, 98, 97, 99],
                      opens=[100, 100, 99, 98, 96.5])
        names = {s[2] for s in C.signals(b) if s[0] == 4}
        self.assertIn("bullish engulfing", names)

    def test_hammer_needs_prior_fall(self):
        closes = [100, 99, 98, 97, 97.2]
        b = bars_from(closes, opens=[100, 100, 99, 98, 97.0],
                      highs=[100, 100, 99, 98, 97.25], lows=[100, 99, 98, 97, 96.0])
        self.assertIn("hammer", {s[2] for s in C.signals(b) if s[0] == 4})


class TestRoundNumbers(unittest.TestCase):
    def test_break_up_through_level(self):
        b = bars_from([99800, 99850, 99900, 99950, 100050])
        got = {(s[1], s[2]) for s in C.signals(b) if s[0] == 4}
        self.assertIn(("round break", "closed up through level"), got)

    def test_rejection_below_level(self):
        b = bars_from([99700, 99750, 99800, 99820, 99830],
                      highs=[99700, 99750, 99800, 99820, 99900])
        got = {(s[1], s[2]) for s in C.signals(b) if s[0] == 4}
        self.assertIn(("round reject", "rejected below level", ), {(f, n) for f, n in got})

    def test_control_grid_is_offset(self):
        b = bars_from([99800, 99850, 99900, 99950, 100050])
        got = {s[1] for s in C.signals(b, 370.0) if s[0] == 4}
        self.assertNotIn("control break", got)
        b2 = bars_from([100300, 100320, 100340, 100360, 100380])
        self.assertIn("control break", {s[1] for s in C.signals(b2, 370.0) if s[0] == 4})


class TestBootstrap(unittest.TestCase):
    def test_coin_flip_interval_contains_half(self):
        import random
        r = random.Random(1)
        rows = [(d, r.randint(0, 1), 1) for d in range(500) for _ in range(5)]
        hit, lo, hi = C.boot_hit(rows, C.ALPHA)
        self.assertLess(lo, 0.5)
        self.assertGreater(hi, 0.5)

    def test_rsi_bounds(self):
        r = C.rsi([100 + i for i in range(30)])
        self.assertEqual(r[29], 100.0)


if __name__ == "__main__":
    unittest.main()
