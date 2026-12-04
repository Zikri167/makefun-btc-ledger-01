# BTC Ledger — Strategy

## What the bot sees

The market arrives as a stream of 15-minute candle records, one JSON
line per closed candle, for the assets ETH, SOL and RAY priced in
BTC. For every input line the bot answers with exactly one action:
`hold`, or `buy` / `sell` with a `pct` field (an integer percentage
of total equity, between 20 and 100). Orders are decided on the
candle that just closed and fill at the open of the same asset's
next candle, one step later, after a 0.3% fee. The bot mirrors the
exchange ledger itself — cash balance, position quantities, pending
orders and their decision timestamps — using integer arithmetic, so
its view of equity E (cash plus every position valued at that
asset's last close) matches the grader's.

## Trend measurement

For each asset the bot maintains two exponential moving averages of
the close, EMA24 and EMA96, seeded from the first close. The
*spread* `EMA24 / EMA96 - 1` measures how strongly the short-term
trend is pulling away from the long-term trend: positive and
growing means the asset is climbing against BTC, negative means it
is sliding. An asset only becomes eligible after 98 closes, so both
averages have warmed up before any money moves.

## One snapshot per step

The three asset lines of a step arrive one after another, and a
naive bot would re-rank the assets after each line, so the asset
whose line happens to come last would be judged with fresher data
than the first. To avoid that bias, the bot freezes a snapshot at
the start of every step, built only from closes of earlier steps:
every asset's spread, its EMA96, and a ranking of the assets by
spread (ties broken by asset name, keeping everything
deterministic). Every decision inside the step reads that same
snapshot. The one exception is the entry confirmation below, which
uses the close of the candle that just closed.

## Entry

An asset is bought with `buy` at `pct` 50 when all of these hold:

- it ranks in the top two by snapshot spread,
- its spread is above 0.002 (the trend gap is real, not noise),
- its latest close is above the snapshot EMA96 — the long-term
  average confirms the asset is actually trading above its trend
  baseline, not merely bouncing inside a downtrend,
- fewer than two positions are open,
- the asset is not already held, has no pending order, and is not
  in cooldown.

Sizing at 50% of equity means the first position risks half the
account and a second position can still be opened with the other
half; the bot never pyramids into an asset it already holds, which
keeps turnover (and the 0.3% fee per fill) low.

## Exit: trend flip and trailing stop

A held asset is sold in full with `sell` at `pct` 100 when either:

- its snapshot spread turns negative — the short-term trend has
  rolled over below the long-term trend, or
- the current close falls more than 2.5% below the highest close
  seen since the entry filled. This trailing exit reacts to the
  fresh candle, so a sharp reversal is cut on the step it happens
  rather than a step later, while a steadily rising position is
  left alone because its peak keeps rising with it.

There are no partial take-profits: a position is either fully on
or fully off, which avoids paying the fee repeatedly on the same
idea. After an exit fills, the asset enters a cooldown of eight
steps during which it cannot be bought again. The cooldown stops
the bot from immediately re-entering an asset whose trend just
broke and whipsawing around the exit level, paying the fee each
time.

## Fallback: always trade at least once

A run with zero filled trades scores nothing, so the bot carries a
safety net. If by step 240 no trade has filled and the account
holds nothing and has nothing pending, it buys the snapshot's
top-ranked asset at `pct` 20 (ETH if no spread exists yet) and
sells it eight steps after the buy fills. In a flat or falling
market this small round trip costs roughly the two fees and
guarantees the account qualifies, while in a normal market the
regular entry rules will have traded long before step 240.

## Why drawdown shapes the design

The final score multiplies the ending BTC balance by one minus the
worst peak-to-trough drawdown of the equity curve. A strategy that
earns 5% but at some point sits 10% below its peak keeps only
about 94.5% of its final balance, so avoiding deep mid-run
drawdowns matters as much as the final number. That is why the bot
caps exposure at two half-size positions, demands both a spread
gap and EMA96 confirmation before entering, exits fully on a trend
flip or a 2.5% trailing drop instead of hoping for a recovery, and
rests each asset after an exit. Every rule trades a little upside
for a shallower worst drawdown, which is exactly the exchange the
scoring formula rewards.

## Ledger safety

Fills for the current step are applied by the exchange before the
bot sees the later asset lines of that step, so when deciding the
first line the bot cannot yet see the other assets' fill prices.
Buy checks therefore estimate those fills at the previous close
and hold back a safety margin of 1% of the unseen exposure, so a
buy is only sent when it stays affordable even if an unseen fill
price gapped against the account. At the end of each step the bot
recomputes the exact spend and sell quantity of the orders it
decided, from the fills that are visible by then, keeping its
ledger identical to the exchange's. Malformed input lines are
answered with `hold`, and the bot is fully deterministic: no
randomness, no wall clock.
