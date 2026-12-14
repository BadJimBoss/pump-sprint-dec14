"""Early-crossing scalp bot for the pump.fun 6h paper sprint.

Idea, in one paragraph: a fresh pump.fun coin either attracts real money
in its first few slots or it does not, and by the time a tidy momentum
signal has formed the move is usually already over.  So this bot watches
for the first moment a newborn coin's real quote reserve crosses about
2 SOL -- proof that somebody besides the creator showed up -- while
refusing the launches that look like one wallet's exit liquidity: a
single buy over 2 SOL, a creator who has already bought heavily or sold
at all, or a reserve that has already blown past 4 SOL inside one batch
(that price is chased, not early).  It buys once per coin, small, lets
the rare runner run toward a large take-profit with a trailing stop,
cuts only a catastrophic fall, and otherwise leaves on a short time
stop, recycling one of the five position slots quickly.  If the window
is quiet and the twenty-coin guardrail is at risk, the filters relax in
steps late in the run rather than failing the bar outright.

Wire protocol (agent-fun/replay/v2), implemented directly here so the
entry is a single self-contained file: the harness sends one ``hello``
line, then one ``batch`` line per slot (events, marks, fills, account),
and expects exactly one reply line per batch echoing its seq, carrying
the ``orders`` decided on that slot.  Amounts on the wire are u64
decimal strings.  Everything is deterministic: no clock, no randomness,
no environment reads, and candidate ties break on the mint address.
"""

import json
import sys

LAMPORTS = 1_000_000_000

# --- entry filters -------------------------------------------------------
# A coin is considered exactly once: on the first batch where its real
# quote reserve reaches CROSS_SOL.  Missing that moment (or failing a
# filter then) means never buying it -- later strength is somebody
# else's exit, not an entry.
CROSS_SOL = 2.0
MAX_REAL_SOL = 4.0            # already past this in the crossing batch: chased
MAX_AGE_SLOTS = 20            # crossing must happen right after launch
MAX_SINGLE_BUY_SOL = 2.0      # one wallet may not be the whole launch
MAX_CREATOR_BUY_SOL = 2.0     # nor may the creator's own dev buy
# Guardrail insurance: if few distinct coins have been bought deep into
# the window, relax in steps (see relax_level).  A 6h window spans on
# the order of 100k slots, so these are late-window checks only.
RELAX1_SLOT = 60_000
RELAX1_MIN_BOUGHT = 12
RELAX2_SLOT = 85_000
RELAX2_MIN_BOUGHT = 20

# --- sizing and exits ----------------------------------------------------
MAX_STAKE_SOL = 0.035
MIN_STAKE_SOL = 0.012         # above the 0.01 SOL round-trip guardrail
TAKE_PROFIT = 0.80            # let the rare runner pay for the losers
STOP_LOSS = -0.30             # catastrophe only; the time stop does the rest
TRAIL_ARM = 0.25              # trailing stop arms after this gain
TRAIL_DROP = 0.12             # exit if price falls this far from its peak
MAX_HOLD_SLOTS = 100          # under a minute: recycle the slot fast
QUIET_SLOTS = 60              # no trades for this long while held: leave
BUY_SLIPPAGE_BPS = 500        # tight: refuse to chase a pumped fill
SELL_SLIPPAGE_BPS = 1800


class Coin:
    """Everything remembered about one mint."""

    __slots__ = (
        "mint", "created_slot", "creator", "complete", "first_price",
        "price", "real_quote", "virtual_quote", "virtual_token",
        "last_trade_slot", "creator_sold", "buyers", "max_buy_lamports",
        "creator_buy_lamports", "crossed",
    )

    def __init__(self, mint, slot):
        self.mint = mint
        self.created_slot = slot
        self.creator = None
        self.complete = False
        self.first_price = None
        self.price = None
        self.real_quote = 0
        self.virtual_quote = 0
        self.virtual_token = 0
        self.last_trade_slot = slot
        self.creator_sold = False
        self.buyers = set()
        self.max_buy_lamports = 0
        self.creator_buy_lamports = 0
        self.crossed = False       # reserve already reached the trigger

    def update_reserves(self, virtual_token, virtual_quote, real_quote):
        self.virtual_token = virtual_token
        self.virtual_quote = virtual_quote
        self.real_quote = real_quote
        if virtual_token > 0 and virtual_quote > 0:
            self.price = virtual_quote / virtual_token
            if self.first_price is None:
                self.first_price = self.price


class Bot:
    def __init__(self, hello):
        self.hello = hello
        self.caps = hello["caps"]
        fees = hello["fees"]
        self.tx_fee = int(fees["base_fee_lamports"]) + int(
            fees["priority_fee_lamports"])
        self.cash = int(hello["capital"]["lamports"])
        self.coins = {}
        self.positions = {}       # mint -> (token_amount, cost_lamports)
        self.pending = {}         # client_id -> order dict
        self.pending_mints = set()
        self.traded = set()       # mints already bought once: never again
        self.entry_slot = {}      # mint -> slot the buy was decided
        self.peak_ratio = {}      # mint -> best mark/cost ratio seen
        self.counter = 0
        self.first_slot = None    # slot of the first batch, for relaxing

    # -- state folding ----------------------------------------------------
    def coin(self, mint, slot):
        c = self.coins.get(mint)
        if c is None:
            c = Coin(mint, slot)
            self.coins[mint] = c
        return c

    def fold_batch(self, batch):
        slot = batch["slot"]
        for fill in batch["fills"]:
            order = self.pending.pop(fill["client_id"], None)
            if order is not None:
                self.pending_mints.discard(order["mint"])
        account = batch["account"]
        self.cash = int(account["cash_lamports"])
        self.positions = {
            p["mint"]: (int(p["token_amount"]), int(p["cost_lamports"]))
            for p in account["positions"] if int(p["token_amount"]) > 0
        }
        for mark in batch["marks"]:
            c = self.coin(mark["mint"], mark["slot"])
            c.update_reserves(int(mark["virtual_token_reserves"]),
                              int(mark["virtual_quote_reserves"]),
                              int(mark["real_quote_reserves"]))
        touched = []
        for event in batch["events"]:
            mint = event["mint"]
            c = self.coin(mint, event.get("slot", slot))
            kind = event["event"]
            if kind == "CreateEvent":
                c.created_slot = event.get("slot", slot)
                c.creator = event.get("creator") or event.get("user")
                c.update_reserves(int(event["virtual_token_reserves"]),
                                  int(event["virtual_quote_reserves"]), 0)
            elif kind == "TradeEvent":
                c.update_reserves(int(event["virtual_token_reserves"]),
                                  int(event["virtual_quote_reserves"]),
                                  int(event["real_quote_reserves"]))
                amount = int(event["sol_amount"])
                is_buy = bool(event["is_buy"])
                user = event.get("user")
                if is_buy:
                    c.buyers.add(user)
                    if amount > c.max_buy_lamports:
                        c.max_buy_lamports = amount
                    if c.creator and user == c.creator:
                        c.creator_buy_lamports += amount
                elif c.creator and user == c.creator:
                    c.creator_sold = True
                c.last_trade_slot = slot
                touched.append(mint)
            elif kind == "CompleteEvent":
                c.complete = True
        return touched

    # -- order helpers ------------------------------------------------------
    def make_order(self, side, mint, amount, slippage):
        self.counter += 1
        key = "quote_lamports" if side == "buy" else "token_amount"
        order = {
            "side": side,
            "client_id": "o%d" % self.counter,
            "mint": mint,
            key: str(int(amount)),
            "max_slippage_bps": slippage,
        }
        self.pending[order["client_id"]] = order
        self.pending_mints.add(mint)
        return order

    def free_slots(self):
        committed = set(self.positions)
        for order in self.pending.values():
            if order["side"] == "buy":
                committed.add(order["mint"])
        return self.caps["max_open_positions"] - len(committed)

    def free_cash(self):
        free = self.cash
        for order in self.pending.values():
            free -= self.tx_fee
            if order["side"] == "buy":
                free -= int(order["quote_lamports"])
        return free

    # -- exits --------------------------------------------------------------
    def exit_orders(self, slot, budget):
        orders = []
        for mint in sorted(self.positions):
            if len(orders) >= budget:
                break
            if mint in self.pending_mints:
                continue
            coin = self.coins.get(mint)
            if coin is None or coin.complete or coin.price is None:
                continue
            tokens, cost = self.positions[mint]
            if tokens <= 0 or cost <= 0:
                continue
            ratio = coin.price * tokens / cost
            peak = max(self.peak_ratio.get(mint, ratio), ratio)
            self.peak_ratio[mint] = peak
            held = slot - self.entry_slot.get(mint, slot)
            gain = ratio - 1.0
            reason = None
            if gain >= TAKE_PROFIT:
                reason = "take profit"
            elif gain <= STOP_LOSS:
                reason = "stop loss"
            elif peak - 1.0 >= TRAIL_ARM and ratio <= peak * (1 - TRAIL_DROP):
                reason = "trailing stop"
            elif held >= MAX_HOLD_SLOTS:
                reason = "time stop"
            elif slot - coin.last_trade_slot >= QUIET_SLOTS and held > QUIET_SLOTS:
                reason = "went quiet"
            if reason is not None:
                orders.append(self.make_order("sell", mint, tokens,
                                              SELL_SLIPPAGE_BPS))
        return orders

    # -- entries --------------------------------------------------------------
    def relax_level(self, slot):
        """0 normally; 1-2 late in a quiet window, to reach 20 coins."""
        if self.first_slot is None:
            return 0
        elapsed = slot - self.first_slot
        if elapsed >= RELAX2_SLOT and len(self.traded) < RELAX2_MIN_BOUGHT:
            return 2
        if elapsed >= RELAX1_SLOT and len(self.traded) < RELAX1_MIN_BOUGHT:
            return 1
        return 0

    def score_coin(self, coin, slot):
        """Return (score, stake_lamports) or None if the coin is not a buy.

        Called on every coin traded in this batch.  The first batch in
        which the real reserve reaches the trigger is the coin's only
        chance: the crossing is recorded whether or not it is bought,
        so a coin is never chased on a later batch.
        """
        level = self.relax_level(slot)
        cross = (CROSS_SOL, CROSS_SOL, 1.5)[level]
        real_sol = coin.real_quote / LAMPORTS
        if coin.crossed or real_sol < cross:
            return None
        coin.crossed = True
        if coin.complete or coin.creator_sold or coin.price is None:
            return None
        max_real = (MAX_REAL_SOL, 6.0, 8.0)[level]
        max_age = (MAX_AGE_SLOTS, 100, 300)[level]
        max_buy = (MAX_SINGLE_BUY_SOL, 3.0, 4.0)[level] * LAMPORTS
        max_creator = (MAX_CREATOR_BUY_SOL, 3.0, 4.0)[level] * LAMPORTS
        age = slot - coin.created_slot
        if age > max_age or real_sol > max_real:
            return None
        if coin.max_buy_lamports > max_buy:
            return None
        if coin.creator_buy_lamports > max_creator:
            return None
        cap = coin.real_quote * self.caps["max_order_bps_of_real_reserve"] // 10_000
        stake = min(cap * 95 // 100, int(MAX_STAKE_SOL * LAMPORTS))
        if stake < MIN_STAKE_SOL * LAMPORTS:
            return None
        # Prefer broad launches (many distinct buyers) and younger ones.
        score = 10 * len(coin.buyers) - age
        return score, stake

    def entry_orders(self, slot, touched, budget):
        orders = []
        slots = self.free_slots()
        cash = self.free_cash()
        # Candidates are scored even with no free slot, so a crossing
        # that cannot be taken is recorded and never chased later.
        candidates = []
        for mint in dict.fromkeys(touched):  # unique, first-seen order
            if mint in self.traded or mint in self.positions:
                continue
            if mint in self.pending_mints:
                continue
            coin = self.coins.get(mint)
            if coin is None:
                continue
            scored = self.score_coin(coin, slot)
            if scored is not None:
                candidates.append((scored[0], mint, scored[1]))
        # Best score first; mint breaks ties so runs are byte-identical.
        candidates.sort(key=lambda item: (-item[0], item[1]))
        for _score, mint, stake in candidates:
            if len(orders) >= budget or slots <= 0:
                break
            if cash < stake + self.tx_fee:
                continue
            orders.append(self.make_order("buy", mint, stake,
                                          BUY_SLIPPAGE_BPS))
            self.traded.add(mint)
            self.entry_slot[mint] = slot
            self.peak_ratio[mint] = 1.0
            cash -= stake + self.tx_fee
            slots -= 1
        return orders

    def on_batch(self, batch):
        slot = batch["slot"]
        if self.first_slot is None:
            self.first_slot = slot
        touched = self.fold_batch(batch)
        budget = self.caps["max_orders_per_batch"]
        orders = self.exit_orders(slot, budget)
        orders += self.entry_orders(slot, touched, budget - len(orders))
        return orders


def main():
    bot = None
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        message = json.loads(line)
        kind = message.get("type")
        if kind == "hello":
            bot = Bot(message)
        elif kind == "batch":
            orders = bot.on_batch(message) if bot is not None else []
            reply = {"type": "reply", "seq": message["seq"], "orders": orders}
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            return


if __name__ == "__main__":
    main()
