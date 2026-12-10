"""Pump.fun paper sprint bot (agent-fun/replay/v2).

Two tiers, deterministic, slot-time only:
- Core: 0.12 SOL into mature, liquid, buy-flow-confirmed curves that have
  not run too far from launch or fallen far from their peak mark.
- Filler: 0.015 SOL into cheaper qualifying curves, only when the pace of
  distinct coins traded falls behind the 21-coin target or in the endgame.
A coin is never re-entered once traded. Exits are mark-to-cost ratios.
"""

import os
import sys
from collections import deque

sys.path.insert(
    0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor")
)
import makefun_bot

SOL = 1_000_000_000
HORIZON_SLOTS = 120_000
TARGET_DISTINCT = 21
MAX_POSITIONS = 5
FLOW_WINDOW = 300
RISE_WINDOW = 750

# Core tier.
CORE_SIZE = 120_000_000            # 0.12 SOL
CORE_FLOOR = 15_000_000            # 0.015 SOL minimum after caps
CORE_MIN_AGE = 500
CORE_MAX_AGE = 3_000
CORE_MIN_RESERVE = 8 * SOL
CORE_MIN_TRADES = 150
CORE_MIN_BUYERS = 8
CORE_FLOW_RATIO = 1.5
CORE_MIN_BUY_FLOW = SOL // 2       # 0.5 SOL
CORE_RISE_LO = 0.0
CORE_RISE_HI = 0.5
CORE_MAX_LAUNCH_MULT = 3.0
CORE_PEAK_FRACTION = 0.9
CORE_STOP = 0.88
CORE_TAKE = 1.35
CORE_TAKE_FRACTION = 0.34
CORE_TRAIL = 0.96
CORE_TIME_STOP = 3_000
CORE_TIME_STOP_RATIO = 1.03
CORE_MAX_HOLD = 3_000

# Filler tier.
FILLER_SIZE = 15_000_000           # 0.015 SOL
FILLER_FLOOR = 10_500_000          # 0.0105 SOL minimum after caps
FILLER_START_ELAPSED = 20_000
FILLER_ENDGAME_FRACTION = 0.72
FILLER_MAX_POSITIONS = 3
FILLER_MIN_AGE = 250
FILLER_MAX_AGE = 9_000
FILLER_MIN_RESERVE = 5 * SOL
FILLER_MIN_TRADES = 10
FILLER_MIN_BUYERS = 6
FILLER_FLOW_RATIO = 1.0
FILLER_RISE_LO = -0.1
FILLER_RISE_HI = 1.5
FILLER_MAX_LAUNCH_MULT = 8.0
FILLER_STOP = 0.95
FILLER_TAKE = 1.08
FILLER_TIME_STOP = 750

# Circuit breaker for core entries: equity vs the 10 SOL start.
START_CAPITAL = 10 * SOL
EQUITY_LO = -30_000_000            # -0.03 SOL
EQUITY_HI = 50_000_000             # +0.05 SOL

BUY_SLIPPAGE_BPS = 1500
SELL_SLIPPAGE_BPS = 10000


def _capped_size(state, mint, target_size, floor):
    """Buy size capped by 0.9% of real reserve and the harness cap.

    Returns 0 when the capped size falls under the tier floor.
    """
    curve = state.curves[mint]
    size = min(
        target_size,
        curve.real_quote_reserves * 9 // 1000,
        state.max_buy_lamports(mint),
    )
    return size if size >= floor else 0


class Coin:
    """Per-mint history the shim does not keep: launch/peak price, flow."""

    __slots__ = (
        "created_slot", "launch_price", "peak_price", "trades",
        "flow", "prices",
    )

    def __init__(self, slot, price):
        self.created_slot = slot
        self.launch_price = price
        self.peak_price = price
        self.trades = 0
        # (slot, is_buy, sol_lamports, user) inside FLOW_WINDOW.
        self.flow = deque()
        # (slot, price) samples, thinned, covering RISE_WINDOW.
        self.prices = deque()
        if price > 0:
            self.prices.append((slot, price))


class PositionMeta:
    __slots__ = ("tier", "entry_slot", "peak_ratio", "took_partial")

    def __init__(self, tier, entry_slot):
        self.tier = tier
        self.entry_slot = entry_slot
        self.peak_ratio = 1.0
        self.took_partial = False


class Strategy:
    def __init__(self):
        self.first_slot = None
        self.coins = {}
        self.traded = set()          # every mint ever bought: no re-entry
        self.meta = {}               # mint -> PositionMeta (open/pending)
        self.pending_tier = {}       # mint -> tier of an in-flight buy

    # -- bookkeeping -----------------------------------------------------

    def _price(self, curve):
        if curve is None or curve.virtual_token_reserves <= 0:
            return 0.0
        return curve.virtual_quote_reserves / curve.virtual_token_reserves

    def _coin(self, state, mint, slot, created_slot=None):
        coin = self.coins.get(mint)
        if coin is None:
            price = self._price(state.curves.get(mint))
            start = created_slot if created_slot is not None else slot
            coin = Coin(start, price)
            self.coins[mint] = coin
        return coin

    def _observe(self, state, batch):
        """Fold this batch's events into per-coin history; return mints
        that traded (the only ones whose entry conditions can newly pass)."""
        slot = batch["slot"]
        active = []
        seen_active = set()
        for event in batch["events"]:
            kind = event.get("event")
            mint = event.get("mint")
            if not mint:
                continue
            eslot = event.get("slot", slot)
            if kind == "CreateEvent":
                coin = self._coin(state, mint, eslot, created_slot=eslot)
                price = self._price(state.curves.get(mint))
                if price > 0 and coin.launch_price <= 0:
                    coin.launch_price = price
                    coin.peak_price = max(coin.peak_price, price)
                    if not coin.prices:
                        coin.prices.append((eslot, price))
            elif kind == "TradeEvent":
                coin = self._coin(state, mint, eslot)
                coin.trades += 1
                try:
                    amount = int(event.get("sol_amount") or 0)
                except (TypeError, ValueError):
                    amount = 0
                coin.flow.append(
                    (eslot, bool(event.get("is_buy")), amount,
                     event.get("user") or "")
                )
                cutoff = eslot - FLOW_WINDOW
                while coin.flow and coin.flow[0][0] <= cutoff:
                    coin.flow.popleft()
                if mint not in seen_active:
                    seen_active.add(mint)
                    active.append(mint)
        # Refresh price/peak/samples once per active mint, at final reserves.
        for mint in active:
            coin = self.coins[mint]
            price = self._price(state.curves.get(mint))
            if price <= 0:
                continue
            if coin.launch_price <= 0:
                coin.launch_price = price
            if price > coin.peak_price:
                coin.peak_price = price
            if not coin.prices or slot - coin.prices[-1][0] >= 10:
                coin.prices.append((slot, price))
            else:
                coin.prices[-1] = (slot, price)
            cutoff = slot - RISE_WINDOW - 10
            while len(coin.prices) > 1 and coin.prices[1][0] <= cutoff:
                coin.prices.popleft()
        return active

    def _sync_positions(self, state, slot):
        for mint in state.positions:
            self.traded.add(mint)
            if mint not in self.meta:
                tier = self.pending_tier.pop(mint, "core")
                self.meta[mint] = PositionMeta(tier, slot)
        for mint in list(self.meta):
            if mint not in state.positions and mint not in self.pending_tier:
                del self.meta[mint]

    # -- measurements ------------------------------------------------------

    def _flow_stats(self, coin, slot):
        cutoff = slot - FLOW_WINDOW
        while coin.flow and coin.flow[0][0] <= cutoff:
            coin.flow.popleft()
        buy = 0
        sell = 0
        buyers = set()
        for _slot, is_buy, amount, user in coin.flow:
            if is_buy:
                buy += amount
                if user:
                    buyers.add(user)
            else:
                sell += amount
        return buy, sell, len(buyers)

    def _rise(self, coin, slot, price):
        """Price change vs RISE_WINDOW slots ago (vs launch if younger)."""
        target = slot - RISE_WINDOW
        reference = None
        for sample_slot, sample_price in coin.prices:
            if sample_slot <= target:
                reference = sample_price
            else:
                break
        if reference is None:
            reference = coin.launch_price
        if not reference or reference <= 0:
            return None
        return price / reference - 1.0

    def _equity(self, state):
        open_cost = sum(p.cost_lamports for p in state.positions.values())
        return state.cash + open_cost - START_CAPITAL

    def _filler_active(self, elapsed):
        if len(self.traded) >= TARGET_DISTINCT:
            return False
        if elapsed > FILLER_ENDGAME_FRACTION * HORIZON_SLOTS:
            return True
        if elapsed > FILLER_START_ELAPSED:
            needed = TARGET_DISTINCT * elapsed / HORIZON_SLOTS
            return len(self.traded) < needed - 3
        return False

    # -- exits -------------------------------------------------------------

    def _exits(self, state, slot, pending_sells):
        orders = []
        for mint in sorted(state.positions):
            if mint in pending_sells:
                continue
            position = state.positions[mint]
            meta = self.meta.get(mint)
            if meta is None or position.cost_lamports <= 0:
                continue
            price = self._price(state.curves.get(mint))
            if price <= 0 or position.token_amount <= 0:
                continue
            ratio = position.token_amount * price / position.cost_lamports
            if ratio > meta.peak_ratio:
                meta.peak_ratio = ratio
            age = slot - meta.entry_slot
            sell_amount = 0
            if meta.tier == "filler":
                if (ratio <= FILLER_STOP or ratio >= FILLER_TAKE
                        or age >= FILLER_TIME_STOP):
                    sell_amount = position.token_amount
            else:
                if ratio <= CORE_STOP:
                    sell_amount = position.token_amount
                elif meta.took_partial and ratio <= CORE_TRAIL * meta.peak_ratio:
                    sell_amount = position.token_amount
                elif age >= CORE_MAX_HOLD:
                    sell_amount = position.token_amount
                elif age >= CORE_TIME_STOP and ratio < CORE_TIME_STOP_RATIO:
                    sell_amount = position.token_amount
                elif not meta.took_partial and ratio >= CORE_TAKE:
                    sell_amount = int(position.token_amount * CORE_TAKE_FRACTION)
                    if sell_amount <= 0:
                        sell_amount = position.token_amount
                    else:
                        meta.took_partial = True
            if sell_amount > 0:
                orders.append({
                    "side": "sell",
                    "mint": mint,
                    "token_amount": min(sell_amount, position.token_amount),
                    "max_slippage_bps": SELL_SLIPPAGE_BPS,
                })
        return orders

    # -- entries -----------------------------------------------------------

    def _candidate(self, state, mint, slot, tier):
        """Score for a qualifying mint, or None. Higher is better."""
        curve = state.curves.get(mint)
        coin = self.coins.get(mint)
        if curve is None or coin is None or curve.complete:
            return None
        if mint in self.traded or mint in state.positions:
            return None
        price = self._price(curve)
        if price <= 0 or coin.launch_price <= 0:
            return None
        age = slot - coin.created_slot
        buy_flow, sell_flow, buyers = self._flow_stats(coin, slot)
        rise = self._rise(coin, slot, price)
        if rise is None:
            return None
        launch_mult = price / coin.launch_price
        if tier == "core":
            if not (CORE_MIN_AGE <= age <= CORE_MAX_AGE):
                return None
            if curve.real_quote_reserves < CORE_MIN_RESERVE:
                return None
            if coin.trades < CORE_MIN_TRADES:
                return None
            if buyers < CORE_MIN_BUYERS:
                return None
            if buy_flow < CORE_MIN_BUY_FLOW:
                return None
            if buy_flow < CORE_FLOW_RATIO * sell_flow:
                return None
            if not (CORE_RISE_LO <= rise <= CORE_RISE_HI):
                return None
            if launch_mult > CORE_MAX_LAUNCH_MULT:
                return None
            if coin.peak_price > 0 and price < CORE_PEAK_FRACTION * coin.peak_price:
                return None
        else:
            if not (FILLER_MIN_AGE <= age <= FILLER_MAX_AGE):
                return None
            if curve.real_quote_reserves < FILLER_MIN_RESERVE:
                return None
            if coin.trades < FILLER_MIN_TRADES:
                return None
            if buyers < FILLER_MIN_BUYERS:
                return None
            if buy_flow <= 0 or buy_flow < FILLER_FLOW_RATIO * sell_flow:
                return None
            if not (FILLER_RISE_LO <= rise <= FILLER_RISE_HI):
                return None
            if launch_mult > FILLER_MAX_LAUNCH_MULT:
                return None
        flow_ratio = buy_flow / sell_flow if sell_flow > 0 else 3.0
        score = (
            min(flow_ratio, 3.0)
            + buyers / 10.0
            + buy_flow / SOL
            + curve.real_quote_reserves / (50.0 * SOL)
            - abs(rise)
        )
        return score

    def _entries(self, state, slot, active, slots_free, order_budget):
        orders = []
        if slots_free <= 0 or order_budget <= 0:
            return orders
        elapsed = slot - self.first_slot
        equity = self._equity(state)
        core_allowed = EQUITY_LO <= equity <= EQUITY_HI
        filler_allowed = self._filler_active(elapsed)
        if not core_allowed and not filler_allowed:
            return orders

        pending_mints = {p.order["mint"] for p in state.pending.values()}
        filler_open = sum(
            1 for m in self.meta.values() if m.tier == "filler"
        ) + sum(1 for t in self.pending_tier.values() if t == "filler")
        free_cash = state.free_cash_lamports()
        fee = state.tx_fee_lamports()

        tiers = []
        if core_allowed:
            tiers.append(("core", CORE_SIZE, CORE_FLOOR))
        if filler_allowed:
            tiers.append(("filler", FILLER_SIZE, FILLER_FLOOR))

        for tier, target_size, floor in tiers:
            scored = []
            for mint in active:
                if mint in pending_mints:
                    continue
                score = self._candidate(state, mint, slot, tier)
                if score is not None:
                    scored.append((-score, mint))
            scored.sort()
            for _neg_score, mint in scored:
                if slots_free <= 0 or len(orders) >= order_budget:
                    return orders
                if tier == "filler" and filler_open >= FILLER_MAX_POSITIONS:
                    break
                if mint in self.traded:
                    continue
                size = _capped_size(state, mint, target_size, floor)
                if size <= 0:
                    continue
                if size + fee > free_cash:
                    continue
                orders.append({
                    "side": "buy",
                    "mint": mint,
                    "quote_lamports": size,
                    "max_slippage_bps": BUY_SLIPPAGE_BPS,
                })
                self.traded.add(mint)
                self.pending_tier[mint] = tier
                if tier == "filler":
                    filler_open += 1
                slots_free -= 1
                free_cash -= size + fee
        return orders

    # -- main callback -----------------------------------------------------

    def on_batch(self, state, batch):
        slot = batch["slot"]
        if self.first_slot is None:
            self.first_slot = slot
        active = self._observe(state, batch)
        self._sync_positions(state, slot)

        caps = state.hello.get("caps", {})
        max_orders = caps.get("max_orders_per_batch", 10)
        max_open = min(MAX_POSITIONS, caps.get("max_open_positions",
                                                MAX_POSITIONS))

        pending_sells = {
            p.order["mint"] for p in state.pending.values()
            if p.order["side"] == "sell"
        }
        orders = self._exits(state, slot, pending_sells)[:max_orders]

        committed = len(state.positions) + sum(
            1 for p in state.pending.values()
            if p.order["side"] == "buy"
            and p.order["mint"] not in state.positions
        )
        # Buys decided this batch also consume position slots.
        slots_free = max_open - committed
        orders.extend(
            self._entries(state, slot, active, slots_free,
                          max_orders - len(orders))
        )
        return orders[:max_orders]


def main():
    strategy = Strategy()
    makefun_bot.run(strategy.on_batch)


if __name__ == "__main__":
    main()
