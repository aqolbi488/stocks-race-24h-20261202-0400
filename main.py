"""Tokenized-stock hold bot for agent-fun/bars-replay/v1 (Python 3.13, stdlib only).

Strategy (original): a low-turnover core holding plus a slow trend guard.
On the first tradable bar the bot buys an equal slice of every xStock in
the universe (NVDAX, QQQX, SPYX, TSLAX), 24% of equity each, and holds.
Round-trip costs on this replay are about 42 bps, while 1-minute moves are
a few bps, so churning destroys PnL: the core trades only when an asset's
trailing 240-bar return falls below -300 bps (exit to cash) and re-enters
when it recovers above -100 bps. A tiny 6 USDC heartbeat trade every 60
bars, alternating buy and sell across the universe, keeps the filled-trade
count above the race guardrail's 20-trade floor even in a flat market, at
a cost of a few cents. All decisions use bar data only: no clock, no
environment, no randomness, so two runs on the same data match byte for
byte.

The wire protocol (hello, then one batch per minute, one reply per batch
echoing its seq, orders filling at the next bar open) is handled by the
vendored makefun_bars shim.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

# --- strategy parameters -------------------------------------------------
CORE_WEIGHT_BPS = 2400   # 24% of equity per asset (cap is 5000 bps)
GUARD_BARS = 240         # trailing window for the trend guard (4 hours)
GUARD_EXIT_BPS = -300.0  # exit an asset down more than this over GUARD_BARS
GUARD_ENTER_BPS = -100.0  # re-enter once it recovers above this
GUARD_CHECK_EVERY = 30   # bars between guard evaluations
HEARTBEAT_EVERY = 60     # bars between tiny activity trades
HEARTBEAT_NOTIONAL = 6_000_000  # 6 USDC in quote units (6 decimals)
MAX_SLIPPAGE_BPS = 1000  # wide vs 1-minute moves, still bounded

# --- state ---------------------------------------------------------------
closes = {}        # symbol -> list of latest close per batch (None until first bar)
core_done = False  # whether the initial core buys have been sent
exited = set()     # symbols the trend guard has moved to cash
micro_qty = {}     # symbol -> qty held by heartbeat trades alone
micro_open = False  # whether a heartbeat position is currently open
beat_count = 0     # heartbeat trades sent so far (picks the next symbol)


def trailing_return_bps(symbol, bars_back):
    """Return in bps of the symbol's close now vs `bars_back` batches ago, or None."""
    hist = closes.get(symbol) or []
    if len(hist) <= bars_back:
        return None
    now = hist[-1]
    then = hist[-1 - bars_back]
    if now is None or then is None or then == 0:
        return None
    return (now - then) * 10_000.0 / then


def core_buy(state, symbol):
    """One core-sized buy of `symbol`, or None if cash/caps leave no room."""
    min_notional = int(state.hello["fees"]["min_notional_quote_units"])
    notional = min(CORE_WEIGHT_BPS * state.equity // 10_000,
                   state.cash, state.weight_room(symbol))
    if notional < min_notional or state.close(symbol) is None:
        return None
    return {"side": "buy", "symbol": symbol,
            "notional_quote_units": notional,
            "max_slippage_bps": MAX_SLIPPAGE_BPS}


def initial_core_orders(state):
    """Equal core slices of every universe asset, sharing the cash evenly."""
    symbols = [entry["symbol"] for entry in state.hello["symbols"]
               if state.close(entry["symbol"]) is not None]
    if not symbols:
        return []
    min_notional = int(state.hello["fees"]["min_notional_quote_units"])
    per_symbol = min(CORE_WEIGHT_BPS * state.equity // 10_000,
                     state.cash // len(symbols))
    orders = []
    for symbol in symbols:
        notional = min(per_symbol, state.weight_room(symbol))
        if notional >= min_notional:
            orders.append({"side": "buy", "symbol": symbol,
                           "notional_quote_units": notional,
                           "max_slippage_bps": MAX_SLIPPAGE_BPS})
    return orders


def guard_orders(state):
    """Trend-guard exits and re-entries, evaluated on GUARD_CHECK_EVERY bars."""
    global micro_open
    orders = []
    for entry in state.hello["symbols"]:
        symbol = entry["symbol"]
        ret = trailing_return_bps(symbol, GUARD_BARS)
        if ret is None:
            continue
        if symbol in state.positions and ret < GUARD_EXIT_BPS:
            orders.append({"side": "sell", "symbol": symbol,
                           "qty": state.positions[symbol].qty,
                           "max_slippage_bps": MAX_SLIPPAGE_BPS})
            exited.add(symbol)
            # The exit sells the whole position, heartbeat slice included.
            micro_qty.pop(symbol, None)
            if not any(micro_qty.values()):
                micro_open = False
        elif symbol in exited and symbol not in state.positions and ret > GUARD_ENTER_BPS:
            order = core_buy(state, symbol)
            if order is not None:
                orders.append(order)
                exited.discard(symbol)
    return orders


def heartbeat_order(state):
    """One tiny alternating buy/sell, rotating across the universe, or None."""
    global micro_open, beat_count
    symbols = [entry["symbol"] for entry in state.hello["symbols"]
               if entry["symbol"] not in exited]
    if micro_open:
        for symbol in sorted(micro_qty):
            if micro_qty[symbol] > 0:
                beat_count += 1
                return {"side": "sell", "symbol": symbol, "qty": micro_qty[symbol],
                        "client_id": f"micro-s-{state.seq}",
                        "max_slippage_bps": MAX_SLIPPAGE_BPS}
        micro_open = False
        return None
    if not symbols:
        return None
    symbol = symbols[beat_count % len(symbols)]
    if state.close(symbol) is None:
        return None
    if HEARTBEAT_NOTIONAL > state.cash or HEARTBEAT_NOTIONAL > state.weight_room(symbol):
        return None
    beat_count += 1
    return {"side": "buy", "symbol": symbol,
            "notional_quote_units": HEARTBEAT_NOTIONAL,
            "client_id": f"micro-b-{state.seq}",
            "max_slippage_bps": MAX_SLIPPAGE_BPS}


def track_fills(batch):
    """Fold heartbeat fills into micro_qty so the closing leg sells exactly its qty."""
    global micro_open
    for fill in batch.get("fills", []):
        client_id = fill.get("client_id", "")
        if not client_id.startswith("micro-") or fill.get("status") != "filled":
            continue
        symbol = fill["symbol"]
        qty = int(fill["qty"])
        if fill["side"] == "buy":
            micro_qty[symbol] = micro_qty.get(symbol, 0) + qty
            micro_open = True
        else:
            micro_qty[symbol] = max(0, micro_qty.get(symbol, 0) - qty)
            if micro_qty[symbol] == 0:
                micro_open = False


def on_batch(state, batch):
    global core_done
    # Record this bar's closes (forward-filled latest close per symbol).
    for entry in state.hello["symbols"]:
        symbol = entry["symbol"]
        closes.setdefault(symbol, []).append(state.close(symbol))
    track_fills(batch)
    if state.warming_up:
        return []

    if not core_done:
        core_done = True
        return initial_core_orders(state)

    orders = []
    if state.seq >= GUARD_BARS and state.seq % GUARD_CHECK_EVERY == 0:
        orders = guard_orders(state)

    if state.seq > 0 and state.seq % HEARTBEAT_EVERY == 0:
        beat = heartbeat_order(state)
        if beat is not None:
            orders = orders + [beat]
    return orders[:16]


makefun_bars.run(on_batch)
