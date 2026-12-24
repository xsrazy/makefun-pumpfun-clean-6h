"""Deterministic Pump.fun paper-trading bot for agent-fun/replay/v2.

Two frozen candidate strategies share this file; STRATEGY selects one.
P4 "Quiet Momentum Portfolio" (assistant candidate): 10 SOL capital, at most
5 positions, 0.8 SOL initial size (clamped to the harness 1%-of-real-reserve
order cap, which the frozen size exceeds on most curves), one +0.4 SOL add at
+6%, exposure at most 6 SOL, at least 4 SOL cash kept, coin age 10m..5h,
5m momentum +2..+18%, 15m momentum positive, price above 15m VWAP, at most
12% below the 30m high, no >8% down step in 5m, rising 5m volume rate versus
the prior 30m, estimated slippage at most 1.5%, stop -7%, take-profit +12%
half / +25% rest, trailing exit 6% below the peak once +10% was reached,
45m time stop inside -3..+3%, flat 10m before the 6h window ends, no entries
in the first 5m or last 20m, 30m same-coin cooldown, at most 25 entries,
new entries halted at -0.35 SOL session equity, everything halted and sold
at -0.6 SOL or after 3 consecutive stops.
K5 "Mature Curve Continuation" (GPT+ candidate): real reserve 30..65 SOL,
observed at least 180s, U60>=14 unique buyers, V60>=5 SOL, N30>=16 trades,
largest buyer at most 25% of 60s buy volume, BR30>=0.70 buy share, momentum
M15 +1..+5%, M30 +3..+10%, M60 +6..+18%, M120 +10..+30%, reserve growth
G60>=+5%, drawdown from the 60s high at most 2.5%, signal confirmed on 3
batches spanning 3..10s, score 0.40*G60+0.30*M60+0.20*M120+0.10*(BR30-0.5),
0.15 SOL size, at most 2 positions / 0.30 SOL exposure, stop -5%, take-profit
+24% all, trailing giveback 5pp once +12% was reached, 240s time stop, early
exit at 60s if at most -1%, session halt -0.10 SOL, peak-drawdown halt
0.13 SOL, at most 16 entries and 2 entries per 600s, 45s cooldown after an
exit, halt after 3 consecutive losses, no averaging and no re-entry, entry
blackout 300s before the end, liquidation 120s before the end, emergency
exit on BR30<=0.35 with M15<=-3% or reserve -12% in 15s.
Missing or malformed fields fail closed: the trade is skipped. Duplicate
signatures and out-of-order ticks are ignored. No clock, no randomness, no
network; ties break by score descending then mint ascending. The 6h window
end is the first event time plus 21600 seconds (the hello message carries
no window end). Buy slippage caps: 150 bps (P4, its frozen 1.5% estimate)
and 300 bps (K5, unspecified); sells use 10000 bps so exits always fill.
"""

import bisect
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bot  # noqa: E402

STRATEGY = "K5"
SOL = 1_000_000_000
WINDOW_SEC = 21_600
CAPITAL_SOL = 10.0


class Tape:
    """Rolling trade tape for one mint with prefix sums for window queries."""

    __slots__ = ("t", "p", "sol", "buy", "user", "reserve", "pv", "bv", "ppv")

    def __init__(self):
        self.t = []
        self.p = []
        self.sol = []
        self.buy = []
        self.user = []
        self.reserve = []
        self.pv = [0.0]
        self.bv = [0.0]
        self.ppv = [0.0]

    def add(self, t, price, sol, is_buy, user, reserve):
        self.t.append(t)
        self.p.append(price)
        self.sol.append(sol)
        self.buy.append(is_buy)
        self.user.append(user)
        self.reserve.append(reserve)
        self.pv.append(self.pv[-1] + sol)
        self.bv.append(self.bv[-1] + (sol if is_buy else 0.0))
        self.ppv.append(self.ppv[-1] + price * sol)

    def prune(self, keep_from):
        i = bisect.bisect_left(self.t, keep_from)
        if i > 512:
            del self.t[:i]
            del self.p[:i]
            del self.sol[:i]
            del self.buy[:i]
            del self.user[:i]
            del self.reserve[:i]
            base_v, base_b, base_p = self.pv[i], self.bv[i], self.ppv[i]
            self.pv = [x - base_v for x in self.pv[i:]]
            self.bv = [x - base_b for x in self.bv[i:]]
            self.ppv = [x - base_p for x in self.ppv[i:]]

    def idx_at(self, t):
        """Index of the last trade at or before t, or -1."""
        return bisect.bisect_right(self.t, t) - 1

    def window(self, now, span):
        """(first index, volume, buy volume, price-volume) over (now-span, now]."""
        i = bisect.bisect_right(self.t, now - span)
        return i, self.pv[-1] - self.pv[i], self.bv[-1] - self.bv[i], self.ppv[-1] - self.ppv[i]

    def price_ago(self, now, span, tol):
        i = self.idx_at(now - span)
        if i < 0 or self.t[i] < now - span - tol:
            return None
        return self.p[i]

    def reserve_ago(self, now, span, tol):
        i = self.idx_at(now - span)
        if i < 0 or self.t[i] < now - span - tol:
            return None
        return self.reserve[i]


class Bot:
    def __init__(self):
        self.start_t = None
        self.now = None
        self.tapes = {}
        self.created_t = {}
        self.complete = set()
        self.seen = set()
        self.meta = {}          # mint -> position metadata
        self.pending = {}       # client_id -> order metadata
        self.selling = set()    # mints with a sell in flight
        self.entries_sent = 0
        self.entry_times = []
        self.last_exit_t = None
        self.cooldown_until = {}
        self.traded = set()
        self.consec_losses = 0
        self.peak_equity = CAPITAL_SOL
        self.halt_entries = False
        self.halt_all = False
        self.confirm = {}       # K5: mint -> [first_t, count, last_seq]
        self.counter = 0

    # -- helpers ---------------------------------------------------------
    def end_t(self):
        return None if self.start_t is None else self.start_t + WINDOW_SEC

    def price_of(self, state, mint):
        curve = state.curves.get(mint)
        if curve is None or curve.virtual_token_reserves <= 0:
            return None
        return curve.virtual_quote_reserves / curve.virtual_token_reserves

    def value_sol(self, state, mint):
        holding = state.positions.get(mint)
        price = self.price_of(state, mint)
        if holding is None or price is None:
            return 0.0
        return holding.token_amount * price / SOL

    def equity_sol(self, state):
        total = state.cash / SOL
        for mint in state.positions:
            total += self.value_sol(state, mint)
        return total

    def exposure_sol(self, state):
        total = sum(h.cost_lamports for h in state.positions.values()) / SOL
        for meta in self.pending.values():
            if meta["kind"] in ("buy", "add"):
                total += meta["amount_sol"]
        return total

    def order_id(self):
        self.counter += 1
        return "o%d" % self.counter

    def send_buy(self, orders, mint, amount_lamports, kind):
        cid = self.order_id()
        orders.append({
            "side": "buy", "client_id": cid, "mint": mint,
            "quote_lamports": int(amount_lamports),
            "max_slippage_bps": 150 if STRATEGY == "P4" else 300,
        })
        self.pending[cid] = {"kind": kind, "mint": mint,
                             "amount_sol": amount_lamports / SOL, "t": self.now}

    def send_sell(self, orders, mint, tokens, kind, cost_sol):
        cid = self.order_id()
        orders.append({
            "side": "sell", "client_id": cid, "mint": mint,
            "token_amount": int(tokens), "max_slippage_bps": 10_000,
        })
        self.pending[cid] = {"kind": kind, "mint": mint,
                             "amount_sol": 0.0, "cost_sol": cost_sol, "t": self.now}
        self.selling.add(mint)

    # -- ingestion -------------------------------------------------------
    def ingest(self, batch):
        touched = []
        for e in batch["events"]:
            try:
                mint = e["mint"]
                sig = e.get("signature") or "%s:%s:%s" % (mint, e["slot"], e["chain_seq"])
                if sig in self.seen:
                    continue
                t = e.get("block_time")
                if t is None:
                    t = int(e["timestamp"])
                t = int(t)
            except (KeyError, TypeError, ValueError):
                continue
            self.seen.add(sig)
            if self.start_t is None:
                self.start_t = t
            if self.now is None or t > self.now:
                self.now = t
            kind = e.get("event")
            if kind == "CreateEvent":
                self.created_t.setdefault(mint, t)
            elif kind == "CompleteEvent":
                self.complete.add(mint)
            elif kind == "TradeEvent":
                try:
                    vq = int(e["virtual_quote_reserves"])
                    vt = int(e["virtual_token_reserves"])
                    sol = int(e["sol_amount"]) / SOL
                    reserve = int(e["real_quote_reserves"]) / SOL
                    is_buy = bool(e["is_buy"])
                    user = e["user"]
                except (KeyError, TypeError, ValueError):
                    continue
                if vt <= 0 or vq <= 0 or sol < 0:
                    continue
                tape = self.tapes.get(mint)
                if tape is None:
                    tape = self.tapes[mint] = Tape()
                if tape.t and t < tape.t[-1]:
                    continue  # out-of-order tick: ignore
                tape.add(t, vq / vt, sol, is_buy, user, reserve)
                tape.prune(t - (2100 if STRATEGY == "P4" else 300))
                touched.append(mint)
        return touched

    def apply_fills(self, state, batch):
        for fill in batch["fills"]:
            meta = self.pending.pop(fill["client_id"], None)
            if meta is None:
                continue
            mint = meta["mint"]
            if meta["kind"] in ("buy", "add"):
                if fill["status"] == "filled":
                    pos = self.meta.setdefault(mint, {
                        "entry_t": self.now, "peak_price": 0.0,
                        "tp1": False, "added": False})
                    if meta["kind"] == "add":
                        pos["added"] = True
                    price = self.price_of(state, mint)
                    if price:
                        pos["peak_price"] = max(pos["peak_price"], price)
                elif meta["kind"] == "add" and mint in self.meta:
                    self.meta[mint]["added"] = False
            else:
                self.selling.discard(mint)
                if fill["status"] != "filled":
                    if meta["kind"] == "tp1" and mint in self.meta:
                        self.meta[mint]["tp1"] = False
                    continue
                if meta["kind"] == "tp1":
                    if mint in self.meta:
                        self.meta[mint]["tp1"] = True
                    continue
                if mint not in state.positions:
                    self.meta.pop(mint, None)
                    self.last_exit_t = self.now
                    if STRATEGY == "P4":
                        self.cooldown_until[mint] = (self.now or 0) + 1800
                    received = int(fill["quote_lamports"]) / SOL
                    if received < meta.get("cost_sol", 0.0):
                        self.consec_losses += 1
                    else:
                        self.consec_losses = 0

    # -- signals ---------------------------------------------------------
    def signal_p4(self, state, mint, for_add=False):
        now = self.now
        tape = self.tapes.get(mint)
        curve = state.curves.get(mint)
        if tape is None or curve is None or mint in self.complete or curve.complete:
            return None
        if not tape.t or tape.t[-1] < now - 60:
            return None  # stale data
        created = self.created_t.get(mint)
        if created is None:
            return None  # coin age unknown: fail closed
        age = now - created
        if age < 600 or age > 18_000:
            return None
        price = tape.p[-1]
        p5 = tape.price_ago(now, 300, 120)
        p15 = tape.price_ago(now, 900, 180)
        if p5 is None or p15 is None or p5 <= 0 or p15 <= 0:
            return None
        mom5 = price / p5 - 1.0
        if mom5 < 0.02 or mom5 > 0.18:
            return None
        if price / p15 - 1.0 <= 0:
            return None
        _, vol15, _, pv15 = tape.window(now, 900)
        if vol15 <= 0 or price <= pv15 / vol15:
            return None  # not above 15m VWAP
        _, vol5, _, _ = tape.window(now, 300)
        i_prev = bisect.bisect_right(tape.t, now - 2100)
        i_5 = bisect.bisect_right(tape.t, now - 300)
        vol_prev30 = tape.pv[i_5] - tape.pv[i_prev]
        if vol5 / 300.0 <= vol_prev30 / 1800.0:
            return None  # 5m volume rate not rising versus prior 30m
        i30 = bisect.bisect_right(tape.t, now - 1800)
        high30 = max(tape.p[i30:]) if i30 < len(tape.p) else price
        if high30 <= 0 or price < high30 * 0.88:
            return None  # more than 12% below the 30m high
        for j in range(max(i_5, 1), len(tape.p)):
            if tape.p[j] < tape.p[j - 1] * 0.92:
                return None  # >8% down step inside 5m
        # Estimated slippage of the amount actually sent (the frozen size
        # clamped to the harness order cap) and per-side fee estimate.
        cap_sol = state.max_buy_lamports(mint) / SOL
        size_sol = min(0.4 if for_add else 0.8, cap_sol)
        vq_sol = curve.virtual_quote_reserves / SOL
        if vq_sol <= 0 or size_sol / (vq_sol + size_sol) > 0.015:
            return None
        fees = state.hello["fees"]
        per_side_bps = fees["protocol_bps_fallback"] + fees["creator_bps_fallback"]
        if per_side_bps > 200:
            return None  # per-side fee estimate above 2%
        return mom5

    def signal_k5(self, state, mint):
        now = self.now
        tape = self.tapes.get(mint)
        curve = state.curves.get(mint)
        if tape is None or curve is None or mint in self.complete or curve.complete:
            return None
        observed = bool(tape.t) and (
            tape.t[0] <= now - 180
            or (mint in self.created_t and now - self.created_t[mint] >= 180))
        if not observed:
            return None  # observed for less than 180s
        reserve = curve.real_quote_reserves / SOL
        if reserve < 30.0 or reserve > 65.0:
            return None
        mom = {}
        for span, lo, hi in ((15, 0.01, 0.05), (30, 0.03, 0.10),
                             (60, 0.06, 0.18), (120, 0.10, 0.30)):
            past = tape.price_ago(now, span, 15)
            if past is None or past <= 0:
                return None
            mom[span] = tape.p[-1] / past - 1.0
            if mom[span] < lo or mom[span] > hi:
                return None
        i60, vol60, buy60, _ = tape.window(now, 60)
        if vol60 < 5.0:
            return None
        buyers = {}
        for j in range(i60, len(tape.t)):
            if tape.buy[j]:
                buyers[tape.user[j]] = buyers.get(tape.user[j], 0.0) + tape.sol[j]
        if len(buyers) < 14:
            return None
        if buy60 <= 0 or max(buyers.values()) > 0.25 * buy60:
            return None
        i30, vol30, buy30, _ = tape.window(now, 30)
        if len(tape.t) - i30 < 16 or vol30 <= 0:
            return None
        br30 = buy30 / vol30
        if br30 < 0.70:
            return None
        reserve60 = tape.reserve_ago(now, 60, 15)
        if reserve60 is None or reserve60 <= 0:
            return None
        g60 = reserve / reserve60 - 1.0
        if g60 < 0.05:
            return None
        high60 = max(tape.p[i60:]) if i60 < len(tape.p) else tape.p[-1]
        if high60 <= 0 or tape.p[-1] < high60 * 0.975:
            return None  # drawdown from 60s high above 2.5%
        return 0.40 * g60 + 0.30 * mom[60] + 0.20 * mom[120] + 0.10 * (br30 - 0.5)

    # -- exits -----------------------------------------------------------
    def exits(self, state, orders):
        now, end = self.now, self.end_t()
        for mint in sorted(state.positions):
            if mint in self.selling or len(orders) >= 16:
                continue
            holding = state.positions[mint]
            price = self.price_of(state, mint)
            if price is None or holding.cost_lamports <= 0:
                continue
            pos = self.meta.setdefault(mint, {
                "entry_t": now, "peak_price": price, "tp1": False, "added": False})
            pos["peak_price"] = max(pos["peak_price"], price)
            value = holding.token_amount * price / SOL
            cost = holding.cost_lamports / SOL
            pnl = value / cost - 1.0
            entry_price = holding.cost_lamports / holding.token_amount
            peak_pnl = pos["peak_price"] / entry_price - 1.0 if entry_price > 0 else 0.0
            age = now - pos["entry_t"] if pos["entry_t"] is not None else 0
            tape = self.tapes.get(mint)
            curve = state.curves.get(mint)
            kind = None
            fraction = 1.0
            if STRATEGY == "P4":
                liquidity_gone = False
                if tape is not None and curve is not None:
                    reserve_then = tape.reserve_ago(now, 300, 120)
                    reserve_now = curve.real_quote_reserves / SOL
                    if reserve_then and reserve_now < reserve_then * 0.60:
                        liquidity_gone = True
                    vq_sol = curve.virtual_quote_reserves / SOL
                    if vq_sol > 0 and value / (vq_sol + value) > 0.04:
                        liquidity_gone = True
                if self.halt_all or (end is not None and now >= end - 600):
                    kind = "flat"
                elif liquidity_gone:
                    kind = "emergency"
                elif pnl <= -0.07:
                    kind = "stop"
                elif peak_pnl >= 0.10 and price <= pos["peak_price"] * 0.94:
                    kind = "trail"
                elif pnl >= 0.25:
                    kind = "tp2"
                elif pnl >= 0.12 and not pos["tp1"]:
                    kind, fraction = "tp1", 0.5
                elif age >= 2700 and -0.03 <= pnl <= 0.03:
                    kind = "time"
            else:
                emergency = False
                if tape is not None and curve is not None:
                    _, vol30, buy30, _ = tape.window(now, 30)
                    p15 = tape.price_ago(now, 15, 15)
                    if vol30 > 0 and p15 and buy30 / vol30 <= 0.35 \
                            and tape.p[-1] / p15 - 1.0 <= -0.03:
                        emergency = True
                    reserve15 = tape.reserve_ago(now, 15, 15)
                    reserve_now = curve.real_quote_reserves / SOL
                    if reserve15 and reserve_now <= reserve15 * 0.88:
                        emergency = True
                if end is not None and now >= end - 120:
                    kind = "flat"
                elif emergency:
                    kind = "emergency"
                elif pnl <= -0.05:
                    kind = "stop"
                elif pnl >= 0.24:
                    kind = "tp"
                elif peak_pnl >= 0.12 and pnl <= peak_pnl - 0.05:
                    kind = "trail"
                elif age >= 240:
                    kind = "time"
                elif age >= 60 and pnl <= -0.01:
                    kind = "early"
            if kind is not None:
                tokens = int(holding.token_amount * fraction)
                if tokens > 0:
                    self.send_sell(orders, mint, tokens, kind, cost * fraction)

    # -- entries ---------------------------------------------------------
    def entries(self, state, batch, orders, touched):
        now, end = self.now, self.end_t()
        if self.halt_entries or self.halt_all or end is None:
            return
        if STRATEGY == "P4":
            if now < self.start_t + 300 or now >= end - 1200:
                return
            if self.entries_sent >= 25 or self.consec_losses >= 3:
                return
            max_positions, max_exposure = 5, 6.0
        else:
            if now >= end - 300:
                return
            if self.entries_sent >= 16 or self.consec_losses >= 3:
                return
            if self.last_exit_t is not None and now < self.last_exit_t + 45:
                return
            recent = [t for t in self.entry_times if t > now - 600]
            if len(recent) >= 2:
                return
            max_positions, max_exposure = 2, 0.30
        slots = min(max_positions, state.hello["caps"]["max_open_positions"]) \
            - state.committed_position_count()
        if slots <= 0:
            return
        scored = []
        for mint in dict.fromkeys(touched):
            if mint in state.positions or mint in self.selling:
                continue
            if any(m["mint"] == mint for m in self.pending.values()):
                continue
            if STRATEGY == "P4":
                if now < self.cooldown_until.get(mint, 0):
                    continue
                score = self.signal_p4(state, mint)
            else:
                if mint in self.traded:
                    continue
                score = self.signal_k5(state, mint)
                if score is None:
                    self.confirm.pop(mint, None)
                    continue
                conf = self.confirm.get(mint)
                if conf is None or now - conf[0] > 10:
                    conf = self.confirm[mint] = [now, 0, -1]
                if conf[2] != batch["seq"]:
                    conf[1] += 1
                    conf[2] = batch["seq"]
                if conf[1] < 3 or now - conf[0] < 3:
                    continue
            if score is not None:
                scored.append((-score, mint))
        scored.sort()
        for _, mint in scored:
            if slots <= 0 or len(orders) >= 16:
                break
            cap = state.max_buy_lamports(mint)
            if STRATEGY == "P4":
                amount = min(800_000_000, cap)
                if amount < 10_000_000:
                    continue
            else:
                amount = 150_000_000
                if cap < amount:
                    continue  # frozen size does not fit the order cap
            amount_sol = amount / SOL
            if self.exposure_sol(state) + amount_sol > max_exposure:
                continue
            free = state.free_cash_lamports() / SOL
            for meta in self.pending.values():
                if meta["kind"] in ("buy", "add"):
                    free -= meta["amount_sol"]
            reserve_cash = 4.0 if STRATEGY == "P4" else 0.0
            if free - amount_sol < reserve_cash:
                continue
            self.send_buy(orders, mint, amount, "buy")
            self.entries_sent += 1
            self.entry_times.append(now)
            self.traded.add(mint)
            self.confirm.pop(mint, None)
            slots -= 1
            if STRATEGY == "K5" and len(
                    [t for t in self.entry_times if t > now - 600]) >= 2:
                break

    def add_on(self, state, orders):
        """P4 only: one +0.4 SOL add at +6% while the signal stays valid."""
        if STRATEGY != "P4" or self.halt_entries or self.halt_all:
            return
        end = self.end_t()
        if end is None or self.now >= end - 1200:
            return
        for mint in sorted(state.positions):
            if len(orders) >= 16 or mint in self.selling:
                continue
            pos = self.meta.get(mint)
            if pos is None or pos["added"]:
                continue
            if any(m["mint"] == mint for m in self.pending.values()):
                continue
            holding = state.positions[mint]
            if holding.cost_lamports <= 0:
                continue
            pnl = self.value_sol(state, mint) / (holding.cost_lamports / SOL) - 1.0
            if pnl < 0.06 or self.signal_p4(state, mint, for_add=True) is None:
                continue
            amount = min(400_000_000, state.max_buy_lamports(mint))
            if amount < 10_000_000:
                continue
            if self.exposure_sol(state) + amount / SOL > 6.0:
                continue
            if state.free_cash_lamports() / SOL - amount / SOL < 4.0:
                continue
            pos["added"] = True
            self.send_buy(orders, mint, amount, "add")

    # -- main callback ---------------------------------------------------
    def on_batch(self, state, batch):
        touched = self.ingest(batch)
        if self.now is None:
            return []
        self.apply_fills(state, batch)
        equity = self.equity_sol(state)
        self.peak_equity = max(self.peak_equity, equity)
        if STRATEGY == "P4":
            if equity - CAPITAL_SOL <= -0.6:
                self.halt_all = True
            if equity - CAPITAL_SOL <= -0.35:
                self.halt_entries = True
        else:
            if equity - CAPITAL_SOL <= -0.10:
                self.halt_entries = True
            if self.peak_equity - equity >= 0.13:
                self.halt_entries = True
        orders = []
        self.exits(state, orders)
        self.add_on(state, orders)
        self.entries(state, batch, orders, touched)
        return orders[:16]


BOT = Bot()

if __name__ == "__main__":
    makefun_bot.run(BOT.on_batch)
