# Strategy — early sniper with latency-aware exits

## What the dev window taught us

Offline analysis of the kit's dev dataset (1,222 coins, 128k events) plus
local grading of the kit's baselines:

- Most coins barely move and die near their create price; ~25% of coins
  2x from create at some point, ~13% 3x, ~4% 10x. The payoff is a
  lottery ticket, not a trend.
- Chasing momentum after the move is priced in loses badly on this
  window: the kit's momentum pilot scores −9.49 SOL, reversion −4.00 SOL,
  sniper −0.47 SOL, equal-weight −0.02 SOL.
- The kit's sniper fails mostly because it force-sells after 10 slots;
  runners need far longer than that to print.
- A latency-free backtest of "buy at the first trade, TP +100% / SL −10%"
  looks great (+0.94 SOL), but the real harness fills every order 2 slots
  after it is decided — buying into a surge means filling higher, selling
  into a dump means filling lower. That latency tax is worth roughly
  5% per round trip and turns the naive sniper negative.

## Entry (0.03 SOL, at most 4 main positions)

A coin is bought once, within 240 slots of its CreateEvent, when all of
these hold on the batch that decides it:

- real quote reserves in [1, 40] SOL (so the 1%-of-reserves size cap
  admits a 0.01+ SOL buy);
- price already up 15–25% from its create price (the coin has proved
  demand; below +15% the tape is noise, above +25% the move is gone);
- at least 3 trades and at least 4 distinct non-creator buyers;
- the creator has not sold, and others have not sold more than half of
  what was bought;
- the batch's last trade on the coin is a **sell** (sell tick): the buy
  fills 2 slots later, so entering on a down-tick means the fill lands
  at or below the decision price;
- buy slippage capped at 2%: a fill worse than that is rejected by the
  harness for free, and the coin is burned rather than chased.

## Exits (whole position, no partials)

Value is the bonding-curve sell value of the position's tokens minus the
1.25% curve fee and one tx fee, against a basis of quote spent plus one
tx fee per buy fill. All comparisons are integer lamport math.

- Take-profit: sell all at +75% of basis.
- Trailing stop: once up 50%, sell all on a 15% fall from the peak value.
- Hard stop: sell all at −15% of basis.
- Time limit: sell all after 300 slots held unless up at least 50%.
- Creator sells while held: sell all at once.
- Take-profit, trailing and time-limit exits wait for a **buy tick**;
  stop-loss and creator-sell exits fire immediately. A sell the harness
  rejects on slippage is retried next batch (a rejected sell strands
  nothing); a rejected buy burns the coin.

## Guardrails

- Max 0.12 SOL of cost on the books at once (4 × 0.03), so max drawdown
  stays far under the 50% cap even if every open position stops out.
- Probe round trips (0.01 SOL buy, sell as soon as it lands) fire only
  when the bot's own traded-coin count lags a 25-coins-per-day pace, so
  the run still clears the 20-coin minimum bar on a quiet window.
- Deterministic: a pure function of the batches — no clock, no randomness,
  no environment reads. Two graded executions produce byte-identical
  action logs (verified locally).

## Local dev grade (kit's `grade-local`, process driver)

- Net PnL: **−68,987,799 lamports (−0.069 SOL)**, max drawdown 0.0071,
  54 round trips, 54 distinct coins, 8 winners / 46 losers.
- Honest note: this is still slightly negative on the dev window — the
  per-round-trip fee drag (~0.001 SOL: 1.25% curve fee each way plus tx
  fees) roughly equals the price edge the filters find. It is the best of
  9 graded variants (v1 −0.322, momentum pilot −9.49, sniper −0.47); the
  final window is a different 24h of data, and the design choices that
  got here (tight slippage, tick-aware entries, strict 15–25% run-up
  filter) are the ones that generalised best across the variants tested.
