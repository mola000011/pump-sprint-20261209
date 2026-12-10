#!/usr/bin/env python3
"""Fee-aware breadth bot for the pump.fun 6H paper sprint.

Two tiers share one rule: never pay curve + transaction fees for a
ticket too small to clear them. The core tier buys 0.12 SOL only
after a coin proves itself -- real reserve in place, many trades,
distinct recent buyers, net buy flow, price still near launch and
not already parabolic. The filler tier spends 0.015 SOL micro
tickets purely to keep the distinct-coin pace ahead of the
20-coin guardrail schedule, so qualification never forces
full-size churn late in the window.

Exits are mechanical: hard stop, staged take-profit with a
trailing runner, time stop, plus a circuit breaker and profit
lock measured on realised-plus-cost equity. Everything is
deterministic: slot time only, stable ordering by score then
mint, and a coin is never re-entered once traded.
"""
import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bot  # noqa: E402

LAMPORTS = 1_000_000_000
WINDOW_SLOTS = 120000  # roughly six hours at 0.4s per slot

# Tuned on the dev window: core size/take clear the fee stack,
# filler stays at the smallest size that still counts.
CFG = {
    "core_min_age": 500, "core_max_age": 3000, "core_min_reserve": 8,
    "core_size": 0.12, "core_min_trades": 150, "core_min_buyers": 8,
    "core_flow_ratio": 1.5, "core_rise_lo": 0.0, "core_rise_hi": 0.5,
    "core_launch_mult": 3, "core_near_peak": 0.9,
    "stop": 0.88, "take": 1.35, "take_frac": 0.34, "trail": 0.96,
    "time_stop_slots": 3000, "time_stop_ratio": 1.03, "max_hold": 3000,
    "max_positions": 5, "breaker_loss": 0.03, "lock_profit": 0.05,
    "score_net": 2, "score_buyers": 0.1, "score_rise": 0,
    "creator_dump": 0.1, "big_sell_frac": 0.1, "min_buy60_sol": 0.5,
    "rise_span": 750, "flow_span": 300, "active_span": 300,
    "fill_size": 0.015, "fill_target": 21, "fill_after": 20000,
    "fill_buffer": 3.0, "fill_reserve": 5, "fill_buyers": 6,
    "fill_ratio": 1.0, "fill_rise_lo": -0.1, "fill_rise_hi": 1.5,
    "fill_min_age": 250, "fill_max_age": 9000, "fill_trades": 10,
    "fill_launch_mult": 8, "fill_stop": 0.95, "fill_take": 1.08,
    "fill_time_stop": 750, "fill_max_positions": 3,
    "min_ticket": 0.015,
}

seen = {}        # mint -> rolling tape summary
held_meta = {}   # mint -> entry slot / peak ratio / tier / tp flag
ever_traded = set()
recent = deque()  # (slot, mint) for coins with fresh trades
start_slot = None


def curve_price(curve):
    if curve.virtual_token_reserves <= 0:
        return 0.0
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def tape_for(mint, slot):
    tape = seen.get(mint)
    if tape is None:
        tape = {"born": slot, "creator": None, "launch": 0.0,
                "events": deque(), "trades": 0, "marks": deque()}
        seen[mint] = tape
    return tape


def ingest(state, batch):
    slot = batch["slot"]
    for event in batch["events"]:
        kind = event["event"]
        mint = event["mint"]
        tape = tape_for(mint, slot)
        if kind == "CreateEvent":
            tape["born"] = slot
            tape["creator"] = event.get("creator")
            curve = state.curves.get(mint)
            if curve is not None:
                tape["launch"] = curve_price(curve)
            continue
        if kind != "TradeEvent":
            continue
        tape["trades"] += 1
        sol = int(event["sol_amount"]) / LAMPORTS
        tape["events"].append((slot, bool(event["is_buy"]), sol,
                                event.get("user")))
        curve = state.curves.get(mint)
        if curve is not None:
            px = curve_price(curve)
            if tape["launch"] <= 0:
                tape["launch"] = px
            tape["marks"].append((slot, px))
        recent.append((slot, mint))
        while tape["events"] and tape["events"][0][0] < slot - 4000:
            tape["events"].popleft()
        while tape["marks"] and tape["marks"][0][0] < slot - 4000:
            tape["marks"].popleft()


def window_stats(tape, slot, span):
    buys = sells = 0.0
    buyers = set()
    for at, is_buy, sol, user in tape["events"]:
        if at < slot - span:
            continue
        if is_buy:
            buys += sol
            if user:
                buyers.add(user)
        else:
            sells += sol
    return buys, sells, buyers


def rise_over(tape, slot, span, px):
    old = None
    for at, mark in tape["marks"]:
        if at <= slot - span:
            old = mark
        else:
            break
    if not old:
        return 0.0
    return px / old - 1.0


def peak_ratio(tape, px):
    top = max((mark for _at, mark in tape["marks"]), default=0.0)
    if top <= 0:
        return 1.0
    return px / top


def creator_dumped(tape, slot):
    creator = tape["creator"]
    if not creator:
        return False
    sold = sum(sol for at, is_buy, sol, user in tape["events"]
               if not is_buy and user == creator and at >= slot - 300)
    return sold > CFG["creator_dump"]


def core_score(state, mint, slot):
    curve = state.curves.get(mint)
    tape = seen.get(mint)
    if curve is None or tape is None or curve.complete:
        return None
    age = slot - tape["born"]
    if not CFG["core_min_age"] <= age <= CFG["core_max_age"]:
        return None
    if curve.real_quote_reserves < CFG["core_min_reserve"] * LAMPORTS:
        return None
    if tape["trades"] < CFG["core_min_trades"]:
        return None
    px = curve_price(curve)
    if px <= 0 or tape["launch"] <= 0:
        return None
    if px > CFG["core_launch_mult"] * tape["launch"]:
        return None
    if peak_ratio(tape, px) < CFG["core_near_peak"]:
        return None
    rise = rise_over(tape, slot, CFG["rise_span"], px)
    if not CFG["core_rise_lo"] <= rise <= CFG["core_rise_hi"]:
        return None
    buys, sells, buyers = window_stats(tape, slot, CFG["flow_span"])
    if len(buyers) < CFG["core_min_buyers"]:
        return None
    if buys < CFG["min_buy60_sol"]:
        return None
    if buys < CFG["core_flow_ratio"] * max(sells, 1e-9):
        return None
    if sells > CFG["big_sell_frac"] * max(buys, 1e-9) and creator_dumped(tape, slot):
        return None
    net = buys - sells
    return (CFG["score_net"] * net + CFG["score_buyers"] * len(buyers)
            + CFG["score_rise"] * rise)


def filler_score(state, mint, slot):
    curve = state.curves.get(mint)
    tape = seen.get(mint)
    if curve is None or tape is None or curve.complete:
        return None
    age = slot - tape["born"]
    if not CFG["fill_min_age"] <= age <= CFG["fill_max_age"]:
        return None
    if curve.real_quote_reserves < CFG["fill_reserve"] * LAMPORTS:
        return None
    if tape["trades"] < CFG["fill_trades"]:
        return None
    px = curve_price(curve)
    if px <= 0 or tape["launch"] <= 0:
        return None
    if px > CFG["fill_launch_mult"] * tape["launch"]:
        return None
    rise = rise_over(tape, slot, CFG["rise_span"], px)
    if not CFG["fill_rise_lo"] <= rise <= CFG["fill_rise_hi"]:
        return None
    buys, sells, buyers = window_stats(tape, slot, CFG["flow_span"])
    if len(buyers) < CFG["fill_buyers"]:
        return None
    if buys < CFG["fill_ratio"] * max(sells, 1e-9):
        return None
    return (buys - sells) + 0.05 * len(buyers)


def exit_orders(state, slot):
    orders = []
    for mint, holding in list(state.positions.items()):
        meta = held_meta.get(mint)
        curve = state.curves.get(mint)
        if meta is None or curve is None or holding.token_amount <= 0:
            continue
        px = curve_price(curve)
        entry_px = meta.get("entry_px", 0.0)
        if px <= 0 or entry_px <= 0:
            continue
        ratio = px / entry_px
        meta["peak"] = max(meta["peak"], ratio)
        age = slot - meta["entry_slot"]
        tier = meta["tier"]
        stop = CFG["fill_stop"] if tier else CFG["stop"]
        take = CFG["fill_take"] if tier else CFG["take"]
        tstop = CFG["fill_time_stop"] if tier else CFG["time_stop_slots"]
        sell_all = False
        if ratio <= stop:
            sell_all = True
        elif age >= CFG["max_hold"]:
            sell_all = True
        elif age >= tstop and ratio < CFG["time_stop_ratio"]:
            sell_all = True
        elif meta["tp_done"] and ratio <= meta["peak"] * CFG["trail"]:
            sell_all = True
        if sell_all:
            orders.append({"side": "sell", "mint": mint,
                           "token_amount": holding.token_amount,
                           "max_slippage_bps": 10000})
        elif ratio >= take and not meta["tp_done"]:
            if tier:
                orders.append({"side": "sell", "mint": mint,
                               "token_amount": holding.token_amount,
                               "max_slippage_bps": 10000})
            else:
                meta["tp_done"] = True
                orders.append({"side": "sell", "mint": mint,
                               "token_amount": int(holding.token_amount
                                                   * CFG["take_frac"]),
                               "max_slippage_bps": 10000})
    return orders


def order_cap_left(orders, cap):
    # The harness rejects replies past the per-batch cap, so every
    # buy path checks the remaining room before appending.
    return max(0, cap - len(orders))


def equity_estimate(state):
    open_cost = sum(h.cost_lamports for h in state.positions.values())
    return state.cash + open_cost - 10 * LAMPORTS


def try_buys(state, slot, scored, slots_free, size_sol, tier, orders, cap):
    placed = 0
    for _neg, mint in scored:
        if placed >= slots_free or order_cap_left(orders, cap) <= 0:
            break
        curve = state.curves[mint]
        size = min(int(size_sol * LAMPORTS),
                   curve.real_quote_reserves * 9 // 1000)
        size = min(size, state.max_buy_lamports(mint))
        floor = 0.0105 if tier else CFG["min_ticket"]
        if size < floor * LAMPORTS:
            continue
        if state.free_cash_lamports() < size + state.tx_fee_lamports():
            break
        orders.append({"side": "buy", "mint": mint, "quote_lamports": size,
                       "max_slippage_bps": 1500})
        ever_traded.add(mint)
        held_meta[mint] = {"entry_slot": slot, "peak": 1.0,
                           "tp_done": False, "tier": tier,
                           "entry_px": curve_price(curve)}
        placed += 1
    return placed


def ranked(state, slot, scorer, blocked):
    out = []
    for mint in {m for _t, m in recent}:
        if mint in blocked or mint in ever_traded:
            continue
        score = scorer(state, mint, slot)
        if score is not None:
            out.append((-score, mint))
    out.sort()
    return out


def on_batch(state, batch):
    global start_slot
    slot = batch["slot"]
    if start_slot is None:
        start_slot = slot
    elapsed = slot - start_slot
    ingest(state, batch)
    orders = exit_orders(state, slot)
    selling = {o["mint"] for o in orders}
    caps = state.hello["caps"]
    pending_buys = {p.order["mint"] for p in state.pending.values()
                    if p.order["side"] == "buy"}
    slots_free = (min(CFG["max_positions"], caps["max_open_positions"])
                  - len(set(state.positions) | pending_buys))
    while recent and recent[0][0] < slot - CFG["active_span"]:
        recent.popleft()
    equity = equity_estimate(state)
    core_open = (-CFG["breaker_loss"] * LAMPORTS < equity
                 < CFG["lock_profit"] * LAMPORTS)
    blocked = set(state.positions) | selling | pending_buys
    if slots_free > 0 and core_open:
        scored = ranked(state, slot, core_score, blocked)
        slots_free -= try_buys(state, slot, scored, slots_free,
                               CFG["core_size"], 0, orders,
                               caps["max_orders_per_batch"])
    needed = CFG["fill_target"] * elapsed / WINDOW_SLOTS
    behind = len(ever_traded) < needed - CFG["fill_buffer"]
    endgame = (elapsed > 0.72 * WINDOW_SLOTS
               and len(ever_traded) < CFG["fill_target"])
    filler_open = sum(1 for m in state.positions
                      if held_meta.get(m, {}).get("tier"))
    filler_open += sum(1 for m in pending_buys
                       if held_meta.get(m, {}).get("tier"))
    if (slots_free > 0 and (behind or endgame)
            and elapsed > CFG["fill_after"]
            and filler_open < CFG["fill_max_positions"]
            and len(ever_traded) < CFG["fill_target"]):
        scored = ranked(state, slot, filler_score, blocked)
        room = min(slots_free, CFG["fill_max_positions"] - filler_open,
                   CFG["fill_target"] - len(ever_traded))
        try_buys(state, slot, scored, room, CFG["fill_size"], 1,
                 orders, caps["max_orders_per_batch"])
    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
