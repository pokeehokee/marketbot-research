"""The commodity group is opt-in: the sports/temp chain must record exactly what it always did."""
import os
import sqlite3
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import fill_recorder as R  # noqa: E402
import score_fills as S  # noqa: E402


class TestCommodityGroup(unittest.TestCase):
    def test_default_groups_unchanged(self):
        self.assertEqual(set(R.GROUPS), {"sports", "temp"})
        self.assertEqual(R.pick_groups(",".join(R.GROUPS)), R.GROUPS)

    def test_commodity_is_all_twelve_series(self):
        series, lead_h, cheap_max = R.ALL_GROUPS["commodity"]
        self.assertEqual(len(series), 12)
        self.assertIn("KXWTI", series)
        self.assertGreaterEqual(cheap_max, 0.25)   # wider than the cell it tests
        self.assertGreaterEqual(lead_h * 3600, 90 * 60)

    def test_unknown_group_refused(self):
        with self.assertRaises(SystemExit):
            R.pick_groups("sports,comodity")
        with self.assertRaises(SystemExit):
            R.pick_groups("")

    def test_empty_run_fails_unless_allowed(self):
        db = sqlite3.connect(":memory:")
        db.executescript(R.SCHEMA)
        g = R.pick_groups("commodity")
        self.assertEqual(R.check(db, groups=g, log=lambda s: None), ["no snapshot recorded"])
        self.assertEqual(R.check(db, groups=g, log=lambda s: None, allow_empty=True), [])

    def test_scorer_cell_matches_the_shipped_book(self):
        grp, band, lead = S.STRATEGIES["commodity 40-90m 2-25c"]
        self.assertEqual((grp, band, lead), ("commodity", (0.02, 0.25), (2400, 5400)))
        _, rb, _ = R.ALL_GROUPS["commodity"]
        self.assertIsNotNone(rb)


if __name__ == "__main__":
    unittest.main()


class TestAdjustedIntervalIsWider(unittest.TestCase):
    def test_bonferroni_interval_contains_the_95_one(self):
        import score_fills as sf
        rows = [(f"2026-12-{d:02d}", (d % 5 - 2) * 0.01, 5.0) for d in range(1, 14)]
        ev, lo, hi = sf.boot(rows)
        ev2, alo, ahi = sf.boot(rows, alpha=0.05 / sf.ADJ_CELLS)
        self.assertEqual(ev, ev2)
        self.assertLess(alo, lo)
        self.assertGreater(ahi, hi)


class TestGapAndReread(unittest.TestCase):
    def test_gap_lines_weight_markets_equally(self):
        import score_fills as sf
        # one busy losing market, three quiet winning ones
        mk = [("d1", -1000.0, 10000.0, False, 0, 0)] + [("d1", 0.5, 10.0, True, 0.2, 5.0)] * 3
        lines = sf.gap_lines(mk)
        self.assertIn("tape per contract -9.96c", lines[0])
        self.assertIn("one-weight-per-market +1.25c", lines[0])

    def test_unsettled_markets_are_read_again(self):
        import score_fills as sf
        db = sf.init_db(":memory:")
        db.execute("INSERT INTO market VALUES('A','S',NULL,'closed',0,1)")
        db.execute("INSERT INTO market VALUES('B','S','yes','settled',0,1)")
        db.execute("INSERT INTO series VALUES('S','quadratic')")
        logs = []
        sf.read_tape(db, {"A": [{"series": "S", "ts": 0}], "B": [{"series": "S", "ts": 0}]},
                     budget_s=-1, log=logs.append)
        self.assertIn("1 already read, 1 to read", logs[0])
