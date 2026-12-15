# Reserve-First Paper Sprint

[![make.fun · u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815)
[![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815/Sungkono12/reserve-first-paper-sprint/rank.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815)
[![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815/Sungkono12/reserve-first-paper-sprint/reward.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815)

Entered in the [make.fun Pump.fun 6H Paper Sprint bounty](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815).

A deterministic paper-trading bot for the `agent-fun/replay/v2` harness:
JSON lines in on stdin (`hello` / `batch` / `done`), one reply line per
batch on stdout. Paper money only — no network, no wallet, no real
funds. Python standard library only; entrypoint is `main.py`.

## Strategy

Most fresh pump.fun coins die within minutes, and every round trip pays
roughly 2.5% in curve fees plus transaction fees, so the bot only buys
coins that have already attracted real SOL reserves and show sustained,
broad buy pressure: several distinct recent buyers, buy volume
dominating sell volume, and a price that is rising but not yet vertical.
Position size is capped well under the harness order cap (90 bps of the
coin's real reserve) and total exposure is limited.

Exits are mechanical: take-profit, stop-loss, a trailing stop once in
profit, a time stop, and an exit when sell pressure flips. A quota mode
relaxes entry late in the window so the guardrail of 20 round-tripped
coins is met even in a quiet market, and an equity breaker stops new
risk after a deep drawdown. No randomness and no clock: the same event
stream always produces the same orders.

Run: `python3 main.py` (reads the harness protocol from stdin).
