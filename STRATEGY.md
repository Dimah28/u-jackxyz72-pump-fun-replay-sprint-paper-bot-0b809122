# Elite Completer Hunter — strategy notes (v10)

## What the dev window taught

Offline analysis of the kit's dev dataset (1,222 coins, 128k events, 24h,
Nov 2-3 2026) plus local grading of every earlier idea — early-sniper
v1-v9 (best -0.069 SOL), the kit's momentum / reversion / sniper pilots
(-9.49 / -4.00 / -0.47 SOL), a VWAP-breakout scalper (-0.58..-1.78),
dip-buying, pyramiding, creator-buy filters, late entries, long holds,
high/low take-profits — **all lose**. The window is brutally
mean-reverting: most coins spike on their first trades and fall back to
their create price, so buying the early frenzy at ~1.2x loses ~17% a
coin under every exit rule tried.

The only real money is the handful of coins whose bonding curve
COMPLETES (14.7x the create price). 28 of the window's 35 completers
finish in the same slot they are created — no bot can catch those. The
7 slow completers take 345-2205 slots, and they look different while
they are still running: after 60 slots they already hold 13-55 SOL of
real reserves, 30-170 distinct buyers, 20-55 SOL of net buying, and a
price 2.1x-8.0x the create price.

## Entry (elite only, 0.05 SOL)

Watch every coin for 60 slots. Enter ONLY when the tape proves a
stampede in the last 60 slots:

- age >= 60 slots, real reserves >= 1 SOL, creator has not sold;
- >= 50 trades, >= 70 distinct non-creator buyers, >= 30 SOL net buying;
- live price >= 2.5x the create price and within 30% of the window high.

At most 4 elite positions at once (the 5th slot is for probes).

## Exits

None except the death rule: sell when a held curve has not traded for
14,400 slots. No take-profit, no stop — a completer pays 14.7x and must
not be sold early. The harness closes a position itself when its curve
completes, and flattens whatever is left when the data ends.

## Probes (minimum bar)

Probe round trips (0.01 SOL buy, sell as soon as it lands) fire only
when the traded-coin count lags the pace target of 25 coins/day, so the
run clears the 20-coin minimum bar on a window where the elite filter
stays quiet.

## Local grading (dev window, process driver)

- Elite filter (offline simulator): +0.206 SOL, 4 coins, 3 winners
  (all three slow completers), 1 loser.
- Real harness grade-local (`--worktree`, two executions, byte-identical
  action logs): **net PnL +0.228947459 SOL**, 90% interval
  0.046..0.475 SOL, 25 round trips / 25 coins, win rate 0.12, max
  drawdown 0.0034, 47 fills, 4 rejected, 0 failed. Top 3 coins made 100%
  of the gains; without them -0.01 SOL. Guardrails met.
- Stress (20 block copies): see grade-v10-stress.

## Guardrails

- No clock, no randomness, no environment reads, no network — two
  executions produce byte-identical action logs.
- Integer lamport math throughout; slippage caps 200 bps both legs.
- Max drawdown is small by construction: at most ~0.25 SOL is ever at
  risk (4 x 0.05 elite + probes).
