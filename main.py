"""A patient momentum bot for the six-hour pump.fun replay.

The idea is simple to state and strict to apply. Most coins are ignored.
A coin earns a meaningful stake only after a very large two-hundred-slot
climb backed by deep real reserves. Two tiny-stake lanes exist purely so
the distinct-coin guardrail stays reachable when that strict lane is too
quiet; both lanes stay shut whenever round-trip progress is already ahead
of the pace the window demands. Every position then leaves through one of
a handful of pre-committed doors: a wide profit target, a hard stop, a
trailing stop once the move was real, or a clock that refuses to let a
position sit. All arithmetic is integer arithmetic, candidates are sorted
before any order is placed, and nothing here reads a clock, a random
source, the environment, or the network, so two runs agree exactly.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bot

# --- pacing and budget constants (lamports unless noted) -------------------
WINDOW_SLOTS = 54_000          # nominal length of the replay window
MAX_POSITIONS = 5              # harness cap, mirrored for local accounting
MAX_ORDERS = 16                # per-batch order cap
MAX_ENTRIES = 52               # lifetime buy budget
MAX_COVERAGE = 20              # lifetime budget of the first small lane
MAX_FALLBACK = 14              # lifetime budget of the second small lane
TARGET_CLOSED = 24             # round trips the pace line aims for
PACE_SLACK = 4                 # head start granted to the pace line
FALLBACK_START = 10_000        # elapsed slots before the last lane may open
FALLBACK_GAP = 2               # pace deficit the last lane requires

CORE_STAKE = 80_000_000
SMALL_STAKE = 11_000_000
MIN_ORDER = 10_500_000
CASH_FLOOR = 100_000_000       # free cash that must survive every buy
LOSS_BRAKE = 120_000_000       # drawdown from starting capital that halts buys
CAP_NUM, CAP_DEN = 95, 100     # stay at 95% of every harness size cap

BUY_SLIPPAGE = 700
SELL_SLIPPAGE = 900
PANIC_SLIPPAGE = 1_500

SOL = 1_000_000_000


def move_bps(now_vq, now_vt, ref_vq, ref_vt):
    """Price change in basis points; price is proportional to vq/vt.

    Cross-multiplying keeps this exact in integers: the ratio of the two
    prices is (now_vq * ref_vt) / (now_vt * ref_vq).
    """
    if now_vt <= 0 or ref_vq <= 0 or ref_vt <= 0 or now_vq <= 0:
        return None
    return (now_vq * ref_vt) * 10_000 // (now_vt * ref_vq) - 10_000


class Watch:
    """What we remember about one coin we have merely observed."""

    __slots__ = ("born", "trades", "buyers", "buy_flow", "sell_flow",
                 "trail", "peak_vq", "peak_vt")

    def __init__(self, born, vq, vt):
        self.born = born
        self.trades = 0
        self.buyers = set()
        self.buy_flow = 0
        self.sell_flow = 0
        self.trail = []            # (slot, vq, vt), newest last, ~300 slots
        self.peak_vq = vq
        self.peak_vt = vt


class Position:
    """Bookkeeping for one coin we bought or are trying to buy."""

    __slots__ = ("lane", "entry_slot", "entry_vq", "entry_vt",
                 "best_gain", "seen_tokens", "awaiting")

    def __init__(self, lane):
        self.lane = lane           # 0 core, 1 coverage, 2 fallback
        self.entry_slot = None     # set once tokens actually arrive
        self.entry_vq = 0
        self.entry_vt = 0
        self.best_gain = 0
        self.seen_tokens = 0
        self.awaiting = True       # buy sent, tokens not yet confirmed


class Bot:
    def __init__(self):
        self.first_slot = None
        self.capital = None
        self.watch = {}            # mint -> Watch
        self.book = {}             # mint -> Position
        self.tried = set()         # mints ever entered; one shot each
        self.buy_inflight = {}     # mint -> lane, until its fill reports
        self.sell_inflight = {}    # mint -> slot the sell was sent
        self.entries_used = 0
        self.coverage_used = 0
        self.fallback_used = 0
        self.closed = 0

    # -- observation --------------------------------------------------------
    def observe(self, batch):
        """Fold creates/trades into the watch table; return touched mints."""
        touched = set()
        fresh = set()
        for ev in batch.get("events", []):
            kind = ev.get("event")
            mint = ev.get("mint")
            if not mint:
                continue
            if kind == "CreateEvent":
                vq = int(ev.get("virtual_quote_reserves",
                                ev.get("virtual_sol_reserves", 0)) or 0)
                vt = int(ev.get("virtual_token_reserves", 0) or 0)
                if mint not in self.watch:
                    self.watch[mint] = Watch(int(ev.get("slot", 0)), vq, vt)
                fresh.add(mint)
            elif kind == "TradeEvent":
                w = self.watch.get(mint)
                if w is None:
                    w = self.watch[mint] = Watch(int(ev.get("slot", 0)), 0, 0)
                w.trades += 1
                amount = int(ev.get("quote_amount",
                                    ev.get("sol_amount", 0)) or 0)
                if ev.get("is_buy"):
                    w.buy_flow += amount
                    user = ev.get("user")
                    if user:
                        w.buyers.add(user)
                else:
                    w.sell_flow += amount
                touched.add(mint)
        return touched, fresh

    def remember_prices(self, state, mints):
        """End-of-batch price memory: trail point and peak, per touched mint.

        Recording after decisions means a coin is always judged against
        memory from earlier batches, never against itself.
        """
        now = state.slot
        for mint in mints:
            w = self.watch.get(mint)
            curve = state.curves.get(mint)
            if w is None or curve is None:
                continue
            vq, vt = curve.virtual_quote_reserves, curve.virtual_token_reserves
            if vq <= 0 or vt <= 0:
                continue
            if w.trail and w.trail[-1][0] == now:
                w.trail[-1] = (now, vq, vt)
            else:
                w.trail.append((now, vq, vt))
            cutoff = now - 300
            drop = 0
            while drop < len(w.trail) and w.trail[drop][0] < cutoff:
                drop += 1
            if drop:
                del w.trail[:drop]
            if w.peak_vt <= 0 or vq * w.peak_vt > w.peak_vq * vt:
                w.peak_vq, w.peak_vt = vq, vt

    def lookback_bps(self, w, curve, now, back):
        """Move versus the last remembered price at or before now-back."""
        horizon = now - back
        ref = None
        for slot, vq, vt in reversed(w.trail):
            if slot <= horizon:
                ref = (vq, vt)
                break
        if ref is None:
            return None
        return move_bps(curve.virtual_quote_reserves,
                        curve.virtual_token_reserves, ref[0], ref[1])

    # -- fill bookkeeping ---------------------------------------------------
    def settle_fills(self, state, batch):
        """Reconcile reported fills and token balances with the book.

        A refused buy hands its budget back and frees the mint to be
        considered again. A position is only real once its token balance
        rises; that moment stamps the entry slot and entry price. A
        balance falling to zero is a finished round trip, however it
        ended (our sell, a completion, a harness flatten).
        """
        now = state.slot
        for fill in batch.get("fills", []):
            mint = fill.get("mint")
            status = fill.get("status")
            side = fill.get("side")
            if not mint:
                continue
            if side == "buy":
                lane = self.buy_inflight.pop(mint, None)
                if status in ("rejected", "failed") and lane is not None:
                    self.entries_used = max(0, self.entries_used - 1)
                    if lane == 1:
                        self.coverage_used = max(0, self.coverage_used - 1)
                    elif lane == 2:
                        self.fallback_used = max(0, self.fallback_used - 1)
                    self.tried.discard(mint)
                    self.book.pop(mint, None)
            elif side == "sell":
                # Any report ends the wait; the balance check below decides
                # whether the round trip actually finished.
                self.sell_inflight.pop(mint, None)

        # A sell that never reported must not wedge the position forever.
        stale = [m for m, sent in self.sell_inflight.items()
                 if now - sent > 8]
        for mint in stale:
            del self.sell_inflight[mint]

        for mint in sorted(list(self.book)):
            pos = self.book[mint]
            holding = state.positions.get(mint)
            tokens = holding.token_amount if holding else 0
            if tokens > pos.seen_tokens:
                if pos.entry_slot is None:
                    curve = state.curves.get(mint)
                    pos.entry_slot = now
                    pos.best_gain = 0
                    if curve is not None:
                        pos.entry_vq = curve.virtual_quote_reserves
                        pos.entry_vt = curve.virtual_token_reserves
                pos.awaiting = False
                pos.seen_tokens = tokens
            elif tokens < pos.seen_tokens:
                pos.seen_tokens = tokens
                self.sell_inflight.pop(mint, None)
                if tokens == 0:
                    self.closed += 1
                    del self.book[mint]
                    continue
            if (mint not in state.positions
                    and mint not in self.buy_inflight
                    and mint not in self.sell_inflight
                    and not pos.awaiting):
                # Gone with nothing in flight: count it and forget it.
                self.closed += 1
                del self.book[mint]

        # A holding we somehow have no page for still needs an exit plan.
        for mint in sorted(state.positions):
            if mint not in self.book:
                pos = Position(0)
                curve = state.curves.get(mint)
                pos.entry_slot = now
                pos.awaiting = False
                pos.seen_tokens = state.positions[mint].token_amount
                if curve is not None:
                    pos.entry_vq = curve.virtual_quote_reserves
                    pos.entry_vt = curve.virtual_token_reserves
                self.book[mint] = pos
                self.tried.add(mint)

    # -- exits ---------------------------------------------------------------
    def exit_orders(self, state, budget):
        """Decide sells first; entries only get whatever room remains."""
        now = state.slot
        orders = []
        for mint in sorted(state.positions):
            if len(orders) >= budget:
                break
            if mint in self.sell_inflight:
                continue
            pos = self.book.get(mint)
            curve = state.curves.get(mint)
            if pos is None or curve is None or pos.entry_slot is None:
                continue
            gain = move_bps(curve.virtual_quote_reserves,
                            curve.virtual_token_reserves,
                            pos.entry_vq, pos.entry_vt)
            if gain is None:
                gain = 0
            if gain > pos.best_gain:
                pos.best_gain = gain
            held = now - pos.entry_slot

            panic = False
            leave = False
            if curve.complete:
                leave, panic = True, True
            elif gain >= 5_000:
                leave = True                       # take the wide target
            elif gain <= -2_000:
                leave, panic = True, True          # hard stop, no debate
            elif pos.best_gain >= 1_500 and gain <= pos.best_gain - 1_200:
                leave = True                       # trailing stop
            elif held >= 600:
                leave = True                       # absolute time stop
            elif held >= 300 and gain < 300:
                leave = True                       # stale: capital recycles
            if not leave:
                continue

            holding = state.positions[mint].token_amount
            amount = holding
            vq, vt = curve.virtual_quote_reserves, curve.virtual_token_reserves
            if vq > 0 and vt > 0 and curve.real_quote_reserves > 0:
                # Cap the sell notional at 95% of real quote reserves:
                # tokens * vq/vt <= cap  =>  tokens <= cap * vt / vq.
                cap = curve.real_quote_reserves * CAP_NUM // CAP_DEN
                amount = min(holding, cap * vt // vq)
            amount = max(1, min(holding, amount))
            orders.append({
                "side": "sell",
                "mint": mint,
                "token_amount": amount,
                "max_slippage_bps": PANIC_SLIPPAGE if panic else SELL_SLIPPAGE,
            })
            self.sell_inflight[mint] = now
        return orders

    # -- entries -------------------------------------------------------------
    def entry_orders(self, state, touched, budget, spent_locally):
        """Rank this batch's traded coins into lanes and spend carefully."""
        now = state.slot
        if budget <= 0 or self.entries_used >= MAX_ENTRIES:
            return []
        open_cost = sum(h.cost_lamports for h in state.positions.values())
        if state.cash + open_cost < self.capital - LOSS_BRAKE:
            return []                              # loss brake: buys halt

        elapsed = now - self.first_slot
        pace = TARGET_CLOSED * elapsed // WINDOW_SLOTS + PACE_SLACK
        progress = self.closed + len(state.positions) + len(self.buy_inflight)
        behind = progress < pace
        coverage_open = (behind and self.coverage_used < MAX_COVERAGE
                         and self.closed < TARGET_CLOSED)
        fallback_open = (coverage_open and self.fallback_used < MAX_FALLBACK
                         and elapsed >= FALLBACK_START
                         and pace - progress >= FALLBACK_GAP)
        room = MAX_POSITIONS - state.committed_position_count()
        if room <= 0:
            return []

        ranked = []
        for mint in touched:
            if (mint in self.tried or mint in state.positions
                    or mint in self.buy_inflight or mint in self.sell_inflight):
                continue
            w = self.watch.get(mint)
            curve = state.curves.get(mint)
            if w is None or curve is None or curve.complete:
                continue
            age = now - w.born
            real = curve.real_quote_reserves
            ret200 = self.lookback_bps(w, curve, now, 200)

            lane = None
            if (ret200 is not None and ret200 >= 15_000 and age <= 5_000
                    and real >= 7 * SOL):
                lane = 0                           # confirmed, deep, young
            elif coverage_open and ret200 is not None and ret200 >= 4_500 \
                    and real * 10 >= 13 * SOL:
                ret50 = self.lookback_bps(w, curve, now, 50)
                dip = move_bps(curve.virtual_quote_reserves,
                               curve.virtual_token_reserves,
                               w.peak_vq, w.peak_vt)
                if (ret50 is not None and ret50 >= 2_000
                        and dip is not None and dip >= -2_000):
                    lane = 1                       # smaller climb, still rising
            elif fallback_open and 90 <= age <= 600 \
                    and 2 * SOL <= real <= 8 * SOL and len(w.buyers) >= 3:
                lane = 2                           # young, traded, some breadth
            if lane is None:
                continue
            ranked.append((lane, -(ret200 or 0), age, mint))
        ranked.sort()

        orders = []
        fee = state.tx_fee_lamports()
        available = state.free_cash_lamports() - spent_locally
        for lane, _neg_ret, _age, mint in ranked:
            if len(orders) >= budget or room <= 0:
                break
            if self.entries_used >= MAX_ENTRIES:
                break
            if lane == 1 and self.coverage_used >= MAX_COVERAGE:
                continue
            if lane == 2 and self.fallback_used >= MAX_FALLBACK:
                continue
            stake = CORE_STAKE if lane == 0 else SMALL_STAKE
            cap = state.max_buy_lamports(mint) * CAP_NUM // CAP_DEN
            amount = min(stake, cap)
            if amount < MIN_ORDER:
                continue
            if available - amount - fee < CASH_FLOOR:
                continue
            orders.append({
                "side": "buy",
                "mint": mint,
                "quote_lamports": amount,
                "max_slippage_bps": BUY_SLIPPAGE,
            })
            available -= amount + fee
            room -= 1
            self.entries_used += 1
            if lane == 1:
                self.coverage_used += 1
            elif lane == 2:
                self.fallback_used += 1
            self.tried.add(mint)
            self.buy_inflight[mint] = lane
            self.book[mint] = Position(lane)
        return orders

    def prune_watch(self, state):
        """Forget old coins nobody holds; the tried set still bars re-entry."""
        now = state.slot
        if now % 64 != 0:
            return
        keep = set(self.book) | set(self.buy_inflight) \
            | set(self.sell_inflight) | set(state.positions)
        gone = [m for m, w in self.watch.items()
                if now - w.born > 6_000 and m not in keep]
        for mint in gone:
            del self.watch[mint]

    # -- one batch -------------------------------------------------------------
    def on_batch(self, state, batch):
        if self.first_slot is None:
            self.first_slot = state.slot
            self.capital = int(state.hello["capital"]["lamports"])
        touched, fresh = self.observe(batch)
        self.settle_fills(state, batch)

        sells = self.exit_orders(state, MAX_ORDERS)
        # Sells placed now also pay the transaction fee; charge it locally
        # so entry sizing sees the same free cash the harness will.
        spent = len(sells) * state.tx_fee_lamports()
        buys = self.entry_orders(state, touched,
                                 MAX_ORDERS - len(sells), spent)

        self.remember_prices(state, touched | fresh)
        self.prune_watch(state)
        return sells + buys


_bot = Bot()
makefun_bot.run(_bot.on_batch)
