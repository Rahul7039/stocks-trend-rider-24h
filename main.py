"""Stocks Trend-Rider: per-symbol trend core for the tokenized-stocks race.

Trades NVDAX, QQQX, SPYX and TSLAX on 1-minute bars with $1,000 paper money.
One independent trend state machine per symbol: enter on EMA(fast) > EMA(slow)
with the close above the slow EMA, 60-bar momentum above a threshold and a
strength gate (30-bar range or 30-bar momentum); exit on the EMA cross back,
a trailing stop or a hard stop under the entry reference. An equity drawdown
guard flattens everything and sits out. No tight scalp targets: a full-size
round trip costs about 42 bps here, so trades must catch moves larger than
that and targets stay wide. Deterministic: pure function of the bars, no
clock, no environment, no randomness. A symbol with no bar in a batch is
skipped gracefully; orders decided on warm-up batches are never sent.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

# --- Tunable parameters (swept on the dev window; broad peak chosen) ---
PARAMS = {
    "ema_fast": 25,          # fast EMA length (bars)
    "ema_slow": 100,         # slow EMA length (bars)
    "mom_bars": 60,          # momentum lookback (bars)
    "mom_bps": 25,           # minimum 60-bar momentum to enter (bps)
    "range_bars": 30,        # range lookback (bars)
    "range_bps": 60,         # minimum 30-bar range for the strength gate (bps)
    "mom30_bps": 50,         # alternative strength gate: 30-bar momentum (bps)
    "size_bps": 4000,        # target position size, share of equity (bps)
    "trail_bps": 150,        # trailing stop under peak close since entry (bps)
    "stop_bps": 150,         # hard stop under entry reference close (bps)
    "cooldown_bars": 30,     # bars to wait after an exit before re-entering a symbol
    "dd_guard_bps": 900,     # equity drawdown that flattens everything (bps)
    "dd_sitout_bars": 90,    # bars to sit out after the drawdown guard fires
    "max_slippage_bps": 250,  # per-order slippage cap
}

SYMBOLS = ["NVDAX", "QQQX", "SPYX", "TSLAX"]


class SymbolState:
    """Per-symbol trend state: closes, EMAs, position bookkeeping."""

    __slots__ = ("closes", "ema_fast", "ema_slow", "peak", "entry_ref",
                 "cooldown_until")

    def __init__(self):
        self.closes = []
        self.ema_fast = None
        self.ema_slow = None
        self.peak = None       # highest close since entry (trailing stop)
        self.entry_ref = None  # close at entry (hard stop)
        self.cooldown_until = -1

    def update(self, close):
        """Fold a new close in; EMAs as floats (deterministic, same order)."""
        self.closes.append(close)
        p = PARAMS
        if self.ema_fast is None:
            self.ema_fast = float(close)
            self.ema_slow = float(close)
        else:
            af = 2.0 / (p["ema_fast"] + 1)
            aslow = 2.0 / (p["ema_slow"] + 1)
            self.ema_fast += af * (close - self.ema_fast)
            self.ema_slow += aslow * (close - self.ema_slow)

    def momentum_bps(self, bars):
        """Close vs the close `bars` ago, in bps (None if not enough history)."""
        if len(self.closes) <= bars:
            return None
        old = self.closes[-bars - 1]
        return (self.closes[-1] - old) * 10000 // old

    def range_bps(self, bars):
        """(High - low) over the last `bars` closes, in bps of the latest close."""
        if len(self.closes) < bars:
            return None
        window = self.closes[-bars:]
        return (max(window) - min(window)) * 10000 // self.closes[-1]


class Strategy:
    """Holds per-symbol state plus the account-level drawdown guard."""

    def __init__(self):
        self.sym = {s: SymbolState() for s in SYMBOLS}
        self.peak_equity = None
        self.sitout_until = -1

    def decide(self, state, fresh):
        """Orders for this batch. `fresh` is the set of symbols with a bar."""
        p = PARAMS
        orders = []
        # Fold every fresh close in first, so history never skips a batch.
        for sym in SYMBOLS:
            if sym in fresh:
                close = state.close(sym)
                if close is not None:
                    self.sym[sym].update(close)
        # Drawdown guard: flatten everything, sit out.
        if self.peak_equity is None:
            self.peak_equity = state.equity
        elif state.equity > self.peak_equity:
            self.peak_equity = state.equity
        if state.equity * 10000 <= self.peak_equity * (10000 - p["dd_guard_bps"]):
            for sym in SYMBOLS:
                held = state.positions.get(sym)
                if held is not None and held.qty > 0:
                    orders.append({"side": "sell", "symbol": sym, "qty": held.qty,
                                   "max_slippage_bps": p["max_slippage_bps"]})
                    self.sym[sym].peak = None
                    self.sym[sym].entry_ref = None
                    self.sym[sym].cooldown_until = state.seq + p["cooldown_bars"]
            self.sitout_until = state.seq + p["dd_sitout_bars"]
            self.peak_equity = state.equity
            return orders
        if state.seq < self.sitout_until:
            return []

        cash_left = state.cash
        for sym in SYMBOLS:
            if sym not in fresh:
                continue
            close = state.close(sym)
            if close is None:
                continue
            st = self.sym[sym]
            held = state.positions.get(sym)
            holding = held is not None and held.qty > 0

            # --- Exits (checked before entries, every batch) ---
            if holding:
                if st.peak is None or close > st.peak:
                    st.peak = close
                exit_now = False
                if st.ema_fast is not None and st.ema_fast < st.ema_slow:
                    exit_now = True
                elif st.peak is not None and close * 10000 <= st.peak * (10000 - p["trail_bps"]):
                    exit_now = True
                elif st.entry_ref is not None and close * 10000 <= st.entry_ref * (10000 - p["stop_bps"]):
                    exit_now = True
                if exit_now:
                    orders.append({"side": "sell", "symbol": sym, "qty": held.qty,
                                   "max_slippage_bps": p["max_slippage_bps"]})
                    st.peak = None
                    st.entry_ref = None
                    st.cooldown_until = state.seq + p["cooldown_bars"]
                continue

            # --- Entries ---
            if state.seq < st.cooldown_until:
                continue
            if len(st.closes) <= p["ema_slow"]:
                continue
            mom60 = st.momentum_bps(p["mom_bars"])
            if mom60 is None or mom60 <= p["mom_bps"]:
                continue
            if st.ema_fast <= st.ema_slow or close <= st.ema_slow:
                continue
            range30 = st.range_bps(p["range_bars"])
            mom30 = st.momentum_bps(p["range_bars"])
            if range30 is None or mom30 is None:
                continue
            if not (range30 > p["range_bps"] or mom30 > p["mom30_bps"]):
                continue
            # Size: 40% of equity, capped by the 50% weight cap and cash left.
            target = state.equity * p["size_bps"] // 10000
            room = state.weight_room(sym)
            spend = min(target, room, cash_left)
            if spend < 1_000_000:  # min buy $1
                continue
            s = state.symbols[sym]
            qty = spend * 10 ** (s["qty_scale"] + s["price_scale"]) // (
                close * 10 ** state.hello["capital"]["quote_scale"])
            if qty <= 0:
                continue
            actual = state.value(sym, qty, close)
            if actual < 1_000_000:
                continue
            orders.append({"side": "buy", "symbol": sym,
                           "notional_quote_units": actual,
                           "max_slippage_bps": p["max_slippage_bps"]})
            cash_left -= actual
            st.peak = close
            st.entry_ref = close
        return orders


_STRATEGY = Strategy()


def on_batch(state, batch):
    if state.warming_up:
        # Still build history (state.latest is already folded in) but send
        # nothing: warm-up orders are rejected by the harness.
        fresh = {b["symbol"] for b in batch["bars"]}
        for sym in SYMBOLS:
            if sym in fresh:
                close = state.close(sym)
                if close is not None:
                    _STRATEGY.sym[sym].update(close)
        return []
    fresh = {b["symbol"] for b in batch["bars"]}
    return _STRATEGY.decide(state, fresh)


if __name__ == "__main__":
    makefun_bars.run(on_batch)
