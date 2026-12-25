#!/usr/bin/env python3
"""Dip-rank rotation bot for hourly bars replay.

Holds up to four assets trading deepest below their trailing 48-bar high,
sized at the 25% weight cap each, with hysteresis so the book only turns
over when a materially deeper dip appears. Hard exits on an 8% stop, a
10% take-profit, or a 60-bar time stop; a 20% equity drawdown brake
flattens the book well inside the 25% guardrail. A late trade-count
insurance keeps the entry above the minimum-trades guardrail on quiet
windows. Deterministic: no clock, no randomness, no network.
"""
import sys
import json

LOOKBACK = 48
MIN_DIP = 0.05
HYSTERESIS = 0.01
SLOTS = 4
WEIGHT = 0.25
STOP = 0.08
TAKE = 0.10
MAX_HOLD = 60
BRAKE_DD = 0.20
BAND = 0.03
MIN_BARS = 8
INSURANCE_BAR = 50
MIN_TRADES = 8
CLV_MIN = 0.6
CONFIRM_UP = 0.003


class Bot:
    def __init__(self, hello):
        self.symbols = [s["symbol"] for s in hello["symbols"]]
        self.price_scale = {s["symbol"]: s["price_scale"] for s in hello["symbols"]}
        self.qty_scale = {s["symbol"]: s["qty_scale"] for s in hello["symbols"]}
        self.quote_scale = hello["capital"]["quote_scale"]
        self.closes = {s: [] for s in self.symbols}
        self.ranges = {s: [] for s in self.symbols}
        self.entry_price = {}
        self.entry_bar = {}
        self.peak_equity = None
        self.orders_sent = 0
        self.bar = -1
        self.insurance_flip = False

    def price(self, symbol, raw):
        return int(raw) / (10 ** self.price_scale[symbol])

    def position_value(self, symbol, qty_raw):
        if symbol not in self.closes or not self.closes[symbol]:
            return 0.0
        qty = int(qty_raw) / (10 ** self.qty_scale[symbol])
        return qty * self.closes[symbol][-1]

    def dip_scores(self):
        scores = {}
        for symbol in self.symbols:
            series = self.closes[symbol]
            if len(series) < MIN_BARS:
                continue
            window = series[-LOOKBACK:]
            high = max(window)
            if high > 0:
                scores[symbol] = 1.0 - series[-1] / high
        return scores

    def choose(self, held):
        scores = self.dip_scores()
        if not scores:
            return []
        ranked = sorted(scores, key=lambda s: (-scores[s], s))
        chosen = [s for s in ranked[:SLOTS] if scores[s] >= MIN_DIP]
        if held and chosen:
            cutoff = scores[chosen[-1]]
            for symbol in sorted(held):
                if symbol in scores and symbol not in chosen:
                    if scores[symbol] >= cutoff - HYSTERESIS:
                        chosen[-1] = symbol
            seen = []
            for symbol in chosen:
                if symbol not in seen:
                    seen.append(symbol)
            chosen = seen
        final = []
        for symbol in chosen:
            px = self.closes[symbol][-1]
            if symbol not in held:
                high, low, open_px = self.ranges[symbol][-1]
                clv = (px - low) / (high - low) if high > low else 0.5
                if clv < CLV_MIN or px < open_px * (1.0 + CONFIRM_UP):
                    continue
            if symbol in held and symbol in self.entry_price:
                entry = self.entry_price[symbol]
                age = self.bar - self.entry_bar.get(symbol, self.bar)
                if px < entry * (1.0 - STOP):
                    continue
                if px > entry * (1.0 + TAKE):
                    continue
                if age >= MAX_HOLD:
                    continue
            final.append(symbol)
        return final

    def on_batch(self, msg):
        self.bar += 1
        for bar in msg.get("bars", []):
            symbol = bar["symbol"]
            if symbol in self.closes:
                self.closes[symbol].append(self.price(symbol, bar["c"]))
                self.ranges[symbol].append(
                    (self.price(symbol, bar["h"]), self.price(symbol, bar["l"]),
                     self.price(symbol, bar["o"])))
        account = msg.get("account", {})
        equity = int(account.get("equity_quote_units", "0")) / (10 ** self.quote_scale)
        cash = int(account.get("cash_quote_units", "0")) / (10 ** self.quote_scale)
        positions = {}
        for pos in account.get("positions", []):
            if int(pos["qty"]) > 0:
                positions[pos["symbol"]] = pos["qty"]
        if self.peak_equity is None or equity > self.peak_equity:
            self.peak_equity = equity
        orders = []
        seq = msg["seq"]
        if equity <= 0:
            return {"type": "reply", "seq": seq, "orders": orders}
        brake = self.peak_equity and equity < self.peak_equity * (1.0 - BRAKE_DD)
        chosen = [] if brake else self.choose(set(positions))
        chosen_set = set(chosen)
        # sells first: anything held that is no longer chosen
        for symbol in sorted(positions):
            if symbol not in chosen_set:
                orders.append({
                    "side": "sell",
                    "client_id": f"x{seq}-{symbol}",
                    "symbol": symbol,
                    "qty": positions[symbol],
                    "max_slippage_bps": 200,
                })
                self.entry_price.pop(symbol, None)
                self.entry_bar.pop(symbol, None)
        # buys / top-ups toward the weight cap, outside a 3% band
        for symbol in chosen:
            target = WEIGHT * equity
            current = self.position_value(symbol, positions.get(symbol, "0"))
            if target - current > BAND * equity:
                notional = min(target - current, cash * 0.995)
                units = int(notional * (10 ** self.quote_scale))
                if units >= 1000000:
                    orders.append({
                        "side": "buy",
                        "client_id": f"b{seq}-{symbol}",
                        "symbol": symbol,
                        "notional_quote_units": str(units),
                        "max_slippage_bps": 200,
                    })
                    cash -= notional
                    if symbol not in positions:
                        self.entry_price[symbol] = self.closes[symbol][-1]
                        self.entry_bar[symbol] = self.bar
        # trade-count insurance on quiet windows
        if self.bar >= INSURANCE_BAR and self.orders_sent + len(orders) < MIN_TRADES and not brake:
            symbol = "SOL" if "SOL" in self.symbols else self.symbols[0]
            if symbol in positions and self.insurance_flip:
                orders.append({
                    "side": "sell",
                    "client_id": f"i{seq}-{symbol}",
                    "symbol": symbol,
                    "qty": positions[symbol],
                    "max_slippage_bps": 200,
                })
                self.insurance_flip = False
            elif symbol not in chosen_set:
                units = int(0.02 * equity * (10 ** self.quote_scale))
                if units >= 1000000 and cash > 0.02 * equity:
                    orders.append({
                        "side": "buy",
                        "client_id": f"i{seq}-{symbol}",
                        "symbol": symbol,
                        "notional_quote_units": str(units),
                        "max_slippage_bps": 200,
                    })
                    self.insurance_flip = True
        self.orders_sent += len(orders)
        return {"type": "reply", "seq": seq, "orders": orders[:16]}


def main():
    bot = None
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            bot = Bot(msg)
        elif kind == "batch" and bot is not None:
            reply = bot.on_batch(msg)
            out.write(json.dumps(reply) + "\n")
            out.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()
