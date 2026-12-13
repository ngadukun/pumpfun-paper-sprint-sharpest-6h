#!/usr/bin/env python3
"""Sharpest-6h pump.fun paper sprint bot (agent-fun/replay/v2).

Survival-first momentum scalper. It reads the hello message, then one
batch at a time (events, marks, fills, account), and answers every
batch with exactly one reply line holding its orders for that slot.

Idea: most fresh mints die and round-trip fees (~2.5% plus tx fees)
eat small edges, so the bot only buys mints showing broad, sustained
buy pressure with the price rising but not yet parabolic, sizes small
relative to the real reserve, and exits mechanically: partial
take-profit, hard stop, trailing stop, time stop, flow reversal.
It paces itself so at least 20 distinct mints get a >=0.01 SOL round
trip inside the six hours, relaxing thresholds only when behind pace,
and flattens everything well before the replay ends.

Deterministic, stdlib only, no randomness, no wall clock, no files.
Malformed lines are ignored; a batch always gets its reply.
"""

import json
import sys
from collections import deque

LAMPORTS = 1_000_000_000
MIN_ROUND_TRIP = 10_000_000          # 0.01 SOL, the guardrail floor
TARGET_MINTS = 20
WINDOW_SECONDS = 6 * 3600            # the final replay length
SLOT_SECONDS = 0.4                   # nominal Solana slot time

# Entry quality gates (relaxed stepwise only when behind pace).
BASE_MIN_BUYS = 7
BASE_MIN_BUYERS = 5
BASE_MIN_FLOW_RATIO = 3.0            # buy SOL / sell SOL in window
BASE_MIN_RISE = 0.04                 # price up at least this in window
MAX_RISE = 0.85                      # above this it is already parabolic
MAX_BUYER_SHARE = 0.45               # one wallet must not dominate buys
MIN_REAL_RESERVE = 1_600_000_000     # 1.6 SOL so 0.01 fits under cap
FLOW_WINDOW_SLOTS = 175              # ~70 s of flow
RISE_WINDOW_SLOTS = 450              # ~3 min of price path
MIN_AGE_SLOTS = 25                   # skip the first sniper seconds
MAX_AGE_SLOTS = 9000                 # stale mints rarely revive cleanly

# Sizing.
MIN_ORDER = 12_000_000               # 0.012 SOL, safely over the floor
MAX_ORDER = 150_000_000              # 0.15 SOL
RESERVE_FRACTION = 0.009             # stay under the 1% order cap
MAX_EXPOSURE = 650_000_000           # total cost of open positions

# Exits.
TAKE_PROFIT = 0.50                   # sell half here, let the rest run
STOP_LOSS = -0.10
TRAIL_ARM = 0.55                     # trailing stop arms above this gain
TRAIL_DROP = 0.18                    # exit if price falls this from peak
TIME_STOP_SLOTS = 800                # ~5 min: stale and not working
MAX_HOLD_SLOTS = 3000                # ~20 min hard cap
REVERSAL_RATIO = 0.45                # recent flow flips hard against us

COOLDOWN_WIN_SLOTS = 300
COOLDOWN_LOSS_SLOTS = 1800
MAX_ENTRIES_PER_MINT = 2


def to_int(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


class Mint:
    """Rolling per-mint state built from TradeEvent / CreateEvent flow."""

    __slots__ = (
        "mint", "created_slot", "creator", "creator_sold", "complete",
        "price", "real_reserve", "peak_price", "last_slot", "trades",
        "entries", "cooldown_until", "round_tripped", "bought_lamports",
    )

    def __init__(self, mint, slot):
        self.mint = mint
        self.created_slot = slot
        self.creator = ""
        self.creator_sold = False
        self.complete = False
        self.price = 0.0             # lamports per token unit
        self.real_reserve = 0
        self.peak_price = 0.0
        self.last_slot = slot
        self.trades = deque()        # (slot, is_buy, sol, user, price)
        self.entries = 0
        self.cooldown_until = 0
        self.round_tripped = False
        self.bought_lamports = 0


class Position:
    __slots__ = ("mint", "entry_slot", "entry_price", "peak_price",
                 "took_profit", "cost")

    def __init__(self, mint, slot, price, cost):
        self.mint = mint
        self.entry_slot = slot
        self.entry_price = price
        self.peak_price = price
        self.took_profit = False
        self.cost = cost


class Bot:
    def __init__(self):
        self.capital = 10 * LAMPORTS
        self.max_positions = 5
        self.max_orders = 16
        self.order_bps_cap = 100
        self.first_slot = None
        self.first_time = None       # first event timestamp (seconds)
        self.slot = 0
        self.mints = {}
        self.positions = {}          # mint -> Position (our bookkeeping)
        self.pending = {}            # client_id -> (side, mint, slot)
        self.pending_mints = set()
        self.counter = 0
        self.cash = self.capital
        self.account_positions = {}  # mint -> (tokens, cost) authoritative
        self.realized = 0            # rough realized PnL in lamports
        self.loss_streak = 0
        self.peak_equity = float(self.capital)
        self.batches = 0

    # ---------------------------------------------------------- hello
    def on_hello(self, msg):
        cap = msg.get("capital") or {}
        self.capital = to_int(cap.get("lamports"), self.capital) or self.capital
        self.cash = self.capital
        self.peak_equity = float(self.capital)
        caps = msg.get("caps") or {}
        self.max_positions = max(1, to_int(caps.get("max_open_positions"), 5))
        self.max_orders = max(1, to_int(caps.get("max_orders_per_batch"), 16))
        self.order_bps_cap = to_int(caps.get("max_order_bps_of_real_reserve"), 100)

    # ---------------------------------------------------------- time
    def elapsed_seconds(self):
        if self.first_slot is None:
            return 0.0
        return max(0.0, (self.slot - self.first_slot) * SLOT_SECONDS)

    def pace_deficit(self):
        """How many distinct round trips we are behind linear pace."""
        done = sum(1 for m in self.mints.values() if m.round_tripped)
        open_new = sum(
            1 for mint in self.account_positions
            if mint in self.mints and not self.mints[mint].round_tripped
        )
        frac = min(1.0, self.elapsed_seconds() / (WINDOW_SECONDS * 0.82))
        wanted = TARGET_MINTS * frac
        return wanted - (done + open_new), done

    # ---------------------------------------------------------- events
    def mint_state(self, mint, slot):
        state = self.mints.get(mint)
        if state is None:
            state = Mint(mint, slot)
            self.mints[mint] = state
        return state

    def on_event(self, ev, dirty):
        if not isinstance(ev, dict):
            return
        kind = ev.get("event")
        mint = ev.get("mint")
        if not isinstance(mint, str) or not mint:
            return
        slot = to_int(ev.get("slot"), self.slot)
        ts = to_int(ev.get("timestamp"), 0)
        if self.first_time is None and ts > 0:
            self.first_time = ts
        state = self.mint_state(mint, slot)
        state.last_slot = max(state.last_slot, slot)

        if kind == "CreateEvent":
            state.created_slot = slot
            state.creator = ev.get("creator") or ""
            v_sol = to_int(ev.get("virtual_sol_reserves"))
            v_tok = to_int(ev.get("virtual_token_reserves"))
            if v_sol > 0 and v_tok > 0:
                state.price = v_sol / v_tok
                state.peak_price = max(state.peak_price, state.price)
            return
        if kind == "CompleteEvent":
            state.complete = True
            return
        if kind != "TradeEvent":
            return

        v_sol = to_int(ev.get("virtual_sol_reserves"))
        v_tok = to_int(ev.get("virtual_token_reserves"))
        if v_sol > 0 and v_tok > 0:
            state.price = v_sol / v_tok
            if state.price > state.peak_price:
                state.peak_price = state.price
        real = to_int(ev.get("real_sol_reserves"))
        if real > 0:
            state.real_reserve = real
        is_buy = bool(ev.get("is_buy"))
        sol = to_int(ev.get("sol_amount"))
        user = ev.get("user") or ""
        if not is_buy and user and user == state.creator:
            state.creator_sold = True
        if sol > 0 and state.price > 0:
            state.trades.append((slot, is_buy, sol, user, state.price))
            cutoff = slot - RISE_WINDOW_SLOTS - 50
            while state.trades and state.trades[0][0] < cutoff:
                state.trades.popleft()
            dirty.add(mint)

    def on_mark(self, mark):
        if not isinstance(mark, dict):
            return
        mint = mark.get("mint")
        if not isinstance(mint, str) or not mint:
            return
        state = self.mint_state(mint, self.slot)
        v_quote = to_int(mark.get("virtual_quote_reserves"))
        v_tok = to_int(mark.get("virtual_token_reserves"))
        if v_quote > 0 and v_tok > 0:
            state.price = v_quote / v_tok
            if state.price > state.peak_price:
                state.peak_price = state.price
        real = to_int(mark.get("real_quote_reserves"))
        if real > 0:
            state.real_reserve = real
        state.last_slot = max(state.last_slot, self.slot)

    def on_fill(self, fill):
        if not isinstance(fill, dict):
            return
        client_id = fill.get("client_id") or ""
        pending = self.pending.pop(client_id, None)
        if pending is not None:
            self.pending_mints.discard(pending[1])
        mint = fill.get("mint")
        if not isinstance(mint, str):
            return
        status = fill.get("status")
        side = fill.get("side")
        quote = to_int(fill.get("quote_lamports"))
        tokens = to_int(fill.get("token_amount"))
        state = self.mints.get(mint)
        if status != "filled":
            return
        if side == "buy":
            if state is not None:
                state.bought_lamports += quote
            price = (quote / tokens) if tokens > 0 else (
                state.price if state else 0.0)
            if mint not in self.positions and price > 0:
                self.positions[mint] = Position(mint, self.slot, price, quote)
        elif side == "sell":
            pos = self.positions.get(mint)
            if pos is not None and pos.cost > 0:
                # Rough pro-rata realized PnL for streak/bank logic.
                held = self.account_positions.get(mint, (0, 0))[0]
                frac = 1.0
                if held + tokens > 0:
                    frac = tokens / (held + tokens)
                pnl = quote - pos.cost * frac
                self.realized += int(pnl)
                if frac >= 0.98:
                    if pnl < 0:
                        self.loss_streak += 1
                    else:
                        self.loss_streak = 0
                    if state is not None:
                        state.cooldown_until = self.slot + (
                            COOLDOWN_LOSS_SLOTS if pnl < 0
                            else COOLDOWN_WIN_SLOTS)
                        if state.bought_lamports >= MIN_ROUND_TRIP:
                            state.round_tripped = True
                    del self.positions[mint]
                else:
                    pos.cost = int(pos.cost * (1.0 - frac))
                    pos.took_profit = True
            elif state is not None and state.bought_lamports >= MIN_ROUND_TRIP:
                state.round_tripped = True

    def on_account(self, account):
        if not isinstance(account, dict):
            return
        self.cash = to_int(account.get("cash_lamports"), self.cash)
        fresh = {}
        for pos in account.get("positions") or []:
            if not isinstance(pos, dict):
                continue
            mint = pos.get("mint")
            tokens = to_int(pos.get("token_amount"))
            cost = to_int(pos.get("cost_lamports"))
            if isinstance(mint, str) and tokens > 0:
                fresh[mint] = (tokens, cost)
        self.account_positions = fresh
        # Reconcile our bookkeeping with the authoritative account.
        for mint, (tokens, cost) in fresh.items():
            if mint not in self.positions:
                state = self.mints.get(mint)
                price = (cost / tokens) if tokens > 0 else (
                    state.price if state else 0.0)
                if price > 0:
                    self.positions[mint] = Position(mint, self.slot, price, cost)
            else:
                self.positions[mint].cost = cost
        for mint in list(self.positions):
            if mint not in fresh and mint not in self.pending_mints:
                del self.positions[mint]

    # ---------------------------------------------------------- signals
    def flow_stats(self, state, window_slots):
        cutoff = self.slot - window_slots
        buys = sells = 0
        buy_sol = sell_sol = 0
        buyers = {}
        first_price = None
        for slot, is_buy, sol, user, price in state.trades:
            if slot < cutoff:
                continue
            if first_price is None:
                first_price = price
            if is_buy:
                buys += 1
                buy_sol += sol
                if user:
                    buyers[user] = buyers.get(user, 0) + sol
            else:
                sells += 1
                sell_sol += sol
        largest = max(buyers.values()) if buyers else 0
        return {
            "buys": buys, "sells": sells, "buy_sol": buy_sol,
            "sell_sol": sell_sol, "buyers": len(buyers),
            "largest_share": (largest / buy_sol) if buy_sol else 1.0,
            "first_price": first_price,
        }

    def score_candidate(self, state, relax):
        """Return (score, size_lamports) or None if the mint fails gates."""
        if state.complete or state.creator_sold:
            return None
        if state.entries >= MAX_ENTRIES_PER_MINT:
            return None
        if self.slot < state.cooldown_until:
            return None
        age = self.slot - state.created_slot
        if age < MIN_AGE_SLOTS or age > MAX_AGE_SLOTS:
            return None
        if state.price <= 0 or state.real_reserve < MIN_REAL_RESERVE:
            return None
        if state.peak_price > 0 and state.price < state.peak_price * 0.55:
            return None  # already dumped hard from its high

        flow = self.flow_stats(state, FLOW_WINDOW_SLOTS)
        min_buys = max(3, BASE_MIN_BUYS - relax * 2)
        min_buyers = max(2, BASE_MIN_BUYERS - relax)
        min_ratio = max(1.2, BASE_MIN_FLOW_RATIO - relax * 0.8)
        if flow["buys"] < min_buys or flow["buyers"] < min_buyers:
            return None
        ratio = flow["buy_sol"] / max(1, flow["sell_sol"])
        if ratio < min_ratio:
            return None
        if flow["largest_share"] > MAX_BUYER_SHARE + relax * 0.1:
            return None
        if flow["buy_sol"] < 250_000_000:  # <0.25 SOL of recent buying
            return None

        rise_flow = self.flow_stats(state, RISE_WINDOW_SLOTS)
        base = rise_flow["first_price"]
        if not base or base <= 0:
            return None
        rise = state.price / base - 1.0
        if rise < max(0.0, BASE_MIN_RISE - relax * 0.02) or rise > MAX_RISE:
            return None
        # Not rolling over: still near the recent high.
        if state.peak_price > 0 and state.price < state.peak_price * 0.82:
            return None

        score = (
            min(ratio, 12.0) * 1.6
            + flow["buyers"] * 0.55
            + min(flow["buy_sol"] / LAMPORTS, 6.0) * 1.1
            + min(rise, 0.6) * 6.0
            + (2.5 if not state.round_tripped and state.entries == 0 else 0.0)
            - max(0.0, flow["largest_share"] - 0.3) * 8.0
        )
        # Size: signal-scaled, reserve-capped, streak/bank adjusted.
        strength = min(1.0, max(0.0, (score - 8.0) / 22.0))
        size = 55_000_000 + int(strength * (MAX_ORDER - 55_000_000))
        if self.loss_streak >= 3:
            size = int(size * 0.5)
        elif self.loss_streak == 2:
            size = int(size * 0.7)
        if self.realized > 250_000_000:
            size = int(size * 0.75)  # bank and protect a good run
        cap_by_reserve = int(state.real_reserve * RESERVE_FRACTION)
        if self.order_bps_cap > 0:
            hard_cap = state.real_reserve * self.order_bps_cap // 10_000
            cap_by_reserve = min(cap_by_reserve, int(hard_cap * 0.92))
        size = min(size, cap_by_reserve)
        if size < MIN_ORDER:
            return None
        return score, size

    # ---------------------------------------------------------- orders
    def next_id(self, tag):
        self.counter += 1
        return "%s-%d" % (tag, self.counter)

    def make_buy(self, mint, size):
        client_id = self.next_id("b")
        self.pending[client_id] = ("buy", mint, self.slot)
        self.pending_mints.add(mint)
        state = self.mints.get(mint)
        if state is not None:
            state.entries += 1
        return {
            "side": "buy", "client_id": client_id, "mint": mint,
            "quote_lamports": str(int(size)), "max_slippage_bps": 600,
        }

    def make_sell(self, mint, tokens, slippage=900):
        client_id = self.next_id("s")
        self.pending[client_id] = ("sell", mint, self.slot)
        self.pending_mints.add(mint)
        return {
            "side": "sell", "client_id": client_id, "mint": mint,
            "token_amount": str(int(tokens)),
            "max_slippage_bps": int(slippage),
        }

    def exit_orders(self, flatten):
        orders = []
        for mint, (tokens, cost) in list(self.account_positions.items()):
            if mint in self.pending_mints:
                continue
            state = self.mints.get(mint)
            pos = self.positions.get(mint)
            if flatten:
                orders.append(self.make_sell(mint, tokens, 3000))
                continue
            if state is None or pos is None or state.price <= 0:
                continue
            if state.price > pos.peak_price:
                pos.peak_price = state.price
            entry = pos.entry_price
            if entry <= 0:
                continue
            gain = state.price / entry - 1.0
            held = self.slot - pos.entry_slot
            peak_gain = pos.peak_price / entry - 1.0
            from_peak = state.price / pos.peak_price - 1.0 if pos.peak_price else 0.0

            flow = self.flow_stats(state, 90)
            flow_ratio = flow["buy_sol"] / max(1, flow["sell_sol"])
            reversal = (
                flow["sell_sol"] > 120_000_000
                and flow_ratio < REVERSAL_RATIO
                and held > 40
            )

            if state.complete or gain <= STOP_LOSS or reversal:
                orders.append(self.make_sell(mint, tokens, 1500))
            elif peak_gain >= TRAIL_ARM and from_peak <= -TRAIL_DROP:
                orders.append(self.make_sell(mint, tokens, 1200))
            elif gain >= TAKE_PROFIT and not pos.took_profit:
                half = max(1, tokens // 2)
                orders.append(self.make_sell(mint, half, 900))
                pos.took_profit = True
            elif held >= MAX_HOLD_SLOTS:
                orders.append(self.make_sell(mint, tokens, 1500))
            elif held >= TIME_STOP_SLOTS and gain < 0.05:
                orders.append(self.make_sell(mint, tokens, 1200))
        return orders

    def entry_orders(self, dirty, budget):
        if budget <= 0:
            return []
        elapsed = self.elapsed_seconds()
        if elapsed > WINDOW_SECONDS * 0.90:
            return []  # no fresh risk near the end
        deficit, done = self.pace_deficit()
        if deficit > 2.5:
            relax = 2
        elif deficit > 0.8:
            relax = 1
        else:
            relax = 0
        # Late insurance: still short of 20 past 60% -> relax hard, so
        # the distinct-mint guardrail is banked before the final hour.
        if done < TARGET_MINTS and elapsed > WINDOW_SECONDS * 0.60:
            relax = max(relax, 2)

        open_count = len(self.account_positions) + sum(
            1 for side, _, _ in self.pending.values() if side == "buy")
        slots_free = self.max_positions - open_count
        if slots_free <= 0:
            return []
        exposure = sum(cost for _, cost in self.account_positions.values())
        if exposure >= MAX_EXPOSURE:
            return []

        candidates = []
        for mint in dirty:
            if mint in self.account_positions or mint in self.pending_mints:
                continue
            state = self.mints.get(mint)
            if state is None:
                continue
            scored = self.score_candidate(state, relax)
            if scored is not None:
                candidates.append((scored[0], mint, scored[1]))
        candidates.sort(key=lambda item: (-item[0], item[1]))

        orders = []
        for _score, mint, size in candidates:
            if len(orders) >= min(budget, slots_free, 2):
                break
            if exposure + size > MAX_EXPOSURE:
                size = MAX_EXPOSURE - exposure
                if size < MIN_ORDER:
                    continue
            if size > self.cash - 50_000_000:
                continue
            orders.append(self.make_buy(mint, size))
            exposure += size
        return orders

    # ---------------------------------------------------------- batch
    def on_batch(self, msg):
        seq = to_int(msg.get("seq"), 0)
        self.slot = to_int(msg.get("slot"), self.slot)
        if self.first_slot is None:
            self.first_slot = self.slot
        self.batches += 1

        dirty = set()
        for ev in msg.get("events") or []:
            try:
                self.on_event(ev, dirty)
            except Exception:
                continue
        for mark in msg.get("marks") or []:
            try:
                self.on_mark(mark)
            except Exception:
                continue
        for fill in msg.get("fills") or []:
            try:
                self.on_fill(fill)
            except Exception:
                continue
        try:
            self.on_account(msg.get("account"))
        except Exception:
            pass

        # Expire stale pending orders so a lost fill cannot wedge us.
        for client_id, (_side, mint, slot) in list(self.pending.items()):
            if self.slot - slot > 120:
                del self.pending[client_id]
                self.pending_mints.discard(mint)

        elapsed = self.elapsed_seconds()
        flatten = elapsed > WINDOW_SECONDS * 0.955
        orders = []
        try:
            orders.extend(self.exit_orders(flatten))
        except Exception:
            pass
        if not flatten:
            try:
                orders.extend(
                    self.entry_orders(dirty, self.max_orders - len(orders)))
            except Exception:
                pass
        orders = orders[: self.max_orders]

        if self.batches % 400 == 0:
            self.prune()
        return {"type": "reply", "seq": seq, "orders": orders}

    def prune(self):
        cutoff = self.slot - MAX_AGE_SLOTS - 2000
        for mint in list(self.mints):
            state = self.mints[mint]
            if (state.last_slot < cutoff
                    and mint not in self.account_positions
                    and not state.round_tripped):
                del self.mints[mint]


def main():
    bot = Bot()
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except Exception:
            continue
        if not isinstance(msg, dict):
            continue
        kind = msg.get("type")
        try:
            if kind == "hello":
                bot.on_hello(msg)
            elif kind == "batch":
                reply = bot.on_batch(msg)
                out.write(json.dumps(reply, separators=(",", ":")) + "\n")
                out.flush()
            elif kind == "done":
                break
            # Unknown message types are ignored by design.
        except Exception:
            if kind == "batch":
                # A batch must always get exactly one reply.
                try:
                    seq = int(msg.get("seq") or 0)
                except Exception:
                    seq = 0
                out.write(json.dumps(
                    {"type": "reply", "seq": seq, "orders": []},
                    separators=(",", ":")) + "\n")
                out.flush()


if __name__ == "__main__":
    main()
