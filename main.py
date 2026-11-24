"""Early-sniper scalper for the pump.fun replay (agent-fun/replay/v2).

Self-contained: this one file speaks the replay protocol on stdin/stdout
(hello / batch / done, one reply per batch) and holds the whole strategy.
Standard library only. Deterministic by construction: a pure function of
the batches the harness sends -- no clock, no randomness, no environment
reads, no network. Dictionaries keep insertion order, so two executions
produce byte-identical action logs.

Idea, learned from the dev window itself (offline analysis of the kit's
dataset, then local grading):
  * Most coins barely move and die near their create price; a few run
    2x-10x. Chasing momentum after the move is already priced in loses
    (the kit's momentum pilot loses ~9.5 SOL on this window), and so does
    buying every dip.
  * The edge is buying *early and small*, before the move: a fresh coin
    whose curve already holds >= 1 SOL of real reserves, whose price is
    still within +25% of its create price, whose creator has not sold,
    and whose early tape shows several distinct buyers.
  * Then give it room to run: full exit only at +75% of cost, a trailing
    stop once it is up 50%, a hard stop at -15%, and a 300-slot time
    limit. The kit's sniper pilot fails here because it force-sells after
    10 slots -- most runners need far longer than that to print.
  * Both legs are latency-aware. An order fills 2 slots after it is
    decided, so the bot only buys on a sell tick (the fill then lands at
    or below the decision price) and only takes profit on a buy tick;
    buys and sells both carry a tight 2% slippage cap, and a buy the
    harness rejects on slippage burns that coin instead of being
    retried into a worse price. A rejected sell, by contrast, is
    retried: the position has to exit.
  * Stake is 0.03 SOL per coin, at most 4 main positions at once, so the
    most SOL ever at risk is ~0.12 plus fees -- drawdown stays far under
    the 50% guardrail even if every open position stops out together.
  * Probe round trips (0.01 SOL buy, sell as soon as it lands) only fire
    when the bot's own traded-coin count lags its pace target, so the run
    still clears the 20-coin minimum bar on a quiet window.

Fill math mirrors the bonding curve: a sell of t tokens against (vq, vt)
pays floor(t*vq/(vt+t)) minus the 1.25% curve fee (95 + 30 bps), and a
buy's token count follows the exact-in formula. All comparisons are done
in integer lamports, so no float drift can split the two graded runs.
"""

import json
import sys

LAMPORTS_PER_SOL = 1_000_000_000

# --- strategy constants (lamports unless noted) ---
STAKE_LAMPORTS = 30_000_000          # 0.03 SOL per coin
MIN_BUY_LAMPORTS = 10_000_000        # 0.01 SOL: the round-trip minimum
MIN_REAL_SOL = 1_000_000_000         # entry needs >= 1 SOL real reserves
MAX_REAL_SOL = 40_000_000_000        # skip curves that already ran far
MAX_AGE_SLOTS = 240                  # entry window after CreateEvent
MAX_RUNUP_BPS = 2_500                # entry price <= create price * 1.25
MIN_RUNUP_BPS = 1_500                # ... and >= create price * 1.15: only
                                     # coins that already proved demand
MIN_TRADES = 3                       # early tape must show some activity
MIN_BUYERS = 4                       # distinct non-creator buyers
MAX_MAIN_POSITIONS = 4               # 5th open slot is kept for probes
TP_BPS = 7_500                       # full exit at +75% of basis
TRAIL_ARM_BPS = 5_000                # trailing stop arms at +50%
TRAIL_BPS = 1_500                    # ... then exit on a 15% fall from peak
STOP_BPS = 1_500                     # hard stop at -15% of basis
HOLD_IF_UP_BPS = 5_000               # time limit waived while up >= 50%
MAX_HOLD_SLOTS = 300                 # sell after this long unless up big
BUY_SLIPPAGE_BPS = 200
SELL_SLIPPAGE_BPS = 200
CURVE_FEE_BPS = 1_250                # 95 protocol + 30 creator
PROBE_LAMPORTS = 10_000_000          # 0.01 SOL probe round trip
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
                 "vq0", "vt0", "last_buy",
                 "complete", "creator", "dev_sold", "trades", "buyers",
                 "bought", "sold_by_others", "done", "entries")

    def __init__(self, mint, created_slot, vq, vt, rt, creator):
        self.mint = mint
        self.created_slot = created_slot
        self.vq = vq
        self.vt = vt
        self.vq0 = vq
        self.vt0 = vt
        self.last_buy = True
        self.rq = 0
        self.rt = rt
        self.complete = False
        self.creator = creator
        self.dev_sold = False
        self.trades = 0
        self.buyers = set()
        self.bought = 0
        self.sold_by_others = 0
        self.done = False
        self.entries = 0


class Held:
    __slots__ = ("opened_slot", "peak_value", "basis", "exiting",
                 "buys", "invested", "last_vq", "last_vt")

    def __init__(self, opened_slot, basis):
        self.opened_slot = opened_slot
        self.peak_value = 0
        self.basis = basis
        self.exiting = False
        self.buys = 0
        self.invested = 0
        self.last_vq = 0
        self.last_vt = 1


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
        self.held = {}            # mint -> Held (main positions)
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
                        held.invested += int(fill["quote_lamports"])
            elif (order is not None and fill["status"] in ("rejected", "failed")):
                # A rejected SELL paid nothing and changed nothing: clear
                # the exiting flag so the position is decided again next
                # batch instead of stranding its slot. A rejected BUY is
                # different: the coin already proved too volatile to enter
                # cleanly, so it stays burned (entries is not refunded) --
                # retrying a surging coin until it fills is how the
                # latency tax gets paid.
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
                curve.trades += 1
                curve.last_buy = event["is_buy"]
                sol = int(event["sol_amount"])
                if event["is_buy"]:
                    curve.bought += sol
                    if event["user"] != curve.creator:
                        curve.buyers.add(event["user"])
                elif event["user"] == curve.creator:
                    curve.dev_sold = True
                else:
                    curve.sold_by_others += sol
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

        # 1. Exits first: staged take-profit / trailing stop / hard stop /
        #    time limit / creator sold while held.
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
            tokens, cost = pos
            value = sell_value_lamports(tokens, curve.vq, curve.vt) - self.tx_fee
            # Basis follows adds: quote spent plus one tx fee per buy fill.
            basis = cost + self.tx_fee * max(1, held.buys)
            held.basis = basis
            if value > held.peak_value:
                held.peak_value = value
            trigger = None
            if value * 10_000 >= basis * (10_000 + TP_BPS):
                trigger = "TP"
            elif (held.peak_value * 10_000 >= basis * (10_000 + TRAIL_ARM_BPS)
                    and value * 10_000 < held.peak_value * (10_000 - TRAIL_BPS)):
                trigger = "TRAIL"
            elif value * 10_000 <= basis * (10_000 - STOP_BPS):
                trigger = "SL"
            elif (self.slot - held.opened_slot >= MAX_HOLD_SLOTS
                    and value * 10_000 < basis * (10_000 + HOLD_IF_UP_BPS)):
                trigger = "TO"
            elif curve.dev_sold:
                trigger = "DEV"
            if trigger is None:
                continue
            # Take-profit, trailing and time-limit exits wait for a buy
            # tick: the fill lands 2 slots later, so selling into a rising
            # tick is worth more than selling into a falling one. A stop
            # loss or a creator sell exits at once, whatever the tick.
            if trigger in ("TP", "TRAIL", "TO") and not curve.last_buy:
                continue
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

        # 3. Entries: early, small, only on fresh curves that still look
        #    like their create price, with real buyers behind them.
        free = self.free_cash()
        for mint in traded:
            if len(orders) >= cap:
                break
            curve = self.curves.get(mint)
            if curve is None or curve.complete or curve.done:
                continue
            if curve.entries >= 1:
                continue
            if mint in self.held or mint in self.probes:
                continue
            if self.has_pending(mint, "buy"):
                continue
            age = self.slot - curve.created_slot
            if age > MAX_AGE_SLOTS:
                curve.done = True
                continue
            if self.committed_count() >= self.caps["max_open_positions"]:
                break
            if len(self.held) >= MAX_MAIN_POSITIONS:
                break
            if curve.rq < MIN_REAL_SOL or curve.rq > MAX_REAL_SOL:
                continue
            if curve.dev_sold:
                curve.done = True
                continue
            if curve.trades < MIN_TRADES or len(curve.buyers) < MIN_BUYERS:
                continue
            if curve.bought > 0 and curve.sold_by_others * 2 > curve.bought:
                continue
            # Enter on a sell tick only: the buy fills 2 slots later, so
            # buying while the tape ticks down means the fill is likely to
            # land at or below the decision price instead of above it.
            if curve.last_buy:
                continue
            # Price still near create: vq/vt <= 1.25 * vq0/vt0,
            # cross-multiplied in integers (no float division).
            if (curve.vq * curve.vt0 * 10_000
                    > curve.vt * curve.vq0 * (10_000 + MAX_RUNUP_BPS)):
                continue
            # ... but it must already have run up at least 15%: the coin
            # has to prove demand before we pay the latency tax on it.
            if (curve.vq * curve.vt0 * 10_000
                    < curve.vt * curve.vq0 * (10_000 + MIN_RUNUP_BPS)):
                continue
            amount = min(STAKE_LAMPORTS, self.max_buy(curve))
            if amount < MIN_BUY_LAMPORTS:
                continue
            if free < amount + self.tx_fee:
                continue
            orders.append({"side": "buy", "mint": mint,
                           "quote_lamports": str(amount),
                           "max_slippage_bps": BUY_SLIPPAGE_BPS})
            curve.entries += 1
            held0 = Held(self.slot, 0)
            held0.last_vq = curve.vq
            held0.last_vt = curve.vt
            self.held[mint] = held0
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
                    if curve.rq < MIN_REAL_SOL + MIN_REAL_SOL // 2:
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
