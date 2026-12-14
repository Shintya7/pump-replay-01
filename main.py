"""Selective momentum paper-trading bot for the agent-fun/replay/v2 hello/batch/orders protocol.

The harness sends a hello, then one batch per slot; each batch carries the
slot's events, marks, fills and account, and the bot answers with orders.
Strategy, in one paragraph: only buy coins that already have real liquidity
on the curve and a crowd behind them -- several distinct buyers, buy volume
clearly ahead of sell volume over the last few minutes, and a price that has
risen a healthy amount without going parabolic. Size is a fraction of the
10 SOL bankroll scaled by signal strength and hard-capped by the harness
size cap (1% of real reserves), free cash and a per-coin cost ceiling.
Winners get one pyramid add on confirmed strength; a position is cut on a
stop-loss, trailed once it is well in profit, half-sold into a big spike,
and time-stopped so the five position slots keep turning over (the
guardrails want round trips on at least 20 distinct coins). Everything is
decided from slot numbers and curve reserves in the batch stream: no clock,
no randomness, no network, so two runs produce identical orders.
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL

# --- entry filters -----------------------------------------------------------
MIN_REAL_QUOTE = 6 * SOL          # curve must hold real SOL: exit liquidity exists
MAX_REAL_QUOTE = 78 * SOL         # stay clear of graduation / completion
MIN_TRADES = 10                   # tape must show a crowd, not one wallet
MIN_BUYERS = 5                    # distinct buyers in the recent window
MIN_BUY_SHARE = 0.60              # buy volume share of recent volume
MIN_MOMENTUM = 0.06               # price up at least 6% over the lookback
MAX_MOMENTUM = 1.60               # ...but not already vertical (chasing tops)
LOOKBACK_SLOTS = 375              # ~2.5 minutes of slots for the momentum read
WINDOW_SLOTS = 750                # ~5 minutes for volume / buyer windows
COOLDOWN_SLOTS = 1500             # no re-entry on a coin we just exited
MAX_COIN_AGE_SLOTS = 27000        # ignore stale coins created long ago

# --- sizing / risk -----------------------------------------------------------
BASE_STAKE = SOL // 2             # 0.50 SOL before signal scaling
MAX_COIN_COST = 14 * SOL // 10    # 1.4 SOL total cost ceiling per coin
MIN_ORDER = SOL // 50             # 0.02 SOL: below this fees eat the trade
STOP_LOSS = -0.20                 # cut at -20% versus average cost
TRAIL_ARM = 0.30                  # trailing stop arms at +30%
TRAIL_GIVEBACK = 0.16             # ...and exits 16% below the peak price
SPIKE_TAKE = 0.85                 # sell half into a +85% spike
PYRAMID_AT = 0.18                 # add once when up 18% with flow intact
MAX_HOLD_SLOTS = 6750             # ~45 min hard time stop
SOFT_HOLD_SLOTS = 3375            # ~22 min: leave if it has not worked
STALE_SLOTS = 900                 # no tape for ~6 min while held: leave
BUY_SLIPPAGE_BPS = 700
SELL_SLIPPAGE_BPS = 900


class Coin:
    """Rolling tape statistics for one mint, built only from batch events."""

    __slots__ = ("prices", "flows", "buyers", "trades", "last_trade_slot",
                 "peak_price", "first_seen_slot")

    def __init__(self, slot):
        self.prices = deque()     # (slot, price) samples, oldest first
        self.flows = deque()      # (slot, buy_lamports, sell_lamports)
        self.buyers = deque()     # (slot, user) for buy trades
        self.trades = 0
        self.last_trade_slot = slot
        self.peak_price = 0.0
        self.first_seen_slot = slot


class Bot:
    def __init__(self):
        self.coins = {}
        self.first_slot = None
        self.entry_slot = {}      # mint -> slot we first bought it
        self.peak_seen = {}       # mint -> highest price while held
        self.adds = {}            # mint -> pyramid adds already used
        self.halved = set()       # mints that already took spike profit
        self.exited_at = {}       # mint -> slot of last full exit
        self.round_trips = set()  # mints bought and later fully sold
        self.bought = set()
        self.equity_peak = 0
        self.orders_sent = 0

    # -- tape bookkeeping -----------------------------------------------------
    def observe(self, batch):
        slot = batch["slot"]
        if self.first_slot is None:
            self.first_slot = slot
        for event in batch["events"]:
            if event.get("event") != "TradeEvent":
                continue
            mint = event["mint"]
            coin = self.coins.get(mint)
            if coin is None:
                coin = self.coins[mint] = Coin(slot)
            coin.trades += 1
            coin.last_trade_slot = slot
            amount = int(event.get("quote_amount") or event.get("sol_amount") or 0)
            if event.get("is_buy"):
                coin.flows.append((slot, amount, 0))
                coin.buyers.append((slot, event.get("user", "")))
            else:
                coin.flows.append((slot, 0, amount))
            price = self.price_of(event)
            if price > 0:
                if not coin.prices or coin.prices[-1][0] != slot:
                    coin.prices.append((slot, price))
                else:
                    coin.prices[-1] = (slot, price)
                if price > coin.peak_price:
                    coin.peak_price = price
            self.prune(coin, slot)

    @staticmethod
    def price_of(source):
        """Lamports per raw token unit from virtual reserves, 0 if unknown."""
        try:
            vq = int(source["virtual_quote_reserves"])
            vt = int(source["virtual_token_reserves"])
        except (KeyError, TypeError, ValueError):
            return 0.0
        return vq / vt if vt > 0 and vq > 0 else 0.0

    @staticmethod
    def prune(coin, slot):
        horizon = slot - WINDOW_SLOTS - LOOKBACK_SLOTS
        while coin.prices and coin.prices[0][0] < horizon:
            coin.prices.popleft()
        while coin.flows and coin.flows[0][0] < slot - WINDOW_SLOTS:
            coin.flows.popleft()
        while coin.buyers and coin.buyers[0][0] < slot - WINDOW_SLOTS:
            coin.buyers.popleft()

    def momentum(self, coin, slot, price):
        """Price change versus the sample nearest LOOKBACK_SLOTS ago."""
        target = slot - LOOKBACK_SLOTS
        base = None
        for sample_slot, sample_price in coin.prices:
            if sample_slot <= target:
                base = sample_price
            else:
                break
        if base is None or base <= 0 or price <= 0:
            return None
        return price / base - 1.0

    @staticmethod
    def flow_stats(coin):
        buy_vol = sum(flow[1] for flow in coin.flows)
        sell_vol = sum(flow[2] for flow in coin.flows)
        buyers = len({user for _, user in coin.buyers if user})
        total = buy_vol + sell_vol
        share = buy_vol / total if total > 0 else 0.0
        return buy_vol, sell_vol, buyers, share

    # -- account helpers ------------------------------------------------------
    def equity(self, state):
        total = state.cash
        for mint, holding in state.positions.items():
            curve = state.curves.get(mint)
            if curve is not None and curve.virtual_token_reserves > 0:
                price = curve.virtual_quote_reserves / curve.virtual_token_reserves
                total += int(holding.token_amount * price * 0.98)
            else:
                total += holding.cost_lamports
        return total

    def risk_scale(self, state):
        """Shrink stakes as drawdown from the equity peak grows."""
        equity = self.equity(state)
        if equity > self.equity_peak:
            self.equity_peak = equity
        if self.equity_peak <= 0:
            return 1.0
        drawdown = 1.0 - equity / self.equity_peak
        if drawdown > 0.35:
            return 0.0            # stop opening new risk entirely
        if drawdown > 0.22:
            return 0.45
        if drawdown > 0.12:
            return 0.7
        return 1.0

    def elapsed_fraction(self, slot):
        """Rough progress through a 6h window (~54k slots), for turnover pacing."""
        if self.first_slot is None:
            return 0.0
        return min(1.0, max(0.0, (slot - self.first_slot) / 54000.0))

    # -- exits ----------------------------------------------------------------
    def exit_orders(self, state, slot, pending_mints, budget):
        orders = []
        for mint in sorted(state.positions):
            if len(orders) >= budget or mint in pending_mints:
                continue
            holding = state.positions[mint]
            curve = state.curves.get(mint)
            coin = self.coins.get(mint)
            if curve is None or curve.virtual_token_reserves <= 0:
                continue
            price = curve.virtual_quote_reserves / curve.virtual_token_reserves
            if price <= 0 or holding.token_amount <= 0:
                continue
            avg_cost = holding.cost_lamports / holding.token_amount
            gain = price / avg_cost - 1.0 if avg_cost > 0 else 0.0
            peak = max(self.peak_seen.get(mint, price), price)
            self.peak_seen[mint] = peak
            peak_gain = peak / avg_cost - 1.0 if avg_cost > 0 else 0.0
            held_for = slot - self.entry_slot.get(mint, slot)
            stale = coin is not None and slot - coin.last_trade_slot > STALE_SLOTS

            sell_fraction = 0.0
            if curve.complete or gain <= STOP_LOSS:
                sell_fraction = 1.0
            elif peak_gain >= TRAIL_ARM and price <= peak * (1.0 - TRAIL_GIVEBACK):
                sell_fraction = 1.0
            elif gain >= SPIKE_TAKE and mint not in self.halved:
                sell_fraction = 0.5
                self.halved.add(mint)
            elif held_for > MAX_HOLD_SLOTS:
                sell_fraction = 1.0
            elif held_for > SOFT_HOLD_SLOTS and gain < 0.05:
                sell_fraction = 1.0
            elif stale and gain < 0.10:
                sell_fraction = 1.0
            elif gain <= -0.12 and coin is not None:
                _, _, _, share = self.flow_stats(coin)
                if share < 0.40:   # sellers in control: do not wait for the stop
                    sell_fraction = 1.0

            if sell_fraction <= 0:
                continue
            amount = int(holding.token_amount * sell_fraction)
            if amount <= 0:
                continue
            orders.append({"side": "sell", "mint": mint, "token_amount": amount,
                           "max_slippage_bps": SELL_SLIPPAGE_BPS})
            if sell_fraction >= 1.0:
                self.exited_at[mint] = slot
                if mint in self.bought:
                    self.round_trips.add(mint)
                self.entry_slot.pop(mint, None)
                self.peak_seen.pop(mint, None)
                self.adds.pop(mint, None)
                self.halved.discard(mint)
        return orders

    # -- entries --------------------------------------------------------------
    def candidate_score(self, state, slot, mint, late):
        """Signal strength for a fresh entry, or None if the coin fails a filter."""
        curve = state.curves.get(mint)
        coin = self.coins.get(mint)
        if curve is None or coin is None or curve.complete:
            return None
        if not (MIN_REAL_QUOTE <= curve.real_quote_reserves <= MAX_REAL_QUOTE):
            return None
        if coin.trades < MIN_TRADES:
            return None
        if curve.created_slot is not None and slot - curve.created_slot > MAX_COIN_AGE_SLOTS:
            return None
        if slot - self.exited_at.get(mint, -10 ** 9) < COOLDOWN_SLOTS:
            return None
        price = (curve.virtual_quote_reserves / curve.virtual_token_reserves
                 if curve.virtual_token_reserves > 0 else 0.0)
        if price <= 0:
            return None
        momentum = self.momentum(coin, slot, price)
        if momentum is None:
            return None
        min_momentum = MIN_MOMENTUM * (0.6 if late else 1.0)
        if not (min_momentum <= momentum <= MAX_MOMENTUM):
            return None
        # A shallow dip off the recent peak with flow intact is a better entry
        # than buying the exact top tick.
        dip = 1.0 - price / coin.peak_price if coin.peak_price > 0 else 0.0
        if dip > 0.35:
            return None           # it already round-tripped: falling knife
        buy_vol, sell_vol, buyers, share = self.flow_stats(coin)
        if buyers < MIN_BUYERS or share < MIN_BUY_SHARE:
            return None
        if buy_vol < SOL // 2:    # need real money committed in the window
            return None
        score = (min(momentum, 0.8) * 2.0
                 + (share - 0.5) * 2.0
                 + min(buyers, 25) / 25.0
                 + min(buy_vol / (6 * SOL), 1.0)
                 + (0.35 if 0.04 <= dip <= 0.20 else 0.0)
                 + min(curve.real_quote_reserves / (40 * SOL), 0.5))
        return score

    def entry_orders(self, state, batch, slot, pending_mints, budget, free_cash, tx_fee):
        orders = []
        scale = self.risk_scale(state)
        if scale <= 0 or budget <= 0:
            return orders, free_cash
        caps = state.hello["caps"]
        slots_free = caps["max_open_positions"] - state.committed_position_count()
        # Coins that traded in this batch are the only live candidates.
        traded = []
        seen = set()
        for event in batch["events"]:
            mint = event.get("mint")
            if mint and mint not in seen:
                seen.add(mint)
                traded.append(mint)

        late = (self.elapsed_fraction(slot) > 0.65
                and len(self.round_trips) + len(state.positions) < 20)

        # Pyramid adds on held winners come before fresh entries.
        for mint in sorted(state.positions):
            if len(orders) >= budget or mint in pending_mints:
                continue
            if self.adds.get(mint, 0) >= 1:
                continue
            holding = state.positions[mint]
            if holding.cost_lamports >= MAX_COIN_COST:
                continue
            curve = state.curves.get(mint)
            coin = self.coins.get(mint)
            if curve is None or coin is None or curve.complete:
                continue
            if curve.virtual_token_reserves <= 0:
                continue
            price = curve.virtual_quote_reserves / curve.virtual_token_reserves
            avg_cost = holding.cost_lamports / holding.token_amount if holding.token_amount else 0
            if avg_cost <= 0 or price / avg_cost - 1.0 < PYRAMID_AT:
                continue
            _, _, buyers, share = self.flow_stats(coin)
            if share < 0.58 or buyers < MIN_BUYERS:
                continue
            amount = min(state.max_buy_lamports(mint),
                         BASE_STAKE // 2,
                         MAX_COIN_COST - holding.cost_lamports,
                         free_cash - tx_fee)
            if amount < MIN_ORDER:
                continue
            orders.append({"side": "buy", "mint": mint, "quote_lamports": int(amount),
                           "max_slippage_bps": BUY_SLIPPAGE_BPS})
            self.adds[mint] = self.adds.get(mint, 0) + 1
            free_cash -= int(amount) + tx_fee

        scored = []
        for mint in traded:
            if mint in state.positions or mint in pending_mints:
                continue
            score = self.candidate_score(state, slot, mint, late)
            if score is not None:
                scored.append((-score, mint))
        scored.sort()

        for neg_score, mint in scored:
            if len(orders) >= budget or slots_free <= 0:
                break
            score = -neg_score
            stake = int(BASE_STAKE * scale * (0.55 + min(score, 3.0) / 3.0))
            amount = min(state.max_buy_lamports(mint), stake,
                         MAX_COIN_COST, free_cash - tx_fee)
            if amount < MIN_ORDER:
                continue
            orders.append({"side": "buy", "mint": mint, "quote_lamports": int(amount),
                           "max_slippage_bps": BUY_SLIPPAGE_BPS})
            self.entry_slot[mint] = slot
            self.bought.add(mint)
            free_cash -= int(amount) + tx_fee
            slots_free -= 1
        return orders, free_cash

    # -- main callback ----------------------------------------------------------
    def on_batch(self, state, batch):
        slot = batch["slot"]
        self.observe(batch)
        # Record entry slots for positions that filled since the last batch.
        for mint in state.positions:
            self.entry_slot.setdefault(mint, slot)
            self.bought.add(mint)
        pending_mints = {p.order["mint"] for p in state.pending.values()}
        budget = state.hello["caps"]["max_orders_per_batch"]
        tx_fee = state.tx_fee_lamports()
        free_cash = state.free_cash_lamports()

        orders = self.exit_orders(state, slot, pending_mints, budget)
        # A mint we are selling this batch must not also be bought.
        selling = {order["mint"] for order in orders}
        entries, _ = self.entry_orders(
            state, batch, slot, pending_mints | selling,
            budget - len(orders), free_cash, tx_fee)
        orders.extend(entries)
        self.orders_sent += len(orders)
        return orders[:budget]


def main():
    bot = Bot()
    makefun_bot.run(bot.on_batch)


if __name__ == "__main__":
    main()
