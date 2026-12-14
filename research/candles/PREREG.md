# Candle methods (edge-discovery 89) -- pre-registration, written 2026-12-14 before any data

Devin asked (2026-12-14) to test the five chart-reading methods not yet tried: named candlestick
patterns, overbought/oversold (RSI, Bollinger), VWAP reversion, moving-average crossovers, round
numbers. Everything below is fixed before the data is pulled. No rule changes after a result is read.

## Data
Coinbase BTC-USD 15-minute candles (granularity 900), 2021-01-01 to the run date. Public,
unauthenticated, read-only. Candle keys are the bucket START; a bar's close is the price at key+900.

## What is predicted
At each bar's close (key+900) a rule may fire with a direction. The outcome is the NEXT bar's close
against this bar's close: strictly higher is "up". That is the question KXBTC15M asks over the
:00/:15/:30/:45 window that starts at this close, so a hit rate is directly a Kalshi hit rate at ~50c.
Secondary, reported only: the close four bars on (60 minutes, the KXBTCD hour).
A gap (missing next bar) drops the signal. Nothing uses a bar that has not closed.

## The rules (7 families; up and down signals of one family are pooled)
1. Patterns (pooled family; each shape also printed): bullish/bearish engulfing; hammer after a
   3-bar fall and shooting star after a 3-bar rise (wick >= 2x body, other wick <= 0.5x body);
   doji (body <= 10% of range) after a 3-bar trend, predicting reversal; three white soldiers /
   three black crows (continuation).
2. RSI(14, Wilder) on closes: < 30 predicts up, > 70 predicts down.
3. Bollinger (20 bars, 2 sd): close below the lower band predicts up, above the upper predicts down.
4. VWAP anchored at 00:00 UTC on typical price x volume, from the 8th bar of the day: close >= 1%
   above VWAP predicts down, >= 1% below predicts up.
5. EMA 20/50 crossover: the bar where EMA20 crosses above EMA50 predicts up, below predicts down.
6. Round-number rejection: every $1,000. A bar whose high comes within 0.15% below a level while
   the previous and current close stay below it predicts down; the mirror from above predicts up.
7. Round-number break: a bar whose close crosses a $1,000 level (previous close on the other side)
   predicts continuation. Rules 6 and 7 are also run on a control grid offset by $370, printed only.

## Pass bar (stage 1)
For a family to pass, all of these must hold:
- hit rate >= 53.0% in BOTH halves (H1 2021-01-01 to 2023-12-31, H2 2024-01-01 onward). 53% is
  where a 50c KXBTC15M contract clears the ~1.75c taker fee with room for spread;
- a 95% interval on the pooled hit rate, bootstrapped by day and Bonferroni-adjusted for 7
  families (99.29%), excluding 50%;
- at least 300 signals in each half.
The drift baseline (share of all bars that close up) is printed beside every row.

## Stage 2 (only for a family that passes)
Price the same signals against KXBTC15M's own window-start prices and fees on the live-tier history,
since the market may already price a public chart signal. A stage-1 pass alone is not an edge.

## Stage 2 addendum (written 2026-12-14 after stage 1, before any Kalshi price is read)

Stage 1 passed two families: Bollinger and RSI. Both say BTC's next 15 minutes revert after a
stretched close. Stage 2 asks whether Kalshi's own KXBTC15M prices already carry that.

- **Markets:** every settled KXBTC15M window over the last 365 days that both tiers list, one market
  per window: the floor nearest the Coinbase close of the bar ending at the window's open.
- **Signal:** a Bollinger or RSI signal on the bar ending exactly at the window's open (computed
  from Coinbase candles only up to that close, as in stage 1).
- **Entry:** the first 1-minute Kalshi candle ending in (open, open + 120 s] with both a bid and an
  ask. Predicted up buys YES at the ask; predicted down buys NO at 1 - YES bid. No later minute is
  used, so the price is one a trader could have paid.
- **Outcome:** the market's own `result`.
- **Cost:** Kalshi's taker fee at lot 1, ceil(7 x P x (1 - P)) cents. Resting at the bid (no fee) is
  printed as information only, because its fill is unknown.
- **Pass, per family:** taker EV per contract above zero with the 97.5% interval (Bonferroni for
  two families) bootstrapped by day above zero; both halves of the window positive; at least 30
  losing windows.
- **Also printed, not scored:** the mean YES mid at entry on up-signals, down-signals and windows
  with no signal, which shows whether the market already prices the reversion.
