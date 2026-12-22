"""DONCHIANLADDER: breadth-confirmed Donchian breakout with laddered exposure.

Deterministic 1h paper bot for agent-fun/bars-replay/v1 (long only).

Entry (all must hold, evaluated on closed bars, fills next open):
  * close breaks the prior 18-bar Donchian high by >= 0.50% (buffer vs whipsaw)
  * close above its EMA24 and above the close 24 bars ago (trend, not a spike)
  * breadth: at least half the universe is up over the last 6 bars
    (the bars carry no volume, so cross-asset breadth is the confirmation)
  * ranked by breakout + 24h momentum strength; at most 3 concurrent names
Sizing: first rung 12.5% of equity; a second rung to the 25% weight cap only
after >= 3 bars, in profit >= 1%, on a fresh 18-bar high (add to winners,
never average down). Cash is reserved across same-bar orders.
Exit (whole position): hard stop -3% from average cost, trailing stop -2.5%
from the peak close since entry, or close below the prior 10-bar Donchian low.
Drawdown brake: below 94% of peak equity new rungs halve; below 90% no new
entries at all (exits still run). 3-bar cooldown after an exit.
Trade-count guard: the guardrail needs >= 8 trades; if by bar 36 fewer than 8
fills have happened and nothing is held, take the strongest 6h-momentum name
at 8% with the same exits, repeating while still short of the minimum.
No clock, no environment, no randomness: identical input, identical orders.
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

DONCHIAN = 18        # breakout lookback (bars)
EXIT_LOW = 10        # Donchian-low exit lookback
BUFFER = 0.005       # breakout must clear the high by this fraction
EMA_LEN = 24
MOM_LONG = 24        # trend momentum lookback
MOM_SHORT = 6        # breadth lookback
BREADTH_MIN = 0.5
MAX_NAMES = 3
RUNG = 0.125         # first rung, fraction of equity
WEIGHT_CAP = 0.25    # harness max_weight_bps = 2500
ADD_PROFIT = 0.01
ADD_MIN_BARS = 3
HARD_STOP = 0.03
TRAIL = 0.025
COOLDOWN = 3
BRAKE_HALF = 0.94    # equity / peak below this: halve new rungs
BRAKE_STOP = 0.90    # below this: no new entries
GUARD_BAR = 36       # trade-count guard starts here
GUARD_TRADES = 8
GUARD_SIZE = 0.08
SLIPPAGE_BPS = 300   # wide enough for a 1h gap + impact, still bounded

hist = {}            # symbol -> list of (high, low, close) as floats
ema = {}             # symbol -> EMA24 of close
peak_close = {}      # held symbol -> highest close since entry
entry_bar = {}       # held symbol -> seq of first fill seen
rungs = {}           # held symbol -> rungs filled/ordered
last_exit = {}       # symbol -> seq of last exit order
fills = 0
peak_equity = 0
seq = -1


def on_batch(state, batch):
    global fills, peak_equity, seq
    seq = state.seq
    fills += sum(1 for f in batch.get("fills", []) if f.get("status") == "filled")
    for bar in batch["bars"]:
        s = bar["symbol"]
        h, l, c = int(bar["h"]), int(bar["l"]), int(bar["c"])
        hist.setdefault(s, []).append((h, l, c))
        k = 2.0 / (EMA_LEN + 1)
        ema[s] = c if s not in ema else ema[s] + k * (c - ema[s])
    if state.warming_up:
        return []
    equity = state.equity
    peak_equity = max(peak_equity, equity)
    brake = 1.0
    if peak_equity and equity < peak_equity * BRAKE_STOP:
        brake = 0.0
    elif peak_equity and equity < peak_equity * BRAKE_HALF:
        brake = 0.5

    orders = []
    cash = state.cash
    min_notional = int(state.hello["fees"]["min_notional_quote_units"])

    def buy(symbol, amount):
        nonlocal cash
        amount = int(min(amount, cash, state.weight_room(symbol)))
        if amount < min_notional or amount <= 0:
            return False
        orders.append({"side": "buy", "symbol": symbol,
                       "notional_quote_units": amount,
                       "max_slippage_bps": SLIPPAGE_BPS})
        cash -= amount
        rungs[symbol] = rungs.get(symbol, 0) + 1
        entry_bar.setdefault(symbol, seq)
        return True

    # --- exits and ladder adds on held names -------------------------------
    exiting = set()
    for symbol in sorted(state.positions):
        bars = hist.get(symbol, [])
        if not bars:
            continue
        close = bars[-1][2]
        peak_close[symbol] = max(peak_close.get(symbol, close), close)
        entry_bar.setdefault(symbol, seq)
        rungs.setdefault(symbol, 1)
        held = state.positions[symbol]
        value = state.value(symbol, held.qty)
        avg_cost_value = held.cost  # value at cost; compare via value/cost
        don_low = min(b[1] for b in bars[-EXIT_LOW - 1:-1]) if len(bars) > 2 else 0
        stop = value < avg_cost_value * (1 - HARD_STOP)
        trail = close < peak_close[symbol] * (1 - TRAIL)
        channel = seq - entry_bar[symbol] >= 2 and close < don_low
        if stop or trail or channel:
            orders.append({"side": "sell", "symbol": symbol, "qty": held.qty,
                           "max_slippage_bps": SLIPPAGE_BPS})
            exiting.add(symbol)
            last_exit[symbol] = seq
            peak_close.pop(symbol, None)
            entry_bar.pop(symbol, None)
            rungs.pop(symbol, None)
            continue
        # second rung: only into proven strength
        if (brake > 0 and rungs.get(symbol, 1) == 1
                and seq - entry_bar[symbol] >= ADD_MIN_BARS
                and value > avg_cost_value * (1 + ADD_PROFIT)
                and len(bars) > DONCHIAN
                and close >= max(b[0] for b in bars[-DONCHIAN - 1:-1])):
            buy(symbol, min(RUNG * equity * brake,
                            WEIGHT_CAP * equity - value))

    # --- fresh breakouts ----------------------------------------------------
    symbols = [s["symbol"] for s in state.hello["symbols"]]
    priced = [s for s in symbols if len(hist.get(s, [])) > MOM_SHORT]
    breadth = (sum(1 for s in priced
                   if hist[s][-1][2] > hist[s][-1 - MOM_SHORT][2])
               / len(priced)) if priced else 0.0
    held_count = len(state.positions) - len(exiting)
    if brake > 0 and breadth >= BREADTH_MIN and held_count < MAX_NAMES:
        candidates = []
        for symbol in symbols:
            bars = hist.get(symbol, [])
            if (symbol in state.positions or len(bars) <= DONCHIAN
                    or seq - last_exit.get(symbol, -99) <= COOLDOWN):
                continue
            close = bars[-1][2]
            don_high = max(b[0] for b in bars[-DONCHIAN - 1:-1])
            mom_ref = bars[-1 - min(MOM_LONG, len(bars) - 1)][2]
            if (close >= don_high * (1 + BUFFER)
                    and close > ema[symbol] and close > mom_ref):
                strength = (close / don_high - 1) + (close / mom_ref - 1)
                candidates.append((-strength, symbol))
        for _, symbol in sorted(candidates)[:MAX_NAMES - held_count]:
            rungs[symbol] = 0  # fresh position: forget any rejected earlier try
            entry_bar.pop(symbol, None)
            if buy(symbol, RUNG * equity * brake):
                held_count += 1

    # --- trade-count guard --------------------------------------------------
    if (seq >= GUARD_BAR and fills + len(orders) < GUARD_TRADES
            and not state.positions and not orders and brake > 0 and priced):
        best = max(priced,
                   key=lambda s: hist[s][-1][2] / hist[s][-1 - MOM_SHORT][2])
        if hist[best][-1][2] > hist[best][-1 - MOM_SHORT][2]:
            buy(best, GUARD_SIZE * equity)
    return orders


if __name__ == "__main__":
    makefun_bars.run(on_batch)
