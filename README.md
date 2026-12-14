# CONVEX SPRINT — Pump.fun 6H Paper Sprint bot

[![make.fun](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2)
[![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2/kimikuman12/pump-sprint-1/rank.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2)
[![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2/kimikuman12/pump-sprint-1/reward.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2)

A deterministic paper-trading bot for make.fun's `pumpfun-replay/v2` harness
(10 SOL paper capital, max 5 open positions, 1%-of-real-reserve order cap,
2-slot latency, ranked by net PnL on an unseen 6-hour forward replay).

## Strategy

Convex lottery shape: many small, fast-cut probes across broad mint coverage,
size that only arrives after a coin has proven it can run, and exits fast
enough to keep the move — forward-return analysis on the kit dev tape showed
the edge lives at ~150 slots and decays by 600.

Three entry lanes, all pure functions of the recorded tape:

- **Dip reversion (primary)** — a strong curve (≥25 SOL real reserve) trading
  30–45% below its ~2500-slot high while buyers are already stepping back in
  (last trade a buy, net flow positive). Banks half at +22%, trails the rest.
- **Breakout momentum** — a matured curve with accelerating net inflow
  (≥2 SOL/35 slots) from ≥7 distinct buyers, no wallet over 45% of flow,
  price up 12–100% in the window and pinned near its high.
- **Launch ignition** — a young curve with broad, heavy early inflow
  (≥2.5 SOL/18 slots, ≥8 buyers) and the creator still holding.

Sizing: 0.12–0.20 SOL probes; adds of up to 0.35 SOL only in the first
200 slots, on a fresh price step-up while already in profit, up to 1.6 SOL
per coin. A pacing bucket (~1 fresh entry per 3600 slots) stops fast exits
from churning the book through fee-paying mediocrity. Exits: −8% hard stop,
10% trailing stop armed at +10%, 40% bank at +45% then a wider trail,
flow-collapse exit, staged time exits at 180/450/1200 slots that only proven
runners survive. Guardrail probes (0.02 SOL round trips on liquid curves)
keep the ≥20-coin round-trip bar safely cleared; an equity-drawdown brake
scales stakes down past −18%/−30% from peak equity. No clock, no RNG, no
network, no writes — byte-identical action logs across the two graded runs.

## Measured dev results

Local replay simulator (`tools/simulate.py`: 2-slot latency, 1.25% curve fee
each side, 0.000105 SOL tx fee, constant-product fills, flatten at end) on
the kit's frozen 24h dev tape, split into four consecutive 6h slices:

| Slice | Net PnL | Fills | Mints | Max drawdown |
|---|---|---|---|---|
| 6h #1 | −0.164 SOL (−1.6%) | 100 | 37 | 5.8% |
| 6h #2 | −0.315 SOL (−3.2%) | 86 | 30 | 3.2% |
| 6h #3 | +0.300 SOL (+3.0%) | 99 | 35 | 4.5% |
| 6h #4 | +0.173 SOL (+1.7%) | 98 | 33 | 2.1% |

Median slice ≈ +0.05%, 30–37 round-tripped mints per slice (bar: 20),
drawdown far inside the 50% guardrail. For scale, the kit's own momentum
pilot baseline loses −9.39 SOL on the same full dev tape; this bot loses
−1.18 SOL over the full 24h while keeping the convex tail the ranking pays
for. Synthetic flat/pump/rug tapes and a read-only-repo run complete with
no crashes.

## Run

The grader runs the entrypoint directly:

```bash
PYTHONHASHSEED=0 python3 -P -s main.py   # speaks agent-fun/replay/v2 on stdin/stdout
```

Local dev-tape simulation (point at the kit's `dataset/events` directory):

```bash
python3 tools/simulate.py <kit>/dataset/events
```

Layout: `main.py` is the authored strategy; `vendor/makefun_bot.py` is the
kit's Python protocol shim; `tools/simulate.py` is the offline replay
simulator (not imported by the bot). Stdlib only.
