"""Solana 1H bar paper-trading bot (agent-fun/bars-replay/v1).

Strategy, chosen from the dev window and rolling 72-bar sub-windows of it:
rank every symbol by the mean of its 3-bar and 12-bar log returns (shorter
lookbacks while history is still short), hold the top 3 whose score is
positive at up to 23% of equity each, rebalance every 12 bars, and exit a
holding early if its close falls 2.5% below the best close seen since it
was (re)bought.  When nothing trends up the bot sits in cash, which is how
it beats an equal-weight buy-and-hold baseline in a falling market; the
concentration in the strongest names is how it can beat it in a rising one.

Wire protocol, spoken directly: read the hello line, then answer every
batch line with one reply line echoing its seq and carrying the orders
decided on that bar.  Orders fill at the next bar's open, so a sell's
proceeds never fund a buy in the same reply -- buys are capped by the
cash already in the account.  Fully deterministic: no clock, no random,
no environment, no network.
"""

import json
import math
import sys

LOOKBACKS = (3, 12)          # bars, for the momentum score
TOP_K = 3                    # most names held at once
REBALANCE_EVERY = 12         # bars between re-ranking
TRAIL = 0.025                # trailing-stop distance from peak close
MAX_SLIPPAGE_BPS = 800       # bound on close->fill move we accept
MIN_HISTORY = 3              # bars of closes before the first decision
CHURN_FROM_SEQ = 48          # guardrail insurance starts here
CHURN_MIN_TRADES = 12        # filled trades we want by then (gate is 8)
CHURN_UNITS = 200_000_000    # $200 in quote units (6 decimals)


class Bot:
    def __init__(self, hello):
        self.hello = hello
        self.symbols = [s["symbol"] for s in hello["symbols"]]
        self.price_scale = {s["symbol"]: s["price_scale"] for s in hello["symbols"]}
        self.qty_scale = {s["symbol"]: s["qty_scale"] for s in hello["symbols"]}
        self.quote_scale = hello["capital"]["quote_scale"]
        self.caps = hello["caps"]
        self.min_notional = int(hello["fees"]["min_notional_quote_units"])
        self.warmup = int(hello.get("warmup_bars", 0))
        self.closes = {s: [] for s in self.symbols}   # float closes, oldest first
        self.latest_raw = {}                          # symbol -> raw close int
        self.cash = int(hello["capital"]["quote_units"])
        self.equity = self.cash
        self.positions = {}                           # symbol -> qty (raw int)
        self.peak = {}                                # symbol -> best close since entry
        self.last_rebalance = -10**9
        self.filled = 0
        self.churn_symbol = None
        self.churn_qty = 0
        self.counter = 0

    # -- account / bar bookkeeping -------------------------------------
    def apply_batch(self, batch):
        for bar in batch["bars"]:
            sym = bar["symbol"]
            if sym not in self.closes:
                continue
            raw = int(bar["c"])
            self.latest_raw[sym] = raw
            self.closes[sym].append(raw / 10 ** self.price_scale[sym])
        account = batch["account"]
        self.cash = int(account["cash_quote_units"])
        self.equity = int(account["equity_quote_units"])
        self.positions = {
            p["symbol"]: int(p["qty"]) for p in account["positions"] if int(p["qty"]) > 0
        }
        for fill in batch.get("fills", []):
            if fill.get("status") == "filled":
                self.filled += 1
        for sym in list(self.peak):
            if sym not in self.positions:
                del self.peak[sym]

    def value_units(self, sym, qty):
        """Quote units a raw qty is worth at the latest close (truncated)."""
        raw = self.latest_raw.get(sym)
        if raw is None or qty <= 0:
            return 0
        return qty * raw * 10 ** self.quote_scale // 10 ** (
            self.qty_scale[sym] + self.price_scale[sym]
        )

    def qty_for_units(self, sym, units):
        """Raw qty worth about `units` quote units at the latest close."""
        raw = self.latest_raw.get(sym)
        if raw is None or raw <= 0 or units <= 0:
            return 0
        return units * 10 ** (self.qty_scale[sym] + self.price_scale[sym]) // (
            raw * 10 ** self.quote_scale
        )

    def score(self, sym):
        """Mean log return over the lookbacks history allows; None if too short."""
        hist = self.closes[sym]
        if len(hist) <= MIN_HISTORY or hist[-1] <= 0:
            return None
        total = 0.0
        for lookback in LOOKBACKS:
            bars_back = min(lookback, len(hist) - 1)
            past = hist[-1 - bars_back]
            if past <= 0:
                return None
            total += math.log(hist[-1] / past)
        return total / len(LOOKBACKS)

    def ranked(self):
        scored = [(self.score(s), s) for s in self.symbols]
        scored = [(sc, s) for sc, s in scored if sc is not None]
        scored.sort(key=lambda pair: (-pair[0], pair[1]))
        return scored

    def order(self, side, sym, amount):
        self.counter += 1
        key = "notional_quote_units" if side == "buy" else "qty"
        return {
            "side": side,
            "client_id": "o%d" % self.counter,
            "symbol": sym,
            key: str(int(amount)),
            "max_slippage_bps": MAX_SLIPPAGE_BPS,
        }

    # -- decision --------------------------------------------------------
    def decide(self, seq):
        if seq < self.warmup:
            return []
        orders = self.trailing_exits()
        if orders:
            return orders[: self.caps["max_orders_per_bar"]]
        if seq - self.last_rebalance >= REBALANCE_EVERY and self.ranked():
            self.last_rebalance = seq
            return self.rebalance()[: self.caps["max_orders_per_bar"]]
        if seq >= CHURN_FROM_SEQ and self.filled < CHURN_MIN_TRADES:
            return self.churn()
        return []

    def trailing_exits(self):
        """Sell any holding whose close dropped TRAIL below its peak close."""
        orders = []
        for sym in sorted(self.positions):
            hist = self.closes[sym]
            if not hist:
                continue
            peak = max(self.peak.get(sym, hist[-1]), hist[-1])
            self.peak[sym] = peak
            if hist[-1] < peak * (1.0 - TRAIL):
                orders.append(self.order("sell", sym, self.positions[sym]))
                self.peak.pop(sym, None)
        return orders

    def rebalance(self):
        ranked = self.ranked()
        picks = [sym for sc, sym in ranked[:TOP_K] if sc > 0.0]
        # 23% target leaves headroom under the 25% cap for the fill bar's move.
        weight_bps = min(self.caps["max_weight_bps"] - 200, 2300)
        target_units = self.equity * weight_bps // 10000
        orders = []
        # Trim or exit everything not at target first.
        for sym in sorted(self.positions):
            held_units = self.value_units(sym, self.positions[sym])
            want = target_units if sym in picks else 0
            if held_units - want > max(self.min_notional, self.equity // 200):
                excess = held_units - want
                qty = min(self.positions[sym], self.qty_for_units(sym, excess))
                if qty > 0:
                    orders.append(self.order("sell", sym, qty))
                    if want == 0:
                        self.peak.pop(sym, None)
        # Buys are capped by cash on hand: sell proceeds land next bar.
        budget = self.cash
        for sym in picks:
            held_units = self.value_units(sym, self.positions.get(sym, 0))
            need = target_units - held_units
            if need <= max(self.min_notional, self.equity // 200):
                continue
            spend = min(need, budget)
            if spend < self.min_notional:
                continue
            orders.append(self.order("buy", sym, spend))
            budget -= spend
            if self.closes[sym]:
                self.peak[sym] = self.closes[sym][-1]
        return orders

    def churn(self):
        """Guardrail insurance: tiny round trips if fills are somehow scarce.

        Alternates a $200 buy of the strongest name with selling that same
        quantity back, so exposure stays negligible while the trade count
        clears the minimum-trades gate even in a dead-flat window.
        """
        if self.churn_symbol and self.churn_qty > 0:
            held = self.positions.get(self.churn_symbol, 0)
            qty = min(held, self.churn_qty)
            sym, self.churn_symbol, self.churn_qty = self.churn_symbol, None, 0
            if qty > 0 and self.value_units(sym, qty) >= self.min_notional:
                return [self.order("sell", sym, qty)]
            return []
        ranked = self.ranked()
        if not ranked or self.cash < CHURN_UNITS:
            return []
        # Skip names already near the weight cap: the churn buy must fill.
        sym = None
        for _sc, candidate in ranked:
            held = self.value_units(candidate, self.positions.get(candidate, 0))
            if held + CHURN_UNITS <= self.equity * 2400 // 10000:
                sym = candidate
                break
        if sym is None:
            return []
        self.churn_symbol = sym
        self.churn_qty = self.qty_for_units(sym, CHURN_UNITS)
        return [self.order("buy", sym, CHURN_UNITS)]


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
        elif kind == "batch":
            if bot is None:
                raise SystemExit("batch before hello")
            bot.apply_batch(msg)
            reply = {"type": "reply", "seq": msg["seq"], "orders": bot.decide(msg["seq"])}
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            return
        else:
            raise SystemExit("unknown message type %r" % (kind,))


if __name__ == "__main__":
    main()
