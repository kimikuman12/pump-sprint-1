"""Local replay simulator for CONVEX SPRINT on the kit dev tape.

Approximates pumpfun-replay/v2: 10 SOL capital, max 5 open positions,
1%-of-real-reserve order cap (enforced by the bot), 2-slot execution latency,
1.25% protocol+creator fee each side, 0.000105 SOL tx fee per order,
constant-product fills on virtual reserves, flatten at the end. Recorded
reserves overwrite our own impact (paper replay), as in the harness.
Usage: python3 tools/simulate.py <kit-dataset-events-dir>
Prints full-tape and four consecutive 6h slice results.
"""
import glob
import gzip
import json
import os
import sys
from collections import defaultdict

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "vendor"))
import main as botmod  # noqa: E402
import makefun_bot  # noqa: E402

SOL = 1_000_000_000
TX = 105_000
FEE = 0.0125

HELLO = {
    "type": "hello", "protocol": makefun_bot.PROTOCOL, "seed": "42",
    "capital": {"lamports": str(10 * SOL)},
    "caps": {"max_open_positions": 5, "max_order_bps_of_real_reserve": 100,
             "max_orders_per_batch": 16, "shorts": False, "leverage": False},
    "latency_slots": 2,
    "fees": {"protocol_bps_fallback": 95, "creator_bps_fallback": 30,
             "base_fee_lamports": "5000", "priority_fee_lamports": "100000",
             "failed_tx_bps": 200},
}


def load(events_dir):
    evs = []
    for f in sorted(glob.glob(os.path.join(events_dir, "*.ndjson.gz"))):
        for line in gzip.open(f, "rt"):
            evs.append(json.loads(line))
    evs.sort(key=lambda e: (e["slot"], e.get("chain_seq", 0)))
    return evs


def run(evs, label):
    bot = botmod.Bot()
    state = makefun_bot.BotState(HELLO)
    by_slot = defaultdict(list)
    for e in evs:
        by_slot[e["slot"]].append(e)
    cash = 10 * SOL
    positions = {}          # mint -> [tokens, cost]
    pending = []            # (exec_slot, order, decision_price)
    fills_next = []
    cid = 0
    fills = rejects = 0
    buy_sol_by_mint = defaultdict(int)
    sold_mints = set()
    peak = 10.0
    max_dd = 0.0
    seq = 0

    def account():
        return {"cash_lamports": str(int(cash)),
                "positions": [{"mint": m, "token_amount": str(int(t)),
                               "cost_lamports": str(int(c))}
                              for m, (t, c) in positions.items() if t > 0]}

    for slot in sorted(by_slot):
        batch = {"type": "batch", "seq": seq, "slot": slot,
                 "events": by_slot[slot], "marks": [], "fills": fills_next,
                 "account": account()}
        fills_next = []
        seq += 1
        state.apply_batch(batch)
        # complete events close positions at last reserves
        for e in by_slot[slot]:
            if e["event"] == "CompleteEvent" and e["mint"] in positions:
                t, _c = positions.pop(e["mint"])
                cash += botmod.Bot.sell_value(state, e["mint"], t)
                sold_mints.add(e["mint"])
        orders = bot.on_batch(state, batch) or []
        # register pending in shim state so bot sees committed counts
        wire = state.to_orders(orders) if orders else []
        for o in wire:
            c = state.curves.get(o["mint"])
            price = (c.virtual_quote_reserves / c.virtual_token_reserves
                     if c and c.virtual_token_reserves else 0.0)
            pending.append((slot + 2, o, price))
        # execute due orders against current (post-event) reserves
        due = [p for p in pending if p[0] <= slot]
        pending = [p for p in pending if p[0] > slot]
        for _es, o, dprice in due:
            mint = o["mint"]
            c = state.curves.get(mint)
            cash -= TX
            status = "filled"
            if c is None or c.complete or c.virtual_token_reserves <= 0:
                status = "rejected"
            elif o["side"] == "buy":
                q = int(o["quote_lamports"])
                price = c.virtual_quote_reserves / c.virtual_token_reserves
                if dprice > 0 and price > dprice * (1 + o["max_slippage_bps"] / 10000):
                    status = "rejected"
                elif q + TX > cash + TX or (mint not in positions and len(positions) >= 5):
                    status = "rejected"
                else:
                    net = q * (1 - FEE)
                    tokens = c.virtual_token_reserves * net / (c.virtual_quote_reserves + net)
                    cash -= q
                    t0, c0 = positions.get(mint, (0, 0))
                    positions[mint] = (t0 + tokens, c0 + q)
                    buy_sol_by_mint[mint] += q
            else:
                t = min(int(o["token_amount"]), positions.get(mint, (0, 0))[0])
                if t <= 0:
                    status = "rejected"
                else:
                    proceeds = botmod.Bot.sell_value(state, mint, t)
                    cash += proceeds
                    t0, c0 = positions[mint]
                    frac = t / t0 if t0 else 1
                    if t0 - t <= 1:
                        positions.pop(mint)
                    else:
                        positions[mint] = (t0 - t, c0 * (1 - frac))
                    sold_mints.add(mint)
            if status == "filled":
                fills += 1
            else:
                rejects += 1
            fills_next.append({"client_id": o["client_id"], "mint": mint,
                               "side": o["side"], "status": status,
                               "reason": None if status == "filled" else "sim",
                               "decided_slot": slot - 2, "slot": slot,
                               "quote_lamports": "0", "token_amount": "0",
                               "fee_lamports": "0", "tx_fee_lamports": str(TX),
                               "fee_fallback": False})
        eq = cash / SOL + sum(botmod.Bot.sell_value(state, m, t) / SOL
                              for m, (t, _c) in positions.items())
        peak = max(peak, eq)
        max_dd = max(max_dd, 1 - eq / peak if peak else 0)
    # flatten
    for mint, (t, _c) in list(positions.items()):
        cash += botmod.Bot.sell_value(state, mint, t)
        sold_mints.add(mint)
    rt = sum(1 for m, q in buy_sol_by_mint.items()
             if q >= 10_000_000 and m in sold_mints)
    print(f"{label}: PnL {cash/SOL-10:+.4f} SOL ({(cash/SOL-10)*10:+.2f}%) "
          f"fills={fills} rejects={rejects} mints_bought={len(buy_sol_by_mint)} "
          f"round_trips>={rt} maxDD={max_dd*100:.1f}%")
    return cash / SOL - 10


if __name__ == "__main__":
    for a in sys.argv[2:]:  # KEY=VAL constant overrides for variant sweeps
        k, v = a.split("=", 1)
        setattr(botmod, k, type(getattr(botmod, k))(float(v))
                if isinstance(getattr(botmod, k), float) else int(float(v)))
        print("override", k, getattr(botmod, k))
    evs = load(sys.argv[1])
    t0 = min(e["block_time"] for e in evs)
    run(evs, "full tape")
    for i in range(4):
        lo, hi = t0 + i * 21600, t0 + (i + 1) * 21600
        run([e for e in evs if lo <= e["block_time"] < hi], f"6h slice {i+1}")
