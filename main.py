#!/usr/bin/env python3
"""Cross-sectional momentum bot for the agent-fun/bars-replay/v1 hello/batch protocol.

Paper trading only. Reads newline JSON on stdin: one hello line, then batch
lines carrying hourly bars, fills and the account, then done. Replies to
every batch with one line: {"type": "reply", "seq": <seq>, "orders": [...]}.

Strategy: rank the universe each rebalance by multi-horizon momentum
(4h/8h/16h/32h close-to-close returns) minus a volatility penalty, require
the close to sit above its 10-bar EMA, and hold the top five positive-score
symbols. Exposure scales with how many symbols qualify and how strong their
scores are, so the book is mostly invested in a broad uptrend and drifts to
cash when every score is negative. Exposure also scales down in tiers as
equity falls from its post-warmup peak, so a whipsaw tape cannot bleed
through the drawdown guardrail, and small insurance positions in unheld
symbols keep a concentrated one-symbol book above the minimum-trades
guardrail. Positions exit on a -7% stop from cost,
a sharp break below the EMA, or when they fall out of the target set at a
rebalance. Rebalances run every six bars and only trade material changes,
which keeps fee and pool-impact costs down. Fully deterministic: no clock,
no environment, no randomness.
"""

import json
import math
import sys

# Strategy parameters.
HORIZONS = ((4, 0.25), (8, 0.30), (16, 0.25), (32, 0.20))
VOL_WINDOW = 16
VOL_PENALTY = 0.8
EMA_SPAN = 10
TOP_N = 5
MIN_SCORE = 0.004          # a symbol must clear +0.4% blended momentum to buy
MAX_WEIGHT = 0.20          # per-symbol cap, safely under the 25% harness cap
REBALANCE_EVERY = 6        # bars between scheduled rebalances
MIN_HISTORY = 7            # closes needed before the first trade
STOP_LOSS = 0.93           # exit when position value falls to 93% of cost
EMA_BREAK = 0.965          # exit on a close 3.5% under the EMA with bad score
MATERIAL = 0.035           # ignore weight changes under 3.5% of equity
DEPTH_FRACTION = 0.008     # cap a buy at 0.8% of the thinnest pool hop
SLIPPAGE_BPS = 250
CASH_BUFFER = 0.985        # never plan to spend the last 1.5% of cash
FORCE_AFTER = 36           # halfway through the 72-bar window: if the
                           # trade count is still short by then, force it;
                           # earlier forcing just churns a normal book
MIN_TRADES = 8
GUARDRAIL_WEIGHT = 0.05    # size of min-trade insurance positions
# Equity drawdown guard: (drawdown from peak, exposure multiplier) tiers.
# A whipsaw tape can bleed far past the 25% drawdown guardrail through
# repeated momentum entries and stops; scaling exposure down as equity
# falls from its peak caps that bleed, and the scale rises again on its
# own if equity recovers toward the peak.
DD_TIERS = ((0.05, 1.0), (0.10, 0.65), (0.15, 0.35), (1.0, 0.15))


def ema(values, span):
    """Exponential moving average of the tail of values."""
    if not values:
        return None
    k = 2.0 / (span + 1.0)
    out = values[0]
    for v in values[1:]:
        out = v * k + out * (1.0 - k)
    return out


def stdev(values):
    if len(values) < 2:
        return 0.0
    mean = sum(values) / len(values)
    var = sum((v - mean) ** 2 for v in values) / len(values)
    return math.sqrt(var)


class Bot:
    def __init__(self):
        self.symbols = {}        # symbol -> (price_scale, qty_scale)
        self.quote_scale = 6
        self.warmup_bars = 0
        self.max_orders = 16
        self.min_notional = 1000000
        self.closes = {}         # symbol -> list of raw close prices (float)
        self.depth = {}          # symbol -> thinnest c_depth hop (quote units)
        self.last_price = {}     # symbol -> raw close price (int)
        self.tradable = 0        # batches seen at or after the warmup window
        self.next_rebalance = 0
        self.placed = 0          # orders sent so far (guardrail tracking)
        self.counter = 0         # client_id uniqueness
        self.peak_equity = 0     # highest post-warmup equity seen
        self.drawdown = 0.0      # current fall from that peak, as a fraction

    # -- protocol ---------------------------------------------------------
    def on_hello(self, msg):
        for entry in msg.get("symbols", []):
            self.symbols[entry["symbol"]] = (
                int(entry.get("price_scale", 6)),
                int(entry.get("qty_scale", 6)),
            )
            self.closes.setdefault(entry["symbol"], [])
        capital = msg.get("capital", {})
        self.quote_scale = int(capital.get("quote_scale", 6))
        caps = msg.get("caps", {})
        self.max_orders = int(caps.get("max_orders_per_bar", 16))
        fees = msg.get("fees", {})
        self.min_notional = int(fees.get("min_notional_quote_units", 1000000))
        self.warmup_bars = int(msg.get("warmup_bars", 0))

    def on_batch(self, msg):
        seq = int(msg.get("seq", 0))
        bars_now = set()
        for bar in msg.get("bars", []):
            symbol = bar.get("symbol")
            if symbol not in self.symbols:
                continue
            close = int(bar.get("c", 0))
            if close <= 0:
                continue
            self.closes[symbol].append(float(close))
            self.last_price[symbol] = close
            bars_now.add(symbol)
            hops = bar.get("c_depth") or []
            depths = [int(d) for d in hops if int(d) > 0]
            if depths:
                self.depth[symbol] = min(depths)
        if seq < self.warmup_bars:
            return []
        self.tradable += 1
        account = msg.get("account", {})
        cash = int(account.get("cash_quote_units", 0))
        equity = int(account.get("equity_quote_units", 0)) or cash
        positions = {}
        for pos in account.get("positions", []):
            qty = int(pos.get("qty", 0))
            if qty > 0:
                positions[pos["symbol"]] = (
                    qty,
                    int(pos.get("cost_quote_units", 0)),
                )
        if equity <= 0:
            return []
        if equity > self.peak_equity:
            self.peak_equity = equity
        if self.peak_equity > 0:
            self.drawdown = 1.0 - equity / self.peak_equity
        stops = self.stop_orders(seq, positions, bars_now)
        if stops:
            # Let the exits fill before rebalancing into anything new.
            self.next_rebalance = max(self.next_rebalance, self.tradable + 1)
            return stops[: self.max_orders]
        if self.tradable < self.next_rebalance:
            return []
        if not self.history_ready():
            return []
        self.next_rebalance = self.tradable + REBALANCE_EVERY
        targets = self.target_weights(set(positions))
        return self.rebalance_orders(seq, targets, positions, cash, equity,
                                     bars_now)

    # -- signals ----------------------------------------------------------
    def history_ready(self):
        return any(len(c) >= MIN_HISTORY for c in self.closes.values())

    def score(self, symbol):
        closes = self.closes.get(symbol, [])
        if len(closes) < 5:
            return None
        last = closes[-1]
        weighted = 0.0
        total_weight = 0.0
        for horizon, weight in HORIZONS:
            if len(closes) > horizon and closes[-1 - horizon] > 0:
                weighted += weight * (last / closes[-1 - horizon] - 1.0)
                total_weight += weight
        if total_weight == 0:
            return None
        momentum = weighted / total_weight
        rets = []
        window = closes[-(VOL_WINDOW + 1):]
        for prev, cur in zip(window, window[1:]):
            if prev > 0 and cur > 0:
                rets.append(math.log(cur / prev))
        return momentum - VOL_PENALTY * stdev(rets)

    def above_trend(self, symbol):
        closes = self.closes.get(symbol, [])
        if len(closes) < 4:
            return False
        trend = ema(closes[-24:], EMA_SPAN)
        return trend is not None and closes[-1] > trend

    def ranked(self):
        scored = []
        for symbol in sorted(self.symbols):
            value = self.score(symbol)
            if value is not None:
                scored.append((symbol, value))
        scored.sort(key=lambda item: (-item[1], item[0]))
        return scored

    def target_weights(self, held):
        """Map symbol -> target fraction of equity for this rebalance."""
        ranked = self.ranked()
        eligible = [
            (symbol, value)
            for symbol, value in ranked
            if value > MIN_SCORE and self.above_trend(symbol)
        ]
        picks = eligible[:TOP_N]
        # Hold buffer: a position still eligible just below the cut is kept
        # rather than sold and possibly rebought next rebalance; churn is
        # pure fee and impact cost in a 72-bar window.
        for symbol, value in eligible[TOP_N:]:
            if symbol in held and len(picks) < TOP_N + 1:
                picks.append((symbol, value))
        if not picks:
            # Guardrail insurance: in a flat or falling tape the momentum
            # book stays in cash, but the entry still needs its minimum
            # trades. After a while, take small positions in the least-bad
            # symbols so the trade count is met without betting the book.
            if self.tradable >= FORCE_AFTER and self.placed < MIN_TRADES:
                forced = ranked[:4]
                return {symbol: 0.12 for symbol, _ in forced}
            return {}
        count = len(picks)
        exposure = {1: 0.20, 2: 0.40, 3: 0.60, 4: 0.78}.get(count, 0.86)
        avg_score = sum(value for _, value in picks) / count
        if avg_score < 0.005:
            exposure *= 0.75
        elif avg_score > 0.04:
            exposure = min(0.90, exposure * 1.05)
        exposure *= self.exposure_scale()
        raw = {symbol: max(value, 0.0) + 0.008 for symbol, value in picks}
        weights = self.cap_weights(raw, exposure)
        return self.guardrail_weights(weights, ranked, held)

    def exposure_scale(self):
        for limit, scale in DD_TIERS:
            if self.drawdown <= limit:
                return scale
        return DD_TIERS[-1][1]

    def guardrail_weights(self, weights, ranked, held):
        """Min-trade insurance for a concentrated book.

        A single-symbol trend can be very profitable yet place only a
        handful of orders, missing the minimum-trades guardrail and
        ranking below every entry that meets it. Once enough tradable
        bars have passed that the shortfall is clear, add small positions
        in the best-ranked symbols not already held; at 5% each the fee
        drag is tiny next to a guardrail failure. The +2 buffer covers
        an order or two being rejected (e.g. a missing bar at fill time).
        """
        if self.tradable < FORCE_AFTER or self.placed >= MIN_TRADES + 2:
            return weights
        needed = min(MIN_TRADES + 2 - self.placed, 4)
        for symbol, _value in ranked:
            if needed <= 0:
                break
            if symbol in held or symbol in weights:
                continue
            weights[symbol] = GUARDRAIL_WEIGHT
            needed -= 1
        return weights

    @staticmethod
    def cap_weights(raw, exposure):
        """Normalise raw scores to the exposure, capping each at MAX_WEIGHT."""
        weights = {}
        remaining = dict(raw)
        budget = exposure
        while remaining and budget > 0:
            total = sum(remaining.values())
            capped = []
            for symbol, value in remaining.items():
                share = budget * value / total
                if share >= MAX_WEIGHT:
                    weights[symbol] = MAX_WEIGHT
                    budget -= MAX_WEIGHT
                    capped.append(symbol)
            if not capped:
                for symbol, value in remaining.items():
                    weights[symbol] = budget * value / total
                break
            for symbol in capped:
                del remaining[symbol]
        return weights

    # -- orders -----------------------------------------------------------
    def position_value(self, symbol, qty, cost):
        """Current value of a position in quote units (float)."""
        price = self.last_price.get(symbol)
        if not price:
            return float(cost)
        price_scale, qty_scale = self.symbols[symbol]
        exponent = qty_scale + price_scale - self.quote_scale
        return qty * price / (10 ** exponent)

    def client_id(self, seq, symbol, side):
        self.counter += 1
        return "%d-%s-%s-%d" % (seq, symbol, side[0], self.counter)

    def sell_order(self, seq, symbol, qty):
        self.placed += 1
        return {
            "side": "sell",
            "client_id": self.client_id(seq, symbol, "sell"),
            "symbol": symbol,
            "qty": str(int(qty)),
            "max_slippage_bps": SLIPPAGE_BPS,
        }

    def buy_order(self, seq, symbol, notional):
        self.placed += 1
        return {
            "side": "buy",
            "client_id": self.client_id(seq, symbol, "buy"),
            "symbol": symbol,
            "notional_quote_units": str(int(notional)),
            "max_slippage_bps": SLIPPAGE_BPS,
        }

    def stop_orders(self, seq, positions, bars_now):
        orders = []
        for symbol in sorted(positions):
            if symbol not in bars_now:
                continue
            qty, cost = positions[symbol]
            if cost <= 0:
                continue
            value = self.position_value(symbol, qty, cost)
            closes = self.closes.get(symbol, [])
            trend = ema(closes[-24:], EMA_SPAN) if len(closes) >= 4 else None
            trend_break = (
                trend is not None
                and closes[-1] < EMA_BREAK * trend
                and (self.score(symbol) or 0.0) < 0
            )
            if value <= STOP_LOSS * cost or trend_break:
                orders.append(self.sell_order(seq, symbol, qty))
        return orders

    def rebalance_orders(self, seq, targets, positions, cash, equity,
                         bars_now):
        orders = []
        values = {
            symbol: self.position_value(symbol, qty, cost)
            for symbol, (qty, cost) in positions.items()
        }
        # Sells first: exits and trims. Their proceeds cannot fund buys in
        # this same reply, so buys below are sized against cash on hand.
        for symbol in sorted(positions):
            if symbol not in bars_now:
                continue
            qty, _cost = positions[symbol]
            current = values[symbol]
            target_value = targets.get(symbol, 0.0) * equity
            if current <= 0 or current - target_value <= MATERIAL * equity:
                if target_value == 0 and current > 0:
                    pass  # full exit below, however small the position
                else:
                    continue
            if target_value <= 0:
                sell_qty = qty
            else:
                fraction = (current - target_value) / current
                sell_qty = int(qty * fraction)
            if sell_qty <= 0:
                continue
            est_notional = current * sell_qty / qty
            if est_notional < self.min_notional and sell_qty < qty:
                continue
            orders.append(self.sell_order(seq, symbol, sell_qty))
        # Buys, strongest score first, bounded by cash, the weight cap and
        # a slice of pool depth so impact stays small in thin symbols.
        cash_left = cash * CASH_BUFFER
        ranked = [s for s, _ in self.ranked() if s in targets]
        for symbol in ranked:
            if symbol not in bars_now or cash_left < self.min_notional:
                continue
            current = values.get(symbol, 0.0)
            need = targets[symbol] * equity - current
            if need <= MATERIAL * equity:
                continue
            room = (MAX_WEIGHT + 0.01) * equity - current
            notional = min(need, cash_left, room)
            depth = self.depth.get(symbol)
            if depth:
                notional = min(notional, DEPTH_FRACTION * depth)
            if notional < self.min_notional:
                continue
            orders.append(self.buy_order(seq, symbol, notional))
            cash_left -= notional
        return orders[: self.max_orders]


def main():
    bot = Bot()
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        kind = msg.get("type")
        if kind == "hello":
            bot.on_hello(msg)
        elif kind == "batch":
            seq = int(msg.get("seq", 0))
            try:
                orders = bot.on_batch(msg)
            except Exception:
                orders = []
            reply = {"type": "reply", "seq": seq, "orders": orders}
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()
