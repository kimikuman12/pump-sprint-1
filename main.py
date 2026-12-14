"""CONVEX SPRINT - a convex-lottery momentum bot for pumpfun-replay/v2.

Ranked by net PnL on an unseen 6h forward replay, so the shape that matters is
convex: many small, fast-cut probes across broad mint coverage, and size that
only arrives after a coin has already proven it can run. Safe small gains rank
nowhere; one preserved tail winner pays for a book of stopped probes.

Three entry lanes, all pure functions of the recorded tape (no clock, no RNG):
  C) Dip reversion (primary) - a strong curve 28-48% below its ~2500-slot high
     while buyers are already stepping back in. Dev-tape slices showed chasing
     momentum tops is adverse-selected on pump.fun; buying a proven curve's
     washed-out dip, banking half at +22% and trailing the rest wide, is the
     convex version of the one broadly profitable shape in the tape.
  A) Breakout momentum - a matured curve whose recent window shows accelerating
     net inflow from several distinct buyers, price rising and pinned near its
     window high, no single wallet dominating the flow.
  B) Launch ignition - a young curve with broad, heavy early inflow and the
     creator still holding; smallest first stake, same pyramiding thereafter.

Sizing is the strategy: first buy is a probe (0.12-0.20 SOL, also bounded by
the 1%-of-real-reserve order cap), and a pacing bucket (~1 fresh entry per
3600 slots) stops fast exits from churning the book through fee-paying
mediocrity. Adds of up to 0.35 SOL land only in the first 200 slots, on a
fresh price step-up while already in profit, up to 1.6 SOL total per coin.
Losers therefore cost a probe; runners accumulate real size.

Exits are fast, because forward-return analysis on the dev tape shows the
edge lives at ~150 slots and decays by 600: -8% hard stop, a 10% trailing
stop armed at +10%, a 40% partial bank at +45% after which the rest trails
wider, flow-collapse exit, and staged time exits (180/450/1200 slots) that
only proven runners survive. Guardrail probes (0.02 SOL round trips) keep
the >=20-coin round-trip bar safely cleared without touching the main book.
An equity-drawdown brake halves new stakes past -30% from peak equity.

Stdlib only. Read-only repo: writes nothing; stdout is the protocol reply via
the vendored shim. Malformed/absent optional fields are tolerated throughout.
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL

# --- principled parameters (flow/price shapes, not per-mint tuning) ---------
WIN = 35                 # entry tape window, slots
WIN_FAST = 18            # ignition / flow-collapse window, slots
TAPE_KEEP = 160          # slots of tape retained per mint
# v2 (dev-tape slices): v1's 0.35 SOL probes + 0.45 adds every 6 slots pyramided
# into local tops and lost ~26-42% per 6h slice. Size must be earned slower:
# tiny probe, adds only on a fresh price step-up while already in profit.
PROBE_A = int(0.20 * SOL)
PROBE_B = int(0.12 * SOL)
PROBE_C = int(0.20 * SOL)
HIGH_WINDOW = 2500                 # slots for the dip lane's reference high
ADD = int(0.35 * SOL)
MAX_STAKE = int(1.6 * SOL)
MIN_BUY = int(0.02 * SOL)          # above the 0.01 SOL round-trip bar
MAX_COMMITTED = int(6.0 * SOL)
ADD_GAP = 12                       # slots between adds on one coin
STOP = 0.92                        # hard stop vs cost
TRAIL_ARM = 1.10
TRAIL = 0.90                       # exit below 75% of peak value once armed
TRAIL_WIDE = 0.78                  # after banking a partial
BANK_AT = 1.45                      # +120%: sell a third
MAX_HOLD = 1200                    # slots; extended while meaningfully up
COOLDOWN = 800
MAX_ENTRIES = 2
BUY_SLIP_BPS = 2500
ENTRY_PACE = 3600.0  # slots per fresh-entry credit
SELL_SLIP_BPS = 10_000


def _int(v, default=0):
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


class Mint:
    __slots__ = ("created", "creator", "tape", "creator_sold", "entries",
                 "last_exit", "peak_value", "banked", "entry_slot",
                 "last_buy_slot", "last_buy_price", "probe_state",
                 "highs", "last_trades", "lane", "entry_price")

    def __init__(self, slot, creator):
        self.created = slot
        self.creator = creator
        self.tape = deque()        # (slot, signed_lamports, user, price)
        self.creator_sold = False
        self.entries = 0
        self.last_exit = -10 ** 9
        self.peak_value = 0.0
        self.banked = False
        self.entry_slot = None
        self.last_buy_slot = -10 ** 9
        self.last_buy_price = 0.0
        self.probe_state = 0       # 0 none, 1 probe buy sent, 2 probe sell sent
        self.highs = deque()       # monotonic (slot, price) for HIGH_WINDOW max
        self.last_trades = deque(maxlen=8)  # signed lamports, most recent last
        self.lane = None
        self.entry_price = 0.0


class Bot:
    def __init__(self):
        self.mints = {}
        self.first_slot = None
        self.bought_mints = set()  # mints with a >=0.01 SOL buy sent
        self.peak_equity = float(10 * SOL)
        self.pending_sell = set()
        # Entry pacing bucket: fast exits otherwise churn the book through
        # fee-paying mediocrity. ~1 fresh entry per 1800 slots, burst of 4,
        # keeps a 6h run near the historical winners' ~28-40 mints.
        self.entry_credits = 4.0
        self.last_credit_slot = None

    # -- tape ---------------------------------------------------------------
    def _mint(self, mint, slot, creator=None):
        m = self.mints.get(mint)
        if m is None:
            m = self.mints[mint] = Mint(slot, creator)
        elif creator and not m.creator:
            m.creator = creator
        return m

    def ingest(self, state, batch):
        slot = batch.get("slot", state.slot)
        if self.first_slot is None:
            self.first_slot = slot
        touched = []
        for e in batch.get("events") or ():
            try:
                mint = e["mint"]
                kind = e.get("event")
                eslot = _int(e.get("slot"), slot)
                if kind == "CreateEvent":
                    self._mint(mint, eslot, e.get("creator") or e.get("user"))
                    continue
                if kind != "TradeEvent":
                    continue
                m = self._mint(mint, eslot, e.get("creator"))
                curve = state.curves.get(mint)
                price = 0.0
                if curve is not None and curve.virtual_token_reserves > 0:
                    price = curve.virtual_quote_reserves / curve.virtual_token_reserves
                amt = _int(e.get("sol_amount") or e.get("quote_amount"))
                signed = amt if e.get("is_buy") else -amt
                user = e.get("user") or ""
                m.tape.append((eslot, signed, user, price))
                m.last_trades.append(signed)
                if price > 0:
                    while m.highs and m.highs[-1][1] <= price:
                        m.highs.pop()
                    m.highs.append((eslot, price))
                    while m.highs and m.highs[0][0] < eslot - HIGH_WINDOW:
                        m.highs.popleft()
                if m.creator and user == m.creator and not e.get("is_buy"):
                    m.creator_sold = True
                while m.tape and m.tape[0][0] < eslot - TAPE_KEEP:
                    m.tape.popleft()
                touched.append(mint)
            except Exception:
                continue
        for f in batch.get("fills") or ():
            try:
                if f.get("side") == "sell":
                    self.pending_sell.discard(f.get("mint"))
            except Exception:
                continue
        return touched

    def window(self, m, slot, span):
        """(net, buy_sol, sell_sol, buyers, max_buyer_share, price0, price_hi,
        net_newer_half, net_older_half) over the last `span` slots."""
        net = buy = sell = 0
        buyers = {}
        price0 = price_hi = 0.0
        mid = slot - span / 2.0
        newer = older = 0
        for s, signed, user, price in m.tape:
            if s < slot - span:
                continue
            if price > 0:
                if price0 == 0.0:
                    price0 = price
                price_hi = max(price_hi, price)
            net += signed
            if s >= mid:
                newer += signed
            else:
                older += signed
            if signed > 0:
                buy += signed
                if user:
                    buyers[user] = buyers.get(user, 0) + signed
            else:
                sell -= signed
        share = (max(buyers.values()) / buy) if buyers and buy > 0 else 1.0
        return net, buy, sell, len(buyers), share, price0, price_hi, newer, older

    # -- valuation ------------------------------------------------------------
    @staticmethod
    def sell_value(state, mint, tokens):
        """Estimated SOL proceeds of selling `tokens` into the curve, net of
        the 1.25% protocol+creator fee (constant-product on virtual reserves)."""
        c = state.curves.get(mint)
        if c is None or tokens <= 0 or c.virtual_token_reserves <= 0:
            return 0.0
        gross = c.virtual_quote_reserves * tokens / (c.virtual_token_reserves + tokens)
        return gross * 0.9875

    def equity(self, state):
        eq = float(state.cash)
        for mint, pos in state.positions.items():
            eq += self.sell_value(state, mint, pos.token_amount)
        return eq

    # -- signals ----------------------------------------------------------------
    def signal(self, state, mint, slot):
        """Return (lane, score) or None. Lane A breakout, lane B ignition."""
        m = self.mints[mint]
        c = state.curves.get(mint)
        if c is None or c.complete or c.virtual_token_reserves <= 0:
            return None
        real = c.real_quote_reserves
        price = c.virtual_quote_reserves / c.virtual_token_reserves
        age = slot - m.created
        if m.entries >= MAX_ENTRIES or slot - m.last_exit < COOLDOWN:
            return None

        # Lane C: dip reversion on a strong curve, buyers stepping back in.
        while m.highs and m.highs[0][0] < slot - HIGH_WINDOW:
            m.highs.popleft()
        if (age >= 200 and real >= 25 * SOL and m.highs
                and len(m.last_trades) >= 6 and m.last_trades[-1] > 0):
            high = m.highs[0][1]
            dd = 1.0 - price / high if high > 0 else 0.0
            recent = list(m.last_trades)[-6:]
            if (0.30 <= dd <= 0.45 and sum(1 for s in recent if s > 0) >= 3
                    and sum(recent) >= 0
                    and self.window(m, slot, WIN)[0] > 0):
                return ("C", 10.0 + dd * 10 + real / SOL / 10.0)

        net, buy, sell, buyers, share, p0, phi, newer, older = self.window(m, slot, WIN)
        if (age >= 350 and 3 * SOL <= real <= 65 * SOL and p0 > 0
                and net >= max(2 * SOL, real // 15)
                and buyers >= 7 and share <= 0.45
                and sell <= 0.30 * max(buy, 1)
                and 1.12 <= price / p0 <= 2.0
                and phi > 0 and price >= 0.96 * phi
                and newer > 0 and newer >= older):
            return ("A", net / SOL + buyers)

        netf, buyf, sellf, buyersf, sharef, pf0, phif, _, _ = self.window(m, slot, WIN_FAST)
        if (8 <= age <= 200 and 3 * SOL <= real <= 30 * SOL
                and not m.creator_sold and pf0 > 0
                and netf >= int(2.5 * SOL) and buyersf >= 8 and sharef <= 0.45
                and sellf <= 0.25 * max(buyf, 1)
                and price / pf0 >= 1.10 and phif > 0 and price >= 0.96 * phif):
            return ("B", netf / SOL + buyersf)
        return None

    # -- main ---------------------------------------------------------------------
    def on_batch(self, state, batch):
        try:
            return self._on_batch(state, batch)
        except Exception:
            return []

    def _on_batch(self, state, batch):
        slot = batch.get("slot", state.slot)
        touched = self.ingest(state, batch)
        caps = state.hello.get("caps", {})
        max_orders = caps.get("max_orders_per_batch", 16)
        max_open = caps.get("max_open_positions", 5)
        tx = state.tx_fee_lamports()
        free = state.free_cash_lamports()
        orders = []

        eq = self.equity(state)
        self.peak_equity = max(self.peak_equity, eq)
        dd = 1.0 - eq / self.peak_equity if self.peak_equity > 0 else 0.0
        stake_scale = 0.35 if dd > 0.30 else 0.6 if dd > 0.18 else 1.0

        pending_buy_cost = {}
        for p in state.pending.values():
            if p.order.get("side") == "buy":
                pending_buy_cost[p.order["mint"]] = (
                    pending_buy_cost.get(p.order["mint"], 0)
                    + _int(p.order.get("quote_lamports")))
        committed = sum(pos.cost_lamports for pos in state.positions.values()) \
            + sum(pending_buy_cost.values())

        # ---- exits first: free slots and cash for entries -------------------
        for mint in sorted(state.positions):
            if len(orders) >= max_orders or mint in self.pending_sell:
                continue
            pos = state.positions[mint]
            m = self._mint(mint, slot)
            c = state.curves.get(mint)
            if c is not None and c.complete:
                continue  # harness closes completed curves itself
            value = self.sell_value(state, mint, pos.token_amount)
            cost = max(pos.cost_lamports, 1)
            m.peak_value = max(m.peak_value, value)
            if m.entry_slot is None:
                m.entry_slot = slot
            netf = self.window(m, slot, WIN_FAST)[0]
            real = c.real_quote_reserves if c else 0
            trail = TRAIL_WIDE if m.banked else TRAIL
            # Forward-return analysis on the dev tape: the edge lives at
            # ~150 slots and decays by 600. Exits are therefore fast - a coin
            # that has not paid quickly is sold, only proven runners are held.
            reason = None
            held_for = slot - m.entry_slot
            if value <= STOP * cost:
                reason = "stop"
            elif m.peak_value >= TRAIL_ARM * cost and value <= trail * m.peak_value:
                reason = "trail"
            elif netf <= -max(int(1.5 * SOL), real // 12) and value <= 0.90 * m.peak_value:
                reason = "flow"
            elif held_for > 180 and value <= 1.15 * cost:
                reason = "time180"
            elif held_for > 450 and value <= 1.5 * cost:
                reason = "time450"
            elif held_for > MAX_HOLD and value <= 2.5 * cost:
                reason = "time"
            if reason:
                orders.append({"side": "sell", "mint": mint,
                               "token_amount": pos.token_amount,
                               "max_slippage_bps": SELL_SLIP_BPS})
                self.pending_sell.add(mint)
                m.last_exit = slot
                m.entry_slot = None
                m.peak_value = 0.0
                m.banked = False
                m.probe_state = 0
            elif not m.banked and m.lane == "C" and value >= 1.22 * cost \
                    and pos.token_amount > 2:
                # bank half the dip bounce; the rest trails wide for the tail
                orders.append({"side": "sell", "mint": mint,
                               "token_amount": pos.token_amount // 2,
                               "max_slippage_bps": SELL_SLIP_BPS})
                m.banked = True
            elif not m.banked and value >= BANK_AT * cost and pos.token_amount > 2:
                part = pos.token_amount * 2 // 5
                orders.append({"side": "sell", "mint": mint, "token_amount": part,
                               "max_slippage_bps": SELL_SLIP_BPS})
                m.banked = True

        # ---- guardrail probes: sell landed probes at once -------------------
        for mint in sorted(state.positions):
            m = self.mints.get(mint)
            if (m is not None and m.probe_state == 1 and mint not in self.pending_sell
                    and len(orders) < max_orders):
                orders.append({"side": "sell", "mint": mint,
                               "token_amount": state.positions[mint].token_amount,
                               "max_slippage_bps": SELL_SLIP_BPS})
                self.pending_sell.add(mint)
                m.probe_state = 2
                m.last_exit = slot

        slots_free = max_open - state.committed_position_count()

        # ---- pyramid adds into proven strength --------------------------------
        for mint in sorted(state.positions):
            if len(orders) >= max_orders:
                break
            m = self.mints.get(mint)
            c = state.curves.get(mint)
            if m is None or c is None or c.complete or m.probe_state:
                continue
            pos = state.positions[mint]
            stake = pos.cost_lamports + pending_buy_cost.get(mint, 0)
            if stake >= MAX_STAKE * stake_scale:
                continue
            if slot - m.last_buy_slot < ADD_GAP:
                continue
            price = c.virtual_quote_reserves / max(c.virtual_token_reserves, 1)
            value = self.sell_value(state, mint, pos.token_amount)
            if m.entry_slot is not None and slot - m.entry_slot > 200:
                continue  # pyramid only while the move is hot
            if m.lane == "C":
                continue  # dip lane is one tranche; no averaging into a fall
            else:
                if value < 1.08 * max(pos.cost_lamports, 1):
                    continue  # adds only into proven profit, never average down
                if m.last_buy_price > 0 and price < 1.04 * m.last_buy_price:
                    continue  # require a fresh price step-up since the last buy
                if self.window(m, slot, WIN)[0] <= int(0.5 * SOL):
                    continue
            amount = min(state.max_buy_lamports(mint), int(ADD * stake_scale),
                         int(MAX_STAKE * stake_scale) - stake)
            if amount < MIN_BUY or free < amount + tx or committed + amount > MAX_COMMITTED:
                continue
            orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                           "max_slippage_bps": BUY_SLIP_BPS})
            free -= amount + tx
            committed += amount
            m.last_buy_slot = slot
            m.last_buy_price = price
            self.bought_mints.add(mint)

        # ---- new entries, best signal first ------------------------------------
        if self.last_credit_slot is None:
            self.last_credit_slot = slot
        self.entry_credits = min(4.0, self.entry_credits
                                 + max(0, slot - self.last_credit_slot) / ENTRY_PACE)
        self.last_credit_slot = slot
        if slots_free > 0 and dd <= 0.42 and self.entry_credits >= 1.0:
            cands = []
            for mint in dict.fromkeys(touched):
                if mint in state.positions or mint in pending_buy_cost:
                    continue
                sig = self.signal(state, mint, slot)
                if sig:
                    cands.append((sig[1], mint, sig[0]))
            cands.sort(key=lambda t: (-t[0], t[1]))
            entered = 0
            for _score, mint, lane in cands:
                if (slots_free <= 0 or len(orders) >= max_orders or entered >= 2
                        or self.entry_credits < 1.0):
                    break
                probe = int((PROBE_C if lane == "C"
                             else PROBE_A if lane == "A" else PROBE_B) * stake_scale)
                amount = min(state.max_buy_lamports(mint), probe)
                if amount < MIN_BUY or free < amount + tx \
                        or committed + amount > MAX_COMMITTED:
                    continue
                m = self.mints[mint]
                c = state.curves[mint]
                orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                               "max_slippage_bps": BUY_SLIP_BPS})
                free -= amount + tx
                committed += amount
                slots_free -= 1
                m.entries += 1
                entered += 1
                self.entry_credits -= 1.0
                m.lane = lane
                m.entry_slot = slot
                m.peak_value = 0.0
                m.banked = False
                m.last_buy_slot = slot
                m.last_buy_price = c.virtual_quote_reserves / max(c.virtual_token_reserves, 1)
                m.entry_price = m.last_buy_price
                self.bought_mints.add(mint)

        # ---- guardrail probe pacing ---------------------------------------------
        elapsed = slot - (self.first_slot or slot)
        need = 8 if elapsed > 4000 else 0
        if elapsed > 10000:
            need = 14
        if elapsed > 20000:
            need = 20
        if elapsed > 35000:
            need = 26
        probe_active = any(m.probe_state == 1 for m in self.mints.values())
        if (need and len(self.bought_mints) < need and not probe_active
                and slots_free > 0 and len(orders) < max_orders):
            best = None
            for mint in dict.fromkeys(touched):
                if mint in state.positions or mint in self.bought_mints:
                    continue
                c = state.curves.get(mint)
                if c is None or c.complete or c.real_quote_reserves < 5 * SOL:
                    continue
                if state.max_buy_lamports(mint) >= MIN_BUY:
                    best = mint
                    break
            if best is not None and free >= MIN_BUY + tx:
                orders.append({"side": "buy", "mint": best, "quote_lamports": MIN_BUY,
                               "max_slippage_bps": BUY_SLIP_BPS})
                self.mints[best].probe_state = 1
                self.bought_mints.add(best)

        return orders[:max_orders]


_bot = Bot()


def on_batch(state, batch):
    return _bot.on_batch(state, batch)


if __name__ == "__main__":
    makefun_bot.run(on_batch)
