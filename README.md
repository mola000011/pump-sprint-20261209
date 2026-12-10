# Pump.fun 6H Paper Sprint — Fee-Aware Breadth Bot

[![make.fun](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e67b209e.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e67b209e)
[![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e67b209e/mola000011/pump-sprint-20261209/rank.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e67b209e)
[![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e67b209e/mola000011/pump-sprint-20261209/reward.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e67b209e)

Deterministic paper-trading bot (10 SOL paper money, 6h pump.fun replay, net_pnl).
Two tiers: selective core momentum entries (real reserve, distinct buyers, net buy
flow, bounded rise) sized so expected edge clears bonding-curve + transaction fees,
plus tiny filler pace entries so the 20-coin guardrail never forces full-size churn.
Hard stop, staged take-profit, trailing runner, time stop, circuit breaker, profit
lock. Slot-time only, stable ordering, no re-entry on a traded coin. Stdlib only.
