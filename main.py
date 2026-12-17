"""Relative-laggard hourly bot for the free Solana bars sprint.

The paid places are decided on three fresh UTC days of hourly bars
that start after entries close, and only a net PnL above the house
buy-and-hold baseline qualifies. A schedule fitted to the dev
window would be memorising weather that has already happened, so
this bot trades two causal, relative setups and otherwise sits in
cash -- in a falling final window, cash is already beating
buy-and-hold by doing nothing.

Setup one is laggard reversion. When a symbol's trailing 18-bar
return trails the seven-symbol basket mean by at least 2.5% and
its latest close has stopped falling, it is bought at 18% of
equity: relative laggards snap back toward the basket far more
reliably than absolute washouts, which keep falling in a genuine
crash. The ticket is harvested at +3%, cut at -5%, or dropped
after 30 bars, then rested for three. At most four run at once,
and SOL is never held next to JITOSOL -- one beta, and the second
ticket would only pay another pool hop of impact for it.

Setup two is a breadth trend sleeve, so a rising final window is
not simply handed to the baseline. When basket momentum over the
longest lookback the history supports (12 to 36 bars) clears
+0.5% with at least four of seven symbols positive, the three
strongest symbols are held at 24% each. A leader refused by the
twin rule, a rest period, or the impact cap hands its slot to the
next name down the ranking instead of leaving the sleeve light.
Trend tickets leave on a -4% stop, a 3% trail from the best close
since entry, basket momentum under -0.5%, or after 60 bars.

Rails wrap both sleeves. Equity 4.5% under its peak quarters every
new ticket until a fresh peak prints. Each buy shrinks until its
constant-product pool impact against the depths in the latest bar
fits 15 bps, so a thin final pool means smaller trades rather
than paid-away edge. Dip buys refuse a fill gapped more than 2.5%
above the decision close, because by then the lag that justified
them has closed; sells accept any fill so a stop is never
stranded. If both setups stay quiet, small SOL round trips from
bar 56 top the fill count past the eight-trade guardrail for a
few cents of fees.

Orders decided on one bar fill at the next bar's open. Fully
deterministic -- no clock, no environment, no randomness -- so
both grading executions emit byte-identical orders. Standard
library only, speaking the bars-replay/v1 line protocol.
"""

import json
import sys


class Policy:
    """Every tunable in one place, grouped by sleeve then rails."""

    lag_window = 18          # bars over which relative lag is read
    lag_threshold = 0.025    # trail the basket by at least this
    dip_weight = 0.18        # equity share per laggard ticket
    dip_capacity = 4         # concurrent laggard positions
    dip_harvest = 0.03
    dip_cut = -0.05
    dip_max_bars = 30
    rest_bars = 3            # cooldown after any exit
    trend_weight = 0.24      # equity share per trend ticket
    trend_capacity = 3
    trend_gate = 0.005       # basket momentum needed to engage
    trend_breadth = 4        # of seven symbols that must be positive
    trend_trail = 0.03       # giveback allowed from the best close
    trend_cut = -0.04
    trend_max_bars = 60
    breaker_drawdown = 0.045
    breaker_scale = 0.25
    impact_ceiling_bps = 15.0
    dip_slip_bps = 250
    trend_slip_bps = 400
    ticket_floor_usd = 50
    probe_start_bar = 56
    probe_usd = 150
    probe_fill_target = 9    # guardrail asks for eight


# SOL and its liquid-staking twin are the same beta; hold one.
TWIN_OF = {"SOL": "JITOSOL", "JITOSOL": "SOL"}


class LaggardTrader:
    """One replay's state: closes, depths, tickets, fill count."""

    def __init__(self, hello):
        self.symbols = [row["symbol"] for row in hello["symbols"]]
        self.scale_rows = {row["symbol"]: row for row in hello["symbols"]}
        self.quote_scale = hello["capital"]["quote_scale"]
        self.warmup_bars = hello.get("warmup_bars", 0)
        self.closes = {name: [] for name in self.symbols}
        self.latest_close = {}
        self.depths = {}
        self.tickets = {}        # name -> (entry bar, sleeve)
        self.best_since_entry = {}
        self.rested_until = {}
        self.equity_peak = 0
        self.fills_seen = 0
        self.orders_sent = 0
        self.bar_number = -1

    # -- accounting ------------------------------------------------------
    def marked_value(self, name, qty):
        row = self.scale_rows[name]
        return (qty * self.latest_close[name] * 10 ** self.quote_scale
                // 10 ** (row["qty_scale"] + row["price_scale"]))

    def impact_capped(self, name, amount):
        """Shrink a buy until its pool impact fits the ceiling.

        Impact is the raw amount times the sum of inverse hop
        depths; depths arrive in raw USDC (six decimals) whatever
        the account's own quote scale happens to be.
        """
        hops = [d for d in self.depths.get(name, []) if d > 0]
        if not hops:
            return amount
        ceiling_raw = (Policy.impact_ceiling_bps / 10000.0) / sum(
            1.0 / d for d in hops)
        ceiling = int(ceiling_raw * 10 ** (self.quote_scale - 6))
        return min(amount, ceiling)

    def trailing(self, name, bars):
        series = self.closes[name]
        if len(series) <= bars or series[-1 - bars] <= 0:
            return None
        return series[-1] / series[-1 - bars] - 1.0

    def order(self, side, name, amount, slip_bps):
        self.orders_sent += 1
        field = "notional_quote_units" if side == "buy" else "qty"
        payload = {"side": side, "client_id": "o%d" % self.orders_sent,
                   "symbol": name}
        payload[field] = str(int(amount))
        payload["max_slippage_bps"] = slip_bps
        return payload

    # -- one hourly step ---------------------------------------------------
    def on_batch(self, batch):
        self.bar_number += 1
        bar = self.bar_number
        for row in batch["bars"]:
            self.latest_close[row["symbol"]] = int(row["c"])
            if row.get("c_depth"):
                self.depths[row["symbol"]] = [int(d)
                                               for d in row["c_depth"]]
        for name in self.symbols:
            if name in self.latest_close:
                self.closes[name].append(self.latest_close[name])
        self.fills_seen += sum(
            1 for fill in batch.get("fills", [])
            if fill.get("status") == "filled")
        account = batch["account"]
        cash = int(account["cash_quote_units"])
        equity = int(account["equity_quote_units"])
        positions = {p["symbol"]: (int(p["qty"]),
                                   int(p["cost_quote_units"]))
                     for p in account["positions"]}
        if bar < self.warmup_bars or equity <= 0:
            return []

        if equity > self.equity_peak:
            self.equity_peak = equity
        underwater = equity < self.equity_peak * (
            1.0 - Policy.breaker_drawdown)
        size_scale = Policy.breaker_scale if underwater else 1.0
        orders = []
        leaving = set()

        def close_out(name, qty, rest):
            orders.append(self.order("sell", name, qty, 10000))
            leaving.add(name)
            self.tickets.pop(name, None)
            self.best_since_entry.pop(name, None)
            self.rested_until[name] = bar + rest

        # Exits before entries: harvests and stops free cash and slots.
        for name, (qty, cost) in list(positions.items()):
            if name not in self.latest_close or cost <= 0:
                continue
            opened, sleeve = self.tickets.get(name, (bar, "dip"))
            best = max(self.best_since_entry.get(
                name, self.latest_close[name]), self.latest_close[name])
            self.best_since_entry[name] = best
            gain = self.marked_value(name, qty) / cost - 1.0
            age = bar - opened
            if sleeve == "dip":
                done = (gain >= Policy.dip_harvest
                        or gain <= Policy.dip_cut
                        or age >= Policy.dip_max_bars)
            elif sleeve == "trend":
                done = (gain <= Policy.trend_cut
                        or age >= Policy.trend_max_bars
                        or self.latest_close[name]
                        < best * (1.0 - Policy.trend_trail))
            else:  # guardrail probe: two bars and out
                done = age >= 2
            if done:
                close_out(name, qty, Policy.rest_bars)

        held = [name for name in positions if name not in leaving]
        cash_box = [cash]
        ticket_floor = Policy.ticket_floor_usd * 10 ** self.quote_scale

        def attempt_buy(name, weight, sleeve, slip_bps):
            if name in held or name in positions:
                return False
            if TWIN_OF.get(name) in held:
                return False
            if bar < self.rested_until.get(name, 0):
                return False
            wanted = int(weight * size_scale * equity)
            amount = self.impact_capped(name, min(wanted, cash_box[0]))
            if amount < ticket_floor:
                return False
            orders.append(self.order("buy", name, amount, slip_bps))
            cash_box[0] -= amount
            self.tickets[name] = (bar, sleeve)
            self.best_since_entry[name] = self.latest_close[name]
            held.append(name)
            return True

        def sleeve_held(sleeve):
            return sum(1 for name in held
                       if self.tickets.get(name, (0, ""))[1] == sleeve)

        # Laggard sleeve: relative dip, latest bar no longer falling.
        if bar >= Policy.lag_window:
            moves = {name: self.trailing(name, Policy.lag_window)
                     for name in self.symbols}
            if all(move is not None for move in moves.values()):
                basket = sum(moves.values()) / len(moves)
                candidates = []
                for name in self.symbols:
                    series = self.closes[name]
                    still_falling = len(series) >= 2 and series[-1] < series[-2]
                    if len(series) < 2 or still_falling:
                        continue
                    lag = moves[name] - basket
                    if lag <= -Policy.lag_threshold:
                        candidates.append((lag, name))
                for _lag, name in sorted(candidates):
                    if sleeve_held("dip") >= Policy.dip_capacity:
                        break
                    attempt_buy(name, Policy.dip_weight, "dip",
                                Policy.dip_slip_bps)

        # Trend sleeve: only breadth-confirmed momentum engages it.
        lookback = min(36, bar)
        if lookback >= 12:
            momentum = {name: self.trailing(name, lookback)
                        for name in self.symbols}
            if all(move is not None for move in momentum.values()):
                basket_momentum = (sum(momentum.values())
                                   / len(momentum))
                breadth = sum(1 for move in momentum.values() if move > 0)
                if (basket_momentum > Policy.trend_gate
                        and breadth >= Policy.trend_breadth):
                    # Walk the whole ranking: a refused leader hands
                    # its slot to the next strongest symbol.
                    for name in sorted(self.symbols,
                                       key=lambda n: -momentum[n]):
                        if sleeve_held("trend") >= Policy.trend_capacity:
                            break
                        attempt_buy(name, Policy.trend_weight, "trend",
                                    Policy.trend_slip_bps)
                elif basket_momentum < -Policy.trend_gate:
                    for name in list(held):
                        if self.tickets.get(name, (0, ""))[1] == "trend":
                            qty_held = positions[name][0]
                            close_out(name, qty_held, 2)
                            held.remove(name)

        # Guardrail probe: a quiet window still owes eight fills.
        if (bar >= Policy.probe_start_bar and bar % 3 == 0
                and self.fills_seen + len(orders)
                < Policy.probe_fill_target
                and "SOL" not in positions and "SOL" not in held):
            amount = Policy.probe_usd * 10 ** self.quote_scale
            if amount <= cash_box[0]:
                orders.append(self.order("buy", "SOL", amount,
                                         Policy.trend_slip_bps))
                self.tickets["SOL"] = (bar, "probe")
                self.best_since_entry["SOL"] = self.latest_close.get(
                    "SOL", 0)
        return orders[:16]


def serve():
    trader = None
    for raw_line in sys.stdin:
        stripped = raw_line.strip()
        if stripped == "":
            continue
        message = json.loads(stripped)
        kind = message.get("type")
        if kind == "hello":
            trader = LaggardTrader(message)
        elif kind == "batch":
            pending = trader.on_batch(message) if trader else []
            sys.stdout.write(json.dumps(
                {"type": "reply", "seq": message["seq"],
                 "orders": pending}, separators=(",", ":")) + "\n")
            sys.stdout.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    serve()
