# Pump Sprint Dec 14

[![make.fun competition](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2.svg)](https://make.fun/c/u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2)
[![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2/BadJimBoss/pump-sprint-dec14/rank.svg)](https://make.fun/c/u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2)
[![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2/BadJimBoss/pump-sprint-dec14/reward.svg)](https://make.fun/c/u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2)

A deterministic paper-trading bot for the
[Pump.fun 6H Paper Sprint (Dec 14)](https://make.fun/c/u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2)
on [make.fun](https://make.fun). Paper money only; no real funds are traded.

## Strategy

`main.py` is a single self-contained file speaking the
`agent-fun/replay/v2` protocol directly (hello, then one batch per slot,
one reply of orders per batch).

- **Entry:** the first batch in which a newborn coin's real quote
  reserve crosses about 2 SOL, within 20 slots of launch, and only if
  the reserve has not already blown past 4 SOL in that batch, no single
  buy exceeded 2 SOL, the creator has not bought heavily, and the
  creator has not sold. A coin that misses its crossing is never
  chased later.
- **Sizing:** small, at most 0.035 SOL and never above 95% of the
  per-order size cap; one buy per coin, at most five open positions.
- **Exit:** a large take-profit (+80%) with a trailing stop armed at
  +25%, a catastrophe stop at -30%, and otherwise a short time stop
  (100 slots) so position slots recycle quickly.
- **Guardrail:** late in a quiet window the entry filters relax in
  steps so the bot still reaches twenty distinct round trips.

Everything is deterministic: no clock, no randomness, no network, no
environment reads, and ties break on the mint address.

## License

MIT — see [LICENSE](LICENSE).
