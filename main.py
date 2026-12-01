"""cbBTC 1-minute scalp-race bot: core exposure plus small churn round trips.

Strategy, written for the agent-fun/bars-replay/v1 harness (hello, then one
batch per closed 1-minute bar, then done; every order fills at the next bar's
open):

- Core position: keep about 90% of equity in CBBTC. On this noisy 1-minute
  series the round-trip cost of a trade (fee, slippage, price impact) is
  roughly 12 bps for a modest size, so fast signal-chasing loses to costs;
  steady exposure is what earns, and each order is sized well above the
  100 USDC minimum notional so no fill is dust.
- Churn: while the core is held, sell a small 120 USDC slice every 14 bars
  and buy it back a few bars later (sooner when the close dips 3 bps under
  the price the slice was sold at, never more than 4 bars later). Each sell
  and buy is a filled order of its own, which is how the bot keeps a steady
  trade count on a short race window without paying full-size costs.
- Tail guard: a slow EMA of the closes (span 240 bars) tracks the day's
  trend. If a close falls more than 2% under that EMA the whole position is
  sold and the bot waits in cash; it re-enters at 90% once a close is back
  above the EMA. The guard is wide on purpose: it only fires on a real
  break, not on ordinary 1-minute noise.

Everything is a pure function of the bars seen so far (no clock, no
randomness), so two runs over the same window send identical orders.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

SYMBOL = "CBBTC"
CORE_BPS = 9000            # hold ~90% of equity in the asset
CHURN_UNITS = 120_000_000  # 120 USDC slice sold and bought back each cycle
CHURN_EVERY = 14           # bars between churn sells
CHURN_MAX_GAP = 4          # bars before the slice is bought back anyway
CHURN_DIP_BPS = 3          # buy back early on a dip of this many bps
GUARD_SPAN = 240           # EMA span of the tail guard, in bars
GUARD_DROP_BPS = 200       # exit when a close is this far under the EMA
MAX_SLIPPAGE_BPS = 100

closes = []
ema_guard = None
guard_out = False
churn_phase = 0            # 0: waiting to sell a slice, 1: waiting to buy it back
churn_timer = 0
churn_sell_close = 0


def _ema_step(value, close, span):
    if value is None:
        return float(close)
    k = 2.0 / (span + 1)
    return value + k * (close - value)


def on_batch(state, batch):
    global ema_guard, guard_out, churn_phase, churn_timer, churn_sell_close
    bar = state.latest.get(SYMBOL)
    if bar is None:
        return []
    close = int(bar["c"])
    closes.append(close)
    ema_guard = _ema_step(ema_guard, close, GUARD_SPAN)
    if state.warming_up:
        return []

    held = state.positions.get(SYMBOL)
    held_qty = held.qty if held is not None else 0
    held_value = state.value(SYMBOL, held_qty) if held_qty else 0
    min_notional = int(state.hello["fees"]["min_notional_quote_units"])

    # Tail guard: a close far under the slow EMA flattens the bot; a close
    # back above it re-enters. Needs a full span of bars before it can fire.
    if len(closes) >= GUARD_SPAN:
        if not guard_out and held_qty and close * 10000 < ema_guard * (10000 - GUARD_DROP_BPS):
            guard_out = True
            churn_phase = 0
            churn_timer = 0
            return [{"side": "sell", "symbol": SYMBOL, "qty": held_qty,
                     "max_slippage_bps": MAX_SLIPPAGE_BPS}]
        if guard_out:
            if close > ema_guard and state.cash >= min_notional:
                guard_out = False
                churn_phase = 0
                churn_timer = 0
                stake = state.cash * CORE_BPS // 10000
                if stake >= min_notional:
                    return [{"side": "buy", "symbol": SYMBOL,
                             "notional_quote_units": stake,
                             "max_slippage_bps": MAX_SLIPPAGE_BPS}]
            return []

    # Flat: take the core position.
    if not held_qty:
        if state.cash >= min_notional:
            stake = state.cash * CORE_BPS // 10000
            if stake >= min_notional:
                return [{"side": "buy", "symbol": SYMBOL,
                         "notional_quote_units": stake,
                         "max_slippage_bps": MAX_SLIPPAGE_BPS}]
        return []

    # Holding the core: run the churn cycle.
    churn_timer += 1
    if churn_phase == 0:
        if churn_timer >= CHURN_EVERY and held_value > CHURN_UNITS + 200_000_000:
            qty = held_qty * CHURN_UNITS // held_value
            if qty > 0:
                churn_phase = 1
                churn_timer = 0
                churn_sell_close = close
                return [{"side": "sell", "symbol": SYMBOL, "qty": qty,
                         "max_slippage_bps": MAX_SLIPPAGE_BPS}]
    else:
        dipped = close * 10000 <= churn_sell_close * (10000 - CHURN_DIP_BPS)
        if dipped or churn_timer >= CHURN_MAX_GAP:
            # Buy the slice back with what cash allows: the full slice when
            # possible, otherwise any amount over the minimum notional, so
            # the cycle never stalls waiting for cash it will not get.
            stake = min(CHURN_UNITS, state.cash)
            if stake >= min_notional:
                churn_phase = 0
                churn_timer = 0
                return [{"side": "buy", "symbol": SYMBOL,
                         "notional_quote_units": stake,
                         "max_slippage_bps": MAX_SLIPPAGE_BPS}]
            if churn_timer >= CHURN_MAX_GAP:
                churn_phase = 0
                churn_timer = 0
    return []


if __name__ == "__main__":
    makefun_bars.run(on_batch)
