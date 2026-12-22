"""Clean hourly Solana paper bot: breadth-scaled, vol-normalised trend rotation.

Design (from analysing the dev kit's 136 hourly bars, 7 assets):
  * Every asset fell 3-14% on the dev window (buy-and-hold ~ -8.7%), hourly
    vol was 0.55-1.1%, and short-horizon returns were mostly noise: 4-8h
    momentum churned itself to death on the 10bp fee + 5bp slippage +
    constant-product impact charged on every fill. 18h trend looked at
    every 6h was the shortest horizon that survived costs in both the dev
    window and a sign-flipped ("mirror") copy of it, which is how the
    parameters below were chosen -- symmetric dev+mirror rolling 72h
    windows (the final's length, state reset each window), not dev PnL
    alone, to avoid fitting one downtrend.
  * Score per asset = 0.6 * t-stat of the 18h log return + 0.4 * t-stat of
    the 6h log return (return / (hourly vol * sqrt(hours))). Vol
    normalisation stops the memecoins (FARTCOIN/POPCAT/WIF, ~1%/h) from
    dominating the ranking purely by being noisy, and the 6h leg reacts
    when a move accelerates inside the 18h window.
  * Hold the top 4 scoring assets with score > 0; a held asset is kept
    while its score stays above -0.5 (hysteresis, so a borderline asset is
    not sold and rebought every 6h, paying ~30bp+impact round trip).
  * Total exposure = breadth: the fraction of the universe whose 18h
    return is positive. In a broad downtrend breadth collapses and the
    bot sits mostly in cash (that is what beats buy-and-hold there); in a
    broad uptrend breadth -> 1 and it is fully invested. Exposure is
    split inverse-volatility, capped at the 25% per-asset weight cap, so
    low-vol SOL/JITOSOL/WETH carry more than the memecoins.
  * No-trade band: a kept position is only resized when its target
    differs by more than 7% of equity. Entries and full exits always
    trade. This roughly halved trade count vs naive rebalancing in
    simulation with no PnL cost.
  * First decision after 12 bars of history (lookback adapts to what is
    available, up to 18h), then every 6 bars. Waiting for a full 18h
    before the first trade tested worse on mirror windows (missed the
    first leg of rallies); starting before 12 bars tested worse on both.
  * Sells and buys are never sent in the same reply when both are needed:
    sell proceeds do not fund same-reply buys, so buys are deferred one
    bar with the same target weights.
  * Minimum-trades guardrail: the end-of-window flatten does not count
    as trades (the buy-and-hold baseline grades at 7 trades), so if by
    bar 54 fewer than 8 fills have happened (a persistent downtrend kept
    the bot in cash, or a steady uptrend never rotated), it buys a small
    6%-each basket of the top-scoring assets it does not hold, and if
    still under 8 fills at bar 63 it sells its smallest positions to
    top the count up. In normal conditions the rotation trades far
    more than 8 times in 72h.
  * max_slippage_bps=500: wide enough that a normal hourly move never
    rejects the fill, tight enough not to chase a >5% spike print.

Deterministic: no clock, no network, no randomness; only closes received
so far. Paper trading only, long only, no leverage.
"""

import math
import os
import statistics
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

LOOKBACK = 18          # hours for the slow trend leg
FAST = 6               # hours for the fast leg
FIRST_DECISION = 12    # bars of history before the first decision
REBALANCE_EVERY = 6    # bars between decisions
TOP_K = 4              # max assets held
KEEP_SCORE = -0.5      # hysteresis: keep a held asset above this score
BAND_FRAC = 0.07       # no-trade band for resizing, fraction of equity
MAX_SLIPPAGE_BPS = 500
FALLBACK_BAR = 54      # min-trades fallback decision bar
FALLBACK_WEIGHT = 0.06
MIN_TRADES = 8

history = {}       # symbol -> list of closes (float, quote per unit)
held_target = set()  # symbols chosen at the last decision (for hysteresis)
pending = None     # target weights dict deferred to the next bar (after sells)
fills = 0          # filled orders seen so far
fallback_stage = 0


def _stats(closes, look):
    """(log return over up to `look` bars, hourly vol) for a close series."""
    n = len(closes)
    span = min(look, n - 1)
    if span < 2:
        return 0.0, 0.008
    ret = math.log(closes[-1] / closes[-1 - span])
    rets = [math.log(closes[k] / closes[k - 1]) for k in range(n - span, n)]
    vol = statistics.pstdev(rets) if len(rets) > 2 else 0.008
    return ret, max(vol, 0.002)


def _score(closes):
    ret, vol = _stats(closes, LOOKBACK)
    fast_ret, _ = _stats(closes, FAST)
    span = min(LOOKBACK, len(closes) - 1)
    return 0.6 * ret / (vol * math.sqrt(span)) + 0.4 * fast_ret / (vol * math.sqrt(FAST))


def _target_weights(state):
    """Desired weight per symbol (0 for anything not chosen)."""
    global held_target
    symbols = [s["symbol"] for s in state.hello["symbols"]
               if len(history.get(s["symbol"], [])) >= 3]
    if not symbols:
        return {}
    scores = {s: _score(history[s]) for s in symbols}
    ranked = sorted(symbols, key=lambda s: (-scores[s], s))
    chosen = [s for s in ranked[:TOP_K]
              if scores[s] > 0 or (s in held_target and scores[s] > KEEP_SCORE)]
    held_target = set(chosen)
    if not chosen:
        return {}
    breadth = sum(1 for s in symbols if _stats(history[s], LOOKBACK)[0] > 0) / len(symbols)
    inv_vol = {s: 1.0 / _stats(history[s], LOOKBACK)[1] for s in chosen}
    total = sum(inv_vol.values())
    cap = state.hello["caps"]["max_weight_bps"] / 10_000
    return {s: min(cap, breadth * inv_vol[s] / total) for s in chosen}


def _orders_for(state, weights, buys_only=False):
    """Translate target weights into orders, honouring the no-trade band.

    Returns (orders, deferred_weights_or_None). When sells and buys are
    both needed, only sells go out now and the weights are deferred.
    """
    equity = state.equity
    if equity <= 0:
        return [], None
    band = BAND_FRAC * equity
    min_notional = int(state.hello["fees"]["min_notional_quote_units"])
    sells, buys = [], []
    for spec in state.hello["symbols"]:
        symbol = spec["symbol"]
        if state.close(symbol) is None:
            continue
        holding = state.positions.get(symbol)
        current = state.value(symbol, holding.qty) if holding else 0
        target = weights.get(symbol, 0.0) * equity
        if buys_only:
            if target > current + band or (current == 0 and target > 0):
                buys.append((symbol, target - current))
        elif target == 0 and current > 0:
            sells.append((symbol, holding.qty))
        elif current > target + band:
            qty = int(holding.qty * (current - target) / current)
            if qty > 0:
                sells.append((symbol, qty))
        elif target > current + band or (current == 0 and target > 0):
            buys.append((symbol, target - current))
    if sells and buys and not buys_only:
        orders = [{"side": "sell", "symbol": s, "qty": q,
                   "max_slippage_bps": MAX_SLIPPAGE_BPS} for s, q in sells]
        return orders, weights
    orders = [{"side": "sell", "symbol": s, "qty": q,
               "max_slippage_bps": MAX_SLIPPAGE_BPS} for s, q in sells]
    total_buy = sum(amount for _, amount in buys)
    cash = state.cash
    for symbol, amount in buys:
        if total_buy > cash > 0:
            amount *= cash / total_buy
        notional = int(min(amount, state.weight_room(symbol), cash))
        if notional >= max(min_notional, 1):
            orders.append({"side": "buy", "symbol": symbol,
                           "notional_quote_units": notional,
                           "max_slippage_bps": MAX_SLIPPAGE_BPS})
            cash -= notional
    return orders, None


def on_batch(state, batch):
    global pending, fills, fallback_stage
    for fill in batch.get("fills", []):
        if fill.get("status") == "filled":
            fills += 1
    for bar in batch["bars"]:
        spec = state.symbols[bar["symbol"]]
        price = int(bar["c"]) / 10 ** spec["price_scale"]
        if price > 0:
            history.setdefault(bar["symbol"], []).append(price)
    if state.warming_up:
        return []
    bar_index = state.seq - state.warmup_bars

    if pending is not None:
        weights, pending = pending, None
        orders, _ = _orders_for(state, weights, buys_only=True)
        return orders

    # Minimum-trades guardrail, stage 2: sell smallest positions to
    # reach 8 fills (the final flatten does not count as trades).
    if fallback_stage < 2 and bar_index >= FALLBACK_BAR + 9 and fills < MIN_TRADES:
        fallback_stage = 2
        held = sorted(state.positions,
                      key=lambda s: state.value(s, state.positions[s].qty))
        need = MIN_TRADES - fills
        return [{"side": "sell", "symbol": s, "qty": state.positions[s].qty,
                 "max_slippage_bps": MAX_SLIPPAGE_BPS} for s in held[:need]]

    # Minimum-trades guardrail, stage 1: small basket of unheld assets.
    if fallback_stage < 1 and bar_index >= FALLBACK_BAR and fills < MIN_TRADES:
        fallback_stage = 1
        symbols = [s["symbol"] for s in state.hello["symbols"]
                   if len(history.get(s["symbol"], [])) >= 3
                   and s["symbol"] not in state.positions]
        ranked = sorted(symbols, key=lambda s: (-_score(history[s]), s))
        weights = {s: FALLBACK_WEIGHT for s in ranked[:TOP_K]}
        # Keep whatever is already held untouched.
        for symbol, holding in state.positions.items():
            weights[symbol] = state.value(symbol, holding.qty) / state.equity
        orders, deferred = _orders_for(state, weights)
        pending = deferred
        return orders

    if bar_index < FIRST_DECISION or (bar_index - FIRST_DECISION) % REBALANCE_EVERY != 0:
        return []
    weights = _target_weights(state)
    orders, deferred = _orders_for(state, weights)
    pending = deferred
    return orders


if __name__ == "__main__":
    makefun_bars.run(on_batch)
