import os, sys, unittest
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import net  # noqa: E402


class ReadOnly(unittest.TestCase):
    def test_whitelist(self):
        net.assert_read_only("kalshi", "/series/KXBTCD/markets/X/candlesticks?a=1")
        net.assert_read_only("kalshi", "/historical/markets/X/candlesticks")
        net.assert_read_only("coinbase", "/products/BTC-USD/candles?granularity=60")
        net.assert_read_only("yahoo", "/v8/finance/chart/^GSPC")
        for h, p in (("kalshi", "/portfolio/balance"), ("kalshi", "/portfolio/orders"),
                     ("coinbase", "/orders"), ("kalshi", "/markets/../portfolio/orders"),
                     ("evil", "/markets")):
            with self.assertRaises(RuntimeError):
                net.assert_read_only(h, p)


if __name__ == "__main__":
    unittest.main()
