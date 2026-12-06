# B-01F: buy a deep-ITM KXBTCD strike after its bid drops 20c, forward paper test

Registered 2026-12-06, before any Kalshi data closing after 2026-12-05 was read for this idea.
The rule below is frozen. Nothing in it changes after this commit; a change is a new trial id.
Mirror row: `research/screen/trials.csv` id `B-01F` in pokeehokee/marketbot-android.

## Where it came from

B-01 (edge-discovery/83-ladder-loss-markers, 2026-12-05): buying at the ask after a ladder
strike's bid fell 20c below the ladder's fill price, taker fee paid, held to settlement,
scored **+6.1c/contract [+0.3, +11.8]** on 316 markets in 205 prints (Oct 27 to Dec 5),
H1 +10.3c [+0.4, +20.1], H2 +5.7c [-1.4, +12.8]. Found while testing exits; not
pre-registered. Mechanism: at a 20c drop the bid read 0.645 while 72.7% of those strikes went
on to win, so the book underprices recovery by about 8c, more than a taker fee.

## The rule (frozen)

Paper only. Public prices only (Kalshi 1-minute candlesticks, market results, public trades;
Coinbase 1-minute candles). Nothing is placed.

1. **Events.** Every hourly `KXBTCD` event whose close `C` is at or after
   **2026-12-06T14:00:00Z**, skipping close hours 03, 10, 21 and 23 ET (the ladder's
   `skip_hours_et`).
2. **Side prices** from each market's 1-minute candles (`end_period_ts` = the minute's END; a
   candle is used only once it has ended):
   YES bid = `yes_bid` close, YES ask = `yes_ask` close;
   NO bid = 1 - `yes_ask` close, NO ask = 1 - `yes_bid` close.
   A price at 0 or 1 (or missing) is an empty side: missing, never a price.
3. **Reference.** For each market and side, the first candle with `end_period_ts` in
   [C - 3000, C - 300] (the ladder's `ttc_max`/`ttc_min`) whose side bid is in
   **[0.90, 0.96]** (the ladder's band). Its bid is the reference `R`. One reference per
   market-side, never reset. The ladder's own selection (fair_min, max_open, the side cap) is
   NOT applied: this is the whole ladder-eligible pool, which needs no ladder running.
4. **Trigger.** The first later candle with `end_period_ts <= C - 120` whose side bid is
   **<= R - 0.20**.
5. **Entry.** Buy **7 contracts** (the ladder's lot) of that side at the side ASK close of the
   next candle (`end_period_ts` = trigger end + 60; if that minute is missing, the first later
   candle ending at or before C - 60). No valid ask there: no trade, counted as "no ask".
   At most one entry per market.
6. **Fee.** Kalshi taker fee per order, `ceil(0.07 x 7 x P x (1 - P))` cents (fees.py).
7. **Hold to settlement.** Graded from the market's own `result`. P&L per order
   = 7 x (won - P) - fee. No exit, no stop.

## How it is scored

- Unit: the settlement print (the event). EV per contract is CR1 ratio of sums, clustered by
  print (cluster_stats.py), 95% interval.
- A **losing print** is an event whose summed rule P&L is negative.
- Halves: settle-days split by `splits.halves` (one-day embargo).
- Loss ratio: losing contracts / implied losing contracts (sum of 7 x (1 - P)).

## When the verdict is read

The first daily score on which the forward window holds **>= 30 losing prints and >= 14
settle-days**. If that has not happened by **2027-01-31**, the verdict is read then as it stands.

## The bar (QUANT_PLAYBOOK 3.6, backtest row, applied to forward data)

- **PASS**: full-window interval above zero, **both halves' intervals above zero**, loss
  ratio < 0.9, >= 30 losing prints. DSR reported with N from the trial register. A pass means
  "a paper book is justified", nothing live; any live step is Devin's decision.
- **HOLDING**: full-window interval above zero and both halves' point estimates above zero,
  but a half's interval touches zero. The test runs on until 60 losing prints and is judged
  once more, PASS or FAIL.
- **FAIL**: anything else. A full-window point estimate at or below zero kills it.

## Reported, never gating

- Entry at the trigger candle's own side ask (same instant), and at the worst side ask inside
  the entry minute (YES: `yes_ask` high; NO: 1 - `yes_bid` low).
- Tape-backed share: entries where the public trade tape shows >= 7 contracts taken on the same
  side at or below the entry price within 60 s either side of the entry minute's end.
- Calm vs wild: realised vol of the 60 one-minute Coinbase BTC-USD returns known at the trigger
  (bucket start + 60 <= trigger end), split at the median of the forward triggers.
- Triggers per day and per print, and the share of prints with any trigger.
- An instrument check: the same scorer run on events closing 2026-10-27 to 2026-12-05 (the
  B-01 window, already seen). It shows whether the whole-pool population reads like the
  ladder-fill sample. It is not part of the verdict and cannot change the rule.

## Known limits, stated before the data

- Candle closes are the top of book at a minute's end, with no size. A 7-lot can be larger
  than the ask; the tape-backed share is the only check.
- The B-01 sample was ladder FILLS, i.e. bids someone sold into. This test's pool is every
  ladder-eligible strike, which needs no ladder and is the tradeable population, but is not
  the same sample.
- One regime at a time: the result describes the weeks it runs in.

## Implementation note, added 2026-12-06 14:20Z (after the freeze, before any forward score)

The scorer reads strikes within a fixed dollar distance of spot at C-3000. The instrument run
found a triggering strike $2,310 from spot against a $2,500 window, close enough that some
eligible strikes may have been missed, so the window was widened to $3,500. This changes which
strikes are READ, not the rule: the population is still every ladder-eligible strike-side.
No forward hour had been scored when it changed.
