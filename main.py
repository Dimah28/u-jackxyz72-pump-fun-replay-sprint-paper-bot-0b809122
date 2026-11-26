"""Elite completer hunter for the pump.fun replay (agent-fun/replay/v2).

Self-contained: this one file speaks the replay protocol on stdin/stdout
(hello / batch / done, one reply per batch) and holds the whole strategy.
Standard library only. Deterministic by construction: a pure function of
the batches the harness sends -- no clock, no randomness, no environment
reads, no network. Dictionaries keep insertion order, so two executions
produce byte-identical action logs.

What the dev window taught (offline analysis of the kit's dataset, then
local grading of 9 early-sniper variants, a VWAP scalper, dip-buying,
pyramiding, creator-buy filters and late entries -- all negative):
  * Most coins spike on their first trades and then mean-revert to their
    create price. Buying the early frenzy at ~1.2x and selling later loses
    ~17% a coin; every exit rule tried (TP 1.2x-5x, trailing stops, holds
    to the end) stays negative, because only ~3% of coins ever end above
    their early entry price.
  * The only real money is the handful of coins whose bonding curve
    COMPLETES (14.7x the create price). 28 of the window's 35 completers
    finish in the same slot they are created -- no bot can catch those.
    The 7 slow completers take 345-2205 slots, and they look different
    while they are still running: after 60 slots they already hold
    13-55 SOL of real reserves, 30-170 distinct buyers, 20-55 SOL of net
    buying, and a price 2.1x-8.0x the create price.
  * So this bot buys almost nothing. It watches every coin for 60 slots
    and enters ONLY when the tape proves a stampede: >= 50 trades,
    >= 70 distinct buyers, >= 30 SOL of net buying in the last 60 slots,
    price >= 2.5x the create price and still within 30% of its window
    high, creator not sold. Stake is 0.05 SOL (the 1% of real reserves
    cap is not binding at these reserve sizes). Then it simply holds:
    no take-profit, no stop -- a completer pays 14.7x, and the exit is
    only the curve completing (the harness closes it) or 14400 slots
    without a trade. On the dev window that filter fires 4 times and
    catches 3 of the 7 slow completers.
  * Probe round trips (0.01 SOL buy, sell as soon as it lands) only fire
    when the traded-coin count lags its pace target, so the run still
    clears the 20-coin minimum bar on a window where the elite filter
    stays quiet. Probes use the fifth position slot; at most 4 elite
    positions are open at once.

Fill math mirrors the bonding curve: a sell of t tokens against (vq, vt)
pays floor(t*vq/(vt+t)) minus the 1.25% curve fee (95 + 30 bps), and a
buy's token count follows the exact-in formula. All comparisons are done
in integer lamports, so no float drift can split the two graded runs.
"""

import json
import sys

LAMPORTS_PER_SOL = 1_000_000_000

# --- strategy constants (lamports unless noted) ---
STAKE_LAMPORTS = 50_000_000          # 0.05 SOL per elite coin
MIN_BUY_LAMPORTS = 10_000_000        # 0.01 SOL: the round-trip minimum
MIN_REAL_SOL = 1_000_000_000         # elite entry needs >= 1 SOL reserves
OBS_SLOTS = 60                       # observation window after CreateEvent
MIN_TRADES_W = 50                    # ... >= 50 trades in the window
MIN_BUYERS_W = 70                    # ... >= 70 distinct buyers
MIN_NET_BUY = 30_000_000_000         # ... >= 30 SOL net buying
MIN_MULT_BPS = 25_000                # ... price >= 2.5x the create price
MAX_PULLBACK_BPS = 3_000             # ... and within 30% of window high
MAX_ELITE_POSITIONS = 4              # 5th open slot is kept for probes
DEATH_SLOTS = 14_400                 # sell if no trade for this long
BUY_SLIPPAGE_BPS = 200
SELL_SLIPPAGE_BPS = 200
CURVE_FEE_BPS = 1_250                # 95 protocol + 30 creator
PROBE_LAMPORTS = 10_000_000          # 0.01 SOL probe round trip
PROBE_MIN_REAL_SOL = 1_500_000_000   # probe needs >= 1.5 SOL reserves
TARGET_COINS = 25                    # probe pacing target
PACE_SECONDS = 86_400                # ... over a full day of block time
MAX_PROBES_OPEN = 1


def ceil_div(a, b):
    return -(-a // b)


def sell_value_lamports(tokens, vq, vt):
    """Lamports a sell of `tokens` pays after curve fees (integer math)."""
    if tokens <= 0 or vt <= 0:
        return 0
    gross = (tokens * vq) // (vt + tokens)
    return gross - ceil_div(gross * CURVE_FEE_BPS, 10_000)


class Curve:
    __slots__ = ("mint", "created_slot", "vq", "vt", "rq", "rt",
                 "vq0", "vt0", "complete", "creator", "dev_sold",
                 "last_trade_slot", "done", "decided", "tape")

    def __init__(self, mint, created_slot, vq, vt, rt, creator):
        self.mint = mint
        self.created_slot = created_slot
        self.vq = vq
        self.vt = vt
        self.vq0 = vq
        self.vt0 = vt
        self.rq = 0
        self.rt = rt
        self.complete = False
        self.creator = creator
        self.dev_sold = False
        self.last_trade_slot = created_slot
        self.done = False
        self.decided = False
        # (slot, is_buy, sol_lamports, user, mult_bps) for window trades;
        # mult_bps is price/create-price in bps at that trade.
        self.tape = []


class Held:
    __slots__ = ("opened_slot", "basis", "exiting", "buys")

    def __init__(self, opened_slot, basis):
        self.opened_slot = opened_slot
        self.basis = basis
        self.exiting = False
        self.buys = 0


class Bot:
    def __init__(self, hello):
        self.hello = hello
        self.cash = int(hello["capital"]["lamports"])
        self.caps = hello["caps"]
        self.tx_fee = (int(hello["fees"]["base_fee_lamports"])
                       + int(hello["fees"]["priority_fee_lamports"]))
        self.curves = {}          # mint -> Curve, first-seen order
        self.positions = {}       # mint -> (token_amount, cost_lamports)
        self.pending = {}         # client_id -> order dict
        self.held = {}            # mint -> Held (elite positions)
        self.probes = {}          # mint -> True once its buy has landed
        self.next_id = 1
        self.my_fills = 0
        self.my_coins = set()
        self.first_time = None
        self.last_time = None
        self.slot = -1

    # -- protocol helpers -------------------------------------------------
    def fresh_id(self):
        cid = "o%d" % self.next_id
        self.next_id += 1
        return cid

    def max_buy(self, curve):
        if curve is None or curve.complete:
            return 0
        return curve.rq * self.caps["max_order_bps_of_real_reserve"] // 10_000

    def committed_count(self):
        mints = set(self.positions)
        for order in self.pending.values():
            if order["side"] == "buy":
                mints.add(order["mint"])
        return len(mints)

    def free_cash(self):
        free = self.cash
        for order in self.pending.values():
            free -= self.tx_fee
            if order["side"] == "buy":
                free -= int(order["quote_lamports"])
        return free

    def has_pending(self, mint, side):
        for order in self.pending.values():
            if order["mint"] == mint and order["side"] == side:
                return True
        return False

    def window_stats(self, curve):
        """(trades, buyers, net_buy_lamports, high_mult_bps) in the window.

        mult is price/create-price in bps, cross-multiplied in integers.
        Trades older than OBS_SLOTS are pruned first.
        """
        slot = self.slot
        tape = curve.tape
        while tape and tape[0][0] <= slot - OBS_SLOTS:
            tape.pop(0)
        buyers = set()
        net_buy = 0
        high = 0
        for (tslot, is_buy, sol, user, mult_bps) in tape:
            if is_buy:
                net_buy += sol
                if user != curve.creator:
                    buyers.add(user)
            else:
                net_buy -= sol
            if mult_bps > high:
                high = mult_bps
        return len(tape), len(buyers), net_buy, high

    # -- batch processing -------------------------------------------------
    def on_batch(self, batch):
        self.slot = batch["slot"]
        traded = []               # mints with a trade this batch, in order
        seen_traded = set()
        for fill in batch["fills"]:
            cid = fill["client_id"]
            order = self.pending.pop(cid, None)
            if fill["status"] == "filled" and not cid.startswith("_"):
                self.my_fills += 1
                self.my_coins.add(fill["mint"])
                if fill["side"] == "buy":
                    held = self.held.get(fill["mint"])
                    if held is not None:
                        held.buys += 1
            elif (order is not None and fill["status"] in ("rejected", "failed")):
                # A rejected SELL paid nothing and changed nothing: clear
                # the exiting flag so the position is decided again next
                # batch instead of stranding its slot. A rejected BUY is
                # different: the coin already proved too volatile to enter
                # cleanly, so it stays burned -- retrying a stampede coin
                # until it fills is how the latency tax gets paid.
                if order["side"] == "sell":
                    held = self.held.get(fill["mint"])
                    if held is not None:
                        held.exiting = False
        # Account snapshot is authoritative for cash and positions.
        self.cash = int(batch["account"]["cash_lamports"])
        self.positions = {}
        for pos in batch["account"]["positions"]:
            tokens = int(pos["token_amount"])
            if tokens > 0:
                self.positions[pos["mint"]] = (tokens, int(pos["cost_lamports"]))
        for mark in batch["marks"]:
            curve = self.curves.get(mark["mint"])
            if curve is not None:
                curve.vq = int(mark["virtual_quote_reserves"])
                curve.vt = int(mark["virtual_token_reserves"])
                curve.rq = int(mark["real_quote_reserves"])
                curve.rt = int(mark["real_token_reserves"])
        for event in batch["events"]:
            if event.get("block_time") is not None:
                t = event["block_time"]
                if self.first_time is None:
                    self.first_time = t
                if self.last_time is None or t > self.last_time:
                    self.last_time = t
            kind = event["event"]
            mint = event["mint"]
            if kind == "CreateEvent":
                curve = Curve(mint, event["slot"],
                              int(event["virtual_quote_reserves"]),
                              int(event["virtual_token_reserves"]),
                              int(event["real_token_reserves"]),
                              event["creator"])
                self.curves[mint] = curve
            elif kind == "TradeEvent":
                curve = self.curves.get(mint)
                if curve is None:
                    curve = Curve(mint, event["slot"],
                                  int(event["virtual_quote_reserves"]),
                                  int(event["virtual_token_reserves"]),
                                  int(event["real_token_reserves"]),
                                  event.get("creator", ""))
                    self.curves[mint] = curve
                curve.vq = int(event["virtual_quote_reserves"])
                curve.vt = int(event["virtual_token_reserves"])
                curve.rq = int(event["real_quote_reserves"])
                curve.rt = int(event["real_token_reserves"])
                curve.last_trade_slot = event["slot"]
                sol = int(event["sol_amount"])
                mult_bps = (curve.vq * curve.vt0 * 10_000
                            // (curve.vt * curve.vq0)) if curve.vt > 0 else 0
                curve.tape.append((event["slot"], event["is_buy"], sol,
                                   event["user"], mult_bps))
                if event["is_buy"]:
                    pass
                elif event["user"] == curve.creator:
                    curve.dev_sold = True
                if mint not in seen_traded:
                    seen_traded.add(mint)
                    traded.append(mint)
            else:  # CompleteEvent
                curve = self.curves.get(mint)
                if curve is not None:
                    curve.complete = True
                    curve.done = True

        orders = []
        cap = self.caps["max_orders_per_batch"]

        # 1. Elite exits: only the death rule -- sell a position whose
        #    curve has not traded for DEATH_SLOTS. No TP, no stop: a
        #    completer pays 14.7x and must not be sold early.
        for mint in list(self.held):
            if len(orders) >= cap:
                break
            pos = self.positions.get(mint)
            curve = self.curves.get(mint)
            held = self.held[mint]
            if pos is None:
                if not self.has_pending(mint, "buy"):
                    del self.held[mint]
                continue
            if curve is None or curve.complete or held.exiting:
                continue
            if self.has_pending(mint, "sell"):
                continue
            if self.slot - curve.last_trade_slot < DEATH_SLOTS:
                continue
            tokens, _cost = pos
            held.exiting = True
            orders.append({"side": "sell", "mint": mint,
                           "token_amount": str(tokens),
                           "max_slippage_bps": SELL_SLIPPAGE_BPS})

        # 2. Probe sells: the probe's buy has landed, sell it all at once.
        for mint in list(self.probes):
            if len(orders) >= cap:
                break
            pos = self.positions.get(mint)
            curve = self.curves.get(mint)
            if pos is None:
                if not self.has_pending(mint, "buy"):
                    del self.probes[mint]
                continue
            if curve is None or curve.complete:
                continue
            if self.has_pending(mint, "sell"):
                continue
            tokens, _cost = pos
            orders.append({"side": "sell", "mint": mint,
                           "token_amount": str(tokens),
                           "max_slippage_bps": SELL_SLIPPAGE_BPS})
            self.probes[mint] = True

        # 3. Elite entries: only a proven stampede, observed for a full
        #    window, with the tape to back it.
        free = self.free_cash()
        for mint in traded:
            if len(orders) >= cap:
                break
            curve = self.curves.get(mint)
            if curve is None or curve.complete or curve.done:
                continue
            if curve.decided:
                continue
            if mint in self.held or mint in self.probes:
                continue
            if self.has_pending(mint, "buy"):
                continue
            age = self.slot - curve.created_slot
            if age < OBS_SLOTS:
                continue
            if self.committed_count() >= self.caps["max_open_positions"]:
                break
            if len(self.held) >= MAX_ELITE_POSITIONS:
                break
            if curve.rq < MIN_REAL_SOL:
                continue
            if curve.dev_sold:
                curve.decided = True
                continue
            # Window stats over the last OBS_SLOTS of tape.
            n_trades, n_buyers, net_buy, high_bps = self.window_stats(curve)
            if n_trades < MIN_TRADES_W or n_buyers < MIN_BUYERS_W:
                continue
            if net_buy < MIN_NET_BUY:
                continue
            # Live price >= 2.5x create, cross-multiplied in integers.
            live_bps = (curve.vq * curve.vt0 * 10_000
                        // (curve.vt * curve.vq0)) if curve.vt > 0 else 0
            if live_bps < MIN_MULT_BPS:
                continue
            # Pullback guard: live price within 30% of the window high.
            if live_bps * 10_000 < high_bps * (10_000 - MAX_PULLBACK_BPS):
                continue
            amount = min(STAKE_LAMPORTS, self.max_buy(curve))
            if amount < MIN_BUY_LAMPORTS:
                continue
            if free < amount + self.tx_fee:
                continue
            orders.append({"side": "buy", "mint": mint,
                           "quote_lamports": str(amount),
                           "max_slippage_bps": BUY_SLIPPAGE_BPS})
            curve.decided = True
            self.held[mint] = Held(self.slot, 0)
            free -= amount + self.tx_fee

        # 4. Probe buys: only when the traded-coin count lags its pace.
        if (len(self.probes) < MAX_PROBES_OPEN
                and self.first_time is not None and self.last_time is not None):
            pace = (self.last_time - self.first_time) / PACE_SECONDS
            if pace > 1:
                pace = 1
            need = len(self.my_coins) < int(TARGET_COINS * pace + 0.999999) \
                if pace > 0 else False
            if need:
                for mint in traded:
                    if len(orders) >= cap or len(self.probes) >= MAX_PROBES_OPEN:
                        break
                    if mint in self.held or mint in self.probes:
                        continue
                    if mint in self.my_coins:
                        continue
                    if self.has_pending(mint, "buy"):
                        continue
                    if mint in self.positions:
                        continue
                    curve = self.curves.get(mint)
                    if curve is None or curve.complete:
                        continue
                    if curve.rq < PROBE_MIN_REAL_SOL:
                        continue
                    if free < PROBE_LAMPORTS + 2 * self.tx_fee:
                        break
                    if self.committed_count() >= self.caps["max_open_positions"]:
                        break
                    orders.append({"side": "buy", "mint": mint,
                                   "quote_lamports": str(PROBE_LAMPORTS),
                                   "max_slippage_bps": BUY_SLIPPAGE_BPS})
                    self.probes[mint] = False
                    free -= PROBE_LAMPORTS + self.tx_fee

        # Assign client ids in send order and record pending orders.
        out = []
        for order in orders:
            order = dict(order)
            order["client_id"] = self.fresh_id()
            out.append(order)
            self.pending[order["client_id"]] = order
        return out


def main():
    hello = None
    bot = None
    batches = 0
    for raw in sys.stdin.buffer:
        line = raw.strip()
        if not line:
            continue
        msg = json.loads(line.decode("utf-8"))
        kind = msg.get("type")
        if kind == "hello":
            if msg.get("protocol") != "agent-fun/replay/v2":
                raise SystemExit("unsupported protocol: %r" % (msg.get("protocol"),))
            hello = msg
            bot = Bot(msg)
        elif kind == "batch":
            if bot is None:
                raise SystemExit("batch before hello")
            orders = bot.on_batch(msg)
            reply = json.dumps({"type": "reply", "seq": msg["seq"],
                                "orders": orders},
                               separators=(",", ":"), ensure_ascii=False)
            sys.stdout.write(reply + "\n")
            sys.stdout.flush()
            batches += 1
        elif kind == "done":
            return 0
        else:
            raise SystemExit("unknown message type: %r" % (kind,))
    raise SystemExit("input ended before done (after %d batches)" % batches)


if __name__ == "__main__":
    main()
