#!/usr/bin/env python3
"""BTC Ledger trading bot.

Reads one JSON candle per line on stdin (assets ETH, SOL, RAY, in that
order within each 15-minute step) and writes exactly one JSON action
per input line on stdout.

Strategy summary
----------------
Per asset we track two exponential moving averages of the close
(EMA24 and EMA96).  Once per step we freeze a snapshot built only
from closes of earlier steps: every asset's EMA spread
(EMA24/EMA96 - 1) and a ranking of the assets by that spread.
All decisions inside a step read that same snapshot, so the order
in which the three asset lines arrive cannot change the ranking.

Entry: an asset ranked in the top two by spread, with spread above
0.002 and its latest close (the candle that just closed) above the
snapshot EMA96, is bought with 50 pct of total equity, provided
fewer than two positions are open, the asset has no pending order,
is not already held, and is not in its post-exit cooldown.  The
ranking, the spread and the EMA96 all come from the frozen
snapshot; only the confirming close is the fresh one, which lets a
trend that confirms on this candle enter one step earlier instead
of waiting for the next snapshot.

Exit: a held asset is sold in full (100 pct) when its snapshot
spread turns negative or when the current close falls more than
2.5% below the highest close seen since the entry filled.  After
an exit fills, the asset rests for eight steps before it may be
bought again.  There are no partial take-profits.

Fallback: if by step 240 no trade has filled yet and nothing is
held or pending, we buy 20 pct of the snapshot's top-ranked asset
(ETH when no spread exists yet) and sell it eight steps after the
buy fills.  This guarantees the account trades at least once.

Ledger
------
The bot mirrors the exchange ledger with integer arithmetic:
balance, position quantities, pending orders with their decision
timestamps, and total equity E (balance plus positions valued at
each asset's last close).  Orders decided in one step fill at the
open of the asset's next candle exactly one step later; anything
else is a rejection.  Fill prices of other assets in the current
step are not visible yet when the first line of a step is decided,
so buy checks estimate those fills at the previous close and keep
a safety margin of 1% of the unseen due exposure.  At the end of
each step the exact spend / sell quantity of every order decided
in that step is recomputed from the now-visible fills, which keeps
the internal ledger identical to the exchange ledger.

Everything is deterministic: no randomness, no wall clock, ties in
the ranking broken by asset name.
"""

import sys
import json
from decimal import Decimal

ASSETS = ("ETH", "SOL", "RAY")
SCALE = 10 ** 12            # pBTC per BTC; also quantity unit scale
STEP_MS = 900000            # 15 minutes in milliseconds
FEE_NUM = 9970              # 0.3% fee: keep 9970/10000
FEE_DEN = 10000
K24 = 2.0 / 25.0
K96 = 2.0 / 97.0
MIN_CLOSES = 98             # closes needed before an asset may trade
ENTRY_SPREAD = 0.002
COOLDOWN_STEPS = 8
FALLBACK_STEP = 240         # 1-based step number
FALLBACK_HOLD = 8           # steps between fallback fill and its sale
MARGIN_DEN = 100            # safety margin: 1% of unseen due exposure

def parse_int(value):
    """Parse an integer given as int or decimal string, exactly."""
    if isinstance(value, bool):
        raise ValueError("boolean is not a price")
    if isinstance(value, int):
        return value
    try:
        return int(value)
    except (TypeError, ValueError):
        return int(Decimal(str(value)))


HOLD = '{"action":"hold"}'
BUY50 = '{"action":"buy","pct":50}'
BUY20 = '{"action":"buy","pct":20}'
SELL100 = '{"action":"sell","pct":100}'


def buy_qty(spend, open_price):
    """Quantity (in 1e-12 units) received for a filled buy."""
    if open_price <= 0:
        return 0
    net = spend * FEE_NUM // FEE_DEN
    return net * SCALE // open_price


def sell_proceeds(qty, open_price):
    """pBTC received for selling qty units at open_price."""
    gross = qty * open_price // SCALE
    return gross * FEE_NUM // FEE_DEN


def position_value(qty, close_price):
    return qty * close_price // SCALE


class Bot:
    def __init__(self):
        # Committed ledger: exact through the last finalized step.
        self.balance = SCALE
        self.pos = {a: 0 for a in ASSETS}
        self.pending = []          # orders not yet filled/rejected
        self.filled_trade = False

        # Market history (closes through the previous step at
        # snapshot time; updated line by line afterwards).
        self.ema24 = {}
        self.ema96 = {}
        self.count = {a: 0 for a in ASSETS}
        self.last_close = {}

        # Per-position bookkeeping.
        self.peak = {a: 0 for a in ASSETS}
        self.cooldown_until = {a: 0 for a in ASSETS}  # step idx allowed

        # Fallback bookkeeping.
        self.fb_asset = None
        self.fb_sell_step = None

        # Current step state.
        self.cur_t = None
        self.step_idx = -1
        self.prev_closes = {}
        self.snapshot = {}         # asset -> (spread, ema96, close)
        self.top2 = set()
        self.top1 = None
        self.step_candles = {}     # asset -> (open, close)
        self.step_decisions = []   # orders decided this step, in order
        self.reserved_est = 0      # estimated buy spend reserved this step

    # ---------------------------------------------------------- steps
    def start_step(self, t):
        if self.cur_t is not None:
            self.finalize_step()
        self.step_idx += 1
        self.cur_t = t
        self.prev_closes = dict(self.last_close)
        self.step_candles = {}
        self.step_decisions = []
        self.reserved_est = 0
        self.build_snapshot()

    def build_snapshot(self):
        self.snapshot = {}
        ranked = []
        for a in ASSETS:
            if self.count[a] >= MIN_CLOSES and a in self.last_close:
                e96 = self.ema96[a]
                if e96 > 0:
                    spread = self.ema24[a] / e96 - 1.0
                    self.snapshot[a] = (spread, e96, self.last_close[a])
                    ranked.append(a)
        ranked.sort(key=lambda a: (-self.snapshot[a][0], a))
        self.top2 = set(ranked[:2])
        self.top1 = ranked[0] if ranked else None

    def finalize_step(self):
        """Apply this step's fills exactly, then fix the parameters
        (spend / sell quantity) of orders decided in this step."""
        t = self.cur_t
        still_pending = []
        for o in self.pending:
            due_t = o["decision_t"] + STEP_MS
            if due_t == t and o["asset"] in self.step_candles:
                self.apply_fill(o, self.step_candles[o["asset"]][0],
                                self.step_candles[o["asset"]][1])
            elif due_t <= t:
                # Next candle was not exactly one step later: rejected.
                if o["fb"]:
                    self.fb_asset = None
                    self.fb_sell_step = None
            else:
                still_pending.append(o)
        self.pending = still_pending

        reserved = 0
        for d in self.step_decisions:
            o = d["order"]
            equity = self.equity_at(d["closes_for_e"])
            if o["side"] == "buy":
                spend = equity * o["pct"] // 100
                if spend > self.balance - reserved:
                    # The exchange rejected this buy; drop it so the
                    # internal ledger stays in sync.
                    self.pending.remove(o)
                    if o["fb"]:
                        self.fb_asset = None
                        self.fb_sell_step = None
                else:
                    o["spend"] = spend
                    reserved += spend
            else:
                close_a = d["closes_for_e"].get(o["asset"], 0)
                if close_a > 0:
                    qty_sell = (equity * o["pct"] // 100) * SCALE // close_a
                else:
                    qty_sell = 0
                held = self.pos[o["asset"]]
                if qty_sell >= held:
                    qty_sell = held
                o["qty_sell"] = qty_sell

    def apply_fill(self, o, open_price, fill_close):
        a = o["asset"]
        if o["side"] == "buy":
            qty = buy_qty(o["spend"], open_price)
            self.balance -= o["spend"]
            if qty > 0:
                if self.pos[a] == 0:
                    self.peak[a] = fill_close
                elif fill_close > self.peak[a]:
                    self.peak[a] = fill_close
                self.pos[a] += qty
                self.filled_trade = True
            if o["fb"]:
                self.fb_sell_step = self.step_idx + FALLBACK_HOLD
        else:
            qty_sell = o["qty_sell"]
            if qty_sell > 0:
                self.balance += sell_proceeds(qty_sell, open_price)
                self.pos[a] -= qty_sell
                self.filled_trade = True
            self.cooldown_until[a] = self.step_idx + COOLDOWN_STEPS
            if self.pos[a] == 0:
                self.peak[a] = 0
                if self.fb_asset == a:
                    self.fb_asset = None
                    self.fb_sell_step = None

    def equity_at(self, closes):
        total = self.balance
        for a in ASSETS:
            if self.pos[a] > 0 and a in closes:
                total += position_value(self.pos[a], closes[a])
        return total

    # ------------------------------------------------------ working view
    def working_ledger(self):
        """Balance/positions as estimated mid-step.

        Fills due this step are applied exactly for assets whose
        candle has been seen and estimated at the previous close
        for the others.  Also returns the unseen due exposure used
        for the buy safety margin, and whether any due fill counts
        as a filled trade.
        """
        bal = self.balance
        pos = dict(self.pos)
        unseen_exposure = 0
        filled_now = False
        for o in self.pending:
            if o["decision_t"] + STEP_MS != self.cur_t:
                continue
            a = o["asset"]
            if a in self.step_candles:
                price = self.step_candles[a][0]
                seen = True
            elif a in self.prev_closes:
                price = self.prev_closes[a]
                seen = False
            else:
                continue
            if o["side"] == "buy":
                qty = buy_qty(o["spend"], price)
                bal -= o["spend"]
                pos[a] += qty
                if qty > 0:
                    filled_now = True
                if not seen:
                    unseen_exposure += o["spend"]
            else:
                qty_sell = o["qty_sell"]
                bal += sell_proceeds(qty_sell, price)
                pos[a] -= qty_sell
                if qty_sell > 0:
                    filled_now = True
                if not seen:
                    unseen_exposure += position_value(qty_sell, price)
        return bal, pos, unseen_exposure, filled_now

    def closes_for_equity(self):
        closes = {}
        for a in ASSETS:
            if a in self.step_candles:
                closes[a] = self.step_candles[a][1]
            elif a in self.prev_closes:
                closes[a] = self.prev_closes[a]
        return closes

    # ---------------------------------------------------------- decision
    def decide(self, asset, open_price, close_price):
        bal_w, pos_w, unseen_exposure, filled_now = self.working_ledger()
        closes_e = self.closes_for_equity()
        equity_w = bal_w
        for a in ASSETS:
            if pos_w[a] > 0 and a in closes_e:
                equity_w += position_value(pos_w[a], closes_e[a])

        # Own-asset fill due this step is exact (its open is visible):
        # refresh cooldown / fallback timers and the trailing peak.
        for o in self.pending:
            if o["asset"] == asset and o["decision_t"] + STEP_MS == self.cur_t:
                if o["side"] == "sell":
                    self.cooldown_until[asset] = self.step_idx + COOLDOWN_STEPS
                elif o["fb"]:
                    self.fb_sell_step = self.step_idx + FALLBACK_HOLD

        holding = pos_w[asset] > 0
        if holding:
            if close_price > self.peak[asset]:
                self.peak[asset] = close_price
        else:
            self.peak[asset] = 0

        pending_a = any(o["asset"] == asset and o["decision_t"] == self.cur_t
                        for o in self.pending)
        open_positions = sum(1 for a in ASSETS if pos_w[a] > 0)

        def buy_feasible(pct):
            spend_est = equity_w * pct // 100
            if spend_est <= 0:
                return None
            margin = unseen_exposure // MARGIN_DEN
            if spend_est > bal_w - self.reserved_est - margin:
                return None
            if buy_qty(spend_est, close_price) <= 0:
                return None
            return spend_est

        action = HOLD

        # Exit first.
        if holding and not pending_a:
            do_sell = False
            if (self.fb_asset == asset and self.fb_sell_step is not None
                    and self.step_idx >= self.fb_sell_step):
                do_sell = True
            elif asset in self.snapshot and self.snapshot[asset][0] < 0:
                do_sell = True
            elif self.peak[asset] > 0 and close_price * 40 < self.peak[asset] * 39:
                do_sell = True
            if do_sell:
                self.record_order(asset, "sell", 100, closes_e, fb=False)
                action = SELL100

        # Entry.
        if action == HOLD and not holding and not pending_a:
            snap = self.snapshot.get(asset)
            if (snap is not None and asset in self.top2
                    and snap[0] > ENTRY_SPREAD
                    and close_price > snap[1]
                    and open_positions < 2
                    and self.step_idx >= self.cooldown_until[asset]):
                spend_est = buy_feasible(50)
                if spend_est is not None:
                    self.record_order(asset, "buy", 50, closes_e,
                                      fb=False, spend_est=spend_est)
                    action = BUY50

        # Fallback: guarantee at least one filled trade.
        if action == HOLD and not holding and not pending_a:
            step_number = self.step_idx + 1
            any_pending = any(o["decision_t"] == self.cur_t
                              for o in self.pending)
            trade_done = self.filled_trade or filled_now
            if (step_number >= FALLBACK_STEP and not trade_done
                    and open_positions == 0 and not any_pending):
                target = self.top1 if self.top1 is not None else "ETH"
                if asset == target:
                    spend_est = buy_feasible(20)
                    if spend_est is not None:
                        self.record_order(asset, "buy", 20, closes_e,
                                          fb=True, spend_est=spend_est)
                        self.fb_asset = asset
                        action = BUY20

        return action

    def record_order(self, asset, side, pct, closes_e, fb, spend_est=0):
        order = {
            "asset": asset,
            "side": side,
            "pct": pct,
            "decision_t": self.cur_t,
            "spend": spend_est,
            "qty_sell": 0,
            "fb": fb,
        }
        self.pending.append(order)
        self.step_decisions.append({"order": order, "closes_for_e": closes_e})
        if side == "buy":
            self.reserved_est += spend_est

    # ---------------------------------------------------------- history
    def update_history(self, asset, close_price):
        if self.count[asset] == 0:
            self.ema24[asset] = float(close_price)
            self.ema96[asset] = float(close_price)
        else:
            self.ema24[asset] += K24 * (close_price - self.ema24[asset])
            self.ema96[asset] += K96 * (close_price - self.ema96[asset])
        self.count[asset] += 1
        self.last_close[asset] = close_price

    # ---------------------------------------------------------- main loop
    def process_line(self, raw):
        try:
            obj = json.loads(raw)
            asset = obj["asset"]
            t = parse_int(obj["t"])
            open_price = parse_int(obj["open"])
            close_price = parse_int(obj["close"])
            if asset not in ASSETS or open_price <= 0 or close_price <= 0:
                return HOLD
        except Exception:
            return HOLD

        if self.cur_t is None or t > self.cur_t:
            self.start_step(t)
        self.step_candles[asset] = (open_price, close_price)
        try:
            action = self.decide(asset, open_price, close_price)
        except Exception:
            action = HOLD
        self.update_history(asset, close_price)
        return action


def main():
    bot = Bot()
    out = sys.stdout
    stream = sys.stdin.buffer
    while True:
        line = stream.readline()
        if not line:
            break
        try:
            text = line.decode("utf-8-sig", "replace").strip()
        except Exception:
            text = ""
        if not text:
            action = HOLD
        else:
            action = bot.process_line(text)
        try:
            out.write(action + "\n")
            out.flush()
        except Exception:
            break


if __name__ == "__main__":
    main()
