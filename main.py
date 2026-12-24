"""Quiet Genesis, strict-core edition.

The idea is patience. A round trip on this harness costs roughly two
and a half percent in curve fees plus a transaction fee, and the bot
only learns the state at the end of each slot batch, after the first
buyers have already printed. Chasing a newborn's first spike means
buying its top and paying fees for the privilege. So the core tier
waits for proof: a young coin, at most 5000 slots old, whose price is
up at least 150% over the last 200 slots with at least 7 SOL of real
quote reserves behind it, staked at 0.08 SOL. Two minimum-size tiers
exist only to keep the distinct-coin guardrail on pace; they stay
silent while progress is ahead of pace. Exits are asymmetric, a wide
take-profit and stop, a trailing stop once a move is real, and time
stops that free a dead position's place. The hello message anchors
starting capital for the loss brake. Everything is integer arithmetic
over the batch stream, candidates are always sorted before orders are
placed, and no clock, environment, or randomness is consulted.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

# Pacing and budgets. Six hours is about 54000 slots; that figure only
# drives guardrail pacing, entries are bounded by the budget and brake.
WINDOW_SLOTS = 54_000
MAX_POSITIONS = 5
MAX_ORDERS_PER_BATCH = 16
MAX_ENTRIES = 52
MAX_COVERAGE = 20
MAX_FALLBACK = 14
TARGET_CLOSED = 24
PACE_SLACK = 4
FALLBACK_START_ELAPSED = 10_000
FALLBACK_PACE_GAP = 2

# Sizing in lamports.
CORE_SIZE = 80_000_000
COVERAGE_SIZE = 11_000_000
FALLBACK_SIZE = 11_000_000
MIN_ORDER = 10_500_000
CASH_RESERVE = 100_000_000
LOSS_BRAKE = 120_000_000
CAP_NUM = 95
CAP_DEN = 100

BUY_SLIPPAGE_BPS = 700
SELL_SLIPPAGE_BPS = 900
EMERGENCY_SLIPPAGE_BPS = 1_500

TAKE_PROFIT_BPS = 5_000
STOP_LOSS_BPS = -2_000
TRAILING_ARM_BPS = 1_500
TRAILING_GIVEBACK_BPS = 1_200
MAX_HOLD_SLOTS = 600
STALE_HOLD_SLOTS = 300
STALE_MIN_GAIN_BPS = 300

# Core: confirmed momentum only.
CORE_RET200_BPS = 15_000
CORE_MIN_REAL_QUOTE = 7_000_000_000
CORE_MAX_AGE = 5_000
# Coverage: weaker momentum, minimum size, behind pace only.
COVERAGE_RET200_BPS = 4_500
COVERAGE_RET50_BPS = 2_000
COVERAGE_MAX_DRAWDOWN_BPS = -2_000
COVERAGE_MIN_REAL_QUOTE = 1_300_000_000
# Fallback: young coins with reserves and buyers, clearly behind pace.
FALLBACK_MIN_AGE = 90
FALLBACK_MAX_AGE = 600
FALLBACK_MIN_REAL_QUOTE = 2_000_000_000
FALLBACK_MAX_REAL_QUOTE = 8_000_000_000
FALLBACK_MIN_BUYERS = 3

WATCH_TTL_SLOTS = 6_000
CLEANUP_EVERY_SLOTS = 64
PENDING_SELL_TIMEOUT = 8

_start_slot = None
_initial_cash = None
_last_cleanup_slot = None
# mint -> [created, first_vq, first_vt, trades, buyers, buy_flow,
#          sell_flow, price_hist, peak_vq, peak_vt]
_watch = {}
_entered = set()
_meta = {}
_pending_buy = {}
_pending_sell = {}
_closed = 0
_coverage_used = 0
_fallback_used = 0
_entries_sent = 0


def _int_field(event, *names):
    for name in names:
        value = event.get(name)
        if value is not None:
            return int(value)
    return 0


def _ratio_bps(numerator, denominator):
    if denominator <= 0:
        return 0
    return numerator * 10_000 // denominator - 10_000


def _ret_back_bps(row, curve, slot, back_slots):
    hist = row[7]
    target = slot - back_slots
    lo, hi = 0, len(hist)
    while lo < hi:
        mid = (lo + hi) // 2
        if hist[mid][0] <= target:
            lo = mid + 1
        else:
            hi = mid
    if lo == 0:
        return None
    ref = hist[lo - 1]
    now = curve.virtual_quote_reserves * ref[2]
    then = curve.virtual_token_reserves * ref[1]
    return _ratio_bps(now, then)


def _drawdown_bps(row, curve):
    now = curve.virtual_quote_reserves * row[9]
    peak = curve.virtual_token_reserves * row[8]
    return _ratio_bps(now, peak)


def _gain_bps(meta_row, curve):
    now = curve.virtual_quote_reserves * meta_row[2]
    entry = curve.virtual_token_reserves * meta_row[1]
    return _ratio_bps(now, entry)


def _ingest_events(state, batch):
    """Remember young coins; return mints that traded in this batch.

    Signals only change when a coin trades, so only touched mints are
    evaluated. Price history and the peak are recorded at batch end,
    matching what can actually be seen at decision time.
    """
    touched = []
    touched_set = set()
    for event in batch["events"]:
        kind = event.get("event")
        mint = event.get("mint")
        if not mint:
            continue
        if kind == "CreateEvent":
            if mint not in _watch:
                first_vq = _int_field(
                    event, "virtual_quote_reserves", "virtual_sol_reserves")
                first_vt = _int_field(event, "virtual_token_reserves")
                _watch[mint] = [int(event["slot"]), first_vq, first_vt, 0,
                                set(), 0, 0, [], first_vq, first_vt]
        elif kind == "TradeEvent":
            row = _watch.get(mint)
            if row is None:
                continue
            row[3] += 1
            amount = _int_field(event, "quote_amount", "sol_amount")
            if event.get("is_buy"):
                row[5] += amount
                user = event.get("user")
                if user:
                    row[4].add(user)
            else:
                row[6] += amount
            if mint not in touched_set:
                touched_set.add(mint)
                touched.append(mint)
    for mint in touched:
        row = _watch[mint]
        curve = state.curves.get(mint)
        if curve is None or curve.virtual_token_reserves <= 0:
            continue
        if curve.virtual_quote_reserves * row[9] > \
                row[8] * curve.virtual_token_reserves:
            row[8] = curve.virtual_quote_reserves
            row[9] = curve.virtual_token_reserves
        hist = row[7]
        hist.append([state.slot, curve.virtual_quote_reserves,
                     curve.virtual_token_reserves])
        cutoff = state.slot - 300
        drop = 0
        while drop + 1 < len(hist) and hist[drop + 1][0] <= cutoff:
            drop += 1
        if drop:
            del hist[:drop]
    return touched


def _reconcile(state, batch):
    """Fold fills and position changes into the bookkeeping.

    A rejected buy hands its budgets back and releases the coin. A
    filled buy is confirmed from the position change itself, which is
    also how harness closes show up.
    """
    global _closed, _coverage_used, _fallback_used, _entries_sent
    slot = state.slot
    for fill in batch["fills"]:
        if fill.get("status") in ("rejected", "failed"):
            mint = fill.get("mint")
            if fill.get("side") == "buy":
                pending = _pending_buy.pop(mint, None)
                if pending is not None:
                    _entered.discard(mint)
                    _entries_sent = max(0, _entries_sent - 1)
                    if pending[2] == 1:
                        _coverage_used = max(0, _coverage_used - 1)
                    elif pending[2] == 2:
                        _fallback_used = max(0, _fallback_used - 1)
            elif fill.get("side") == "sell":
                _pending_sell.pop(mint, None)
    for mint in list(_pending_buy):
        holding = state.positions.get(mint)
        before = _pending_buy[mint][1]
        if holding is not None and holding.token_amount > before:
            curve = state.curves.get(mint)
            if curve is not None and curve.virtual_token_reserves > 0:
                _meta[mint] = [slot, curve.virtual_quote_reserves,
                               curve.virtual_token_reserves, 0]
            del _pending_buy[mint]
    for mint in state.positions:
        if mint not in _meta and mint not in _pending_buy:
            curve = state.curves.get(mint)
            if curve is not None and curve.virtual_token_reserves > 0:
                _meta[mint] = [slot, curve.virtual_quote_reserves,
                               curve.virtual_token_reserves, 0]
    for mint in list(_pending_sell):
        sent_slot, before = _pending_sell[mint]
        holding = state.positions.get(mint)
        now_amount = holding.token_amount if holding is not None else 0
        if now_amount < before:
            del _pending_sell[mint]
            if now_amount == 0 and mint in _meta:
                del _meta[mint]
                _closed += 1
        elif slot - sent_slot > PENDING_SELL_TIMEOUT:
            del _pending_sell[mint]
    for mint in list(_meta):
        if mint not in state.positions and mint not in _pending_buy:
            del _meta[mint]
            _pending_sell.pop(mint, None)
            _closed += 1
    for mint, meta_row in _meta.items():
        curve = state.curves.get(mint)
        if curve is None or curve.virtual_token_reserves <= 0:
            continue
        gain = _gain_bps(meta_row, curve)
        if gain > meta_row[3]:
            meta_row[3] = gain



def _cleanup_watch(state):
    global _last_cleanup_slot
    if _last_cleanup_slot is not None and \
            state.slot - _last_cleanup_slot < CLEANUP_EVERY_SLOTS:
        return
    _last_cleanup_slot = state.slot
    for mint in list(_watch):
        row = _watch[mint]
        if state.slot - row[0] > WATCH_TTL_SLOTS and mint not in _meta \
                and mint not in _pending_buy and mint not in state.positions:
            del _watch[mint]


def _sell_amount(holding, curve):
    """Whole position, notional capped at 95% of real reserves."""
    amount = holding.token_amount
    if curve is None or curve.virtual_token_reserves <= 0 \
            or curve.virtual_quote_reserves <= 0:
        return amount
    cap_notional = curve.real_quote_reserves * CAP_NUM // CAP_DEN
    capped = cap_notional * curve.virtual_token_reserves // \
        curve.virtual_quote_reserves
    if capped < amount:
        amount = capped
    if amount < 1:
        amount = 1
    if amount > holding.token_amount:
        amount = holding.token_amount
    return amount


def _exit_orders(state, orders):
    """Queue exits before entries: target, stop, trail, or time.

    A completed curve and a stop loss are emergencies and get the
    wider slippage allowance. A position already waiting on a sell
    is never sold twice.
    """
    slot = state.slot
    for mint in sorted(state.positions):
        if len(orders) >= MAX_ORDERS_PER_BATCH:
            break
        if mint in _pending_sell:
            continue
        holding = state.positions[mint]
        curve = state.curves.get(mint)
        meta_row = _meta.get(mint)
        emergency = False
        should_exit = False
        if curve is not None and curve.complete:
            should_exit = True
            emergency = True
        elif meta_row is not None and curve is not None \
                and curve.virtual_token_reserves > 0:
            gain = _gain_bps(meta_row, curve)
            held = slot - meta_row[0]
            if gain >= TAKE_PROFIT_BPS:
                should_exit = True
            elif gain <= STOP_LOSS_BPS:
                should_exit = True
                emergency = True
            elif meta_row[3] >= TRAILING_ARM_BPS \
                    and gain <= meta_row[3] - TRAILING_GIVEBACK_BPS:
                should_exit = True
            elif held >= MAX_HOLD_SLOTS:
                should_exit = True
            elif held >= STALE_HOLD_SLOTS and gain < STALE_MIN_GAIN_BPS:
                should_exit = True
        if not should_exit:
            continue
        orders.append({
            "side": "sell",
            "mint": mint,
            "token_amount": _sell_amount(holding, curve),
            "max_slippage_bps": EMERGENCY_SLIPPAGE_BPS if emergency
            else SELL_SLIPPAGE_BPS,
        })
        _pending_sell[mint] = [slot, holding.token_amount]


def _candidates(state, elapsed, touched):
    """Rank qualifying touched mints by tier, strength, age, mint.

    Core always runs. Coverage and fallback wake only when closed
    plus open plus pending trails the guardrail pace, and fallback
    also needs a clear gap and some elapsed time, so a bot already
    on pace never dilutes itself with minimum-size entries.
    """
    pace = TARGET_CLOSED * elapsed // WINDOW_SLOTS + PACE_SLACK
    progress = _closed + len(state.positions) + len(_pending_buy)
    behind_pace = progress < pace
    coverage_open = behind_pace and _coverage_used < MAX_COVERAGE \
        and _closed < TARGET_CLOSED
    fallback_open = coverage_open and _fallback_used < MAX_FALLBACK \
        and elapsed >= FALLBACK_START_ELAPSED \
        and pace - progress >= FALLBACK_PACE_GAP
    found = []
    for mint in touched:
        if mint in _entered or mint in state.positions \
                or mint in _pending_buy:
            continue
        row = _watch.get(mint)
        curve = state.curves.get(mint)
        if row is None or curve is None or curve.complete:
            continue
        if curve.virtual_token_reserves <= 0 \
                or curve.virtual_quote_reserves <= 0:
            continue
        age = state.slot - row[0]
        if age < 0:
            continue
        ret200 = _ret_back_bps(row, curve, state.slot, 200)
        if ret200 is not None and ret200 >= CORE_RET200_BPS \
                and age <= CORE_MAX_AGE \
                and curve.real_quote_reserves >= CORE_MIN_REAL_QUOTE:
            found.append((0, -ret200, age, mint))
            continue
        if not coverage_open:
            continue
        if ret200 is not None and ret200 >= COVERAGE_RET200_BPS \
                and curve.real_quote_reserves \
                >= COVERAGE_MIN_REAL_QUOTE:
            ret50 = _ret_back_bps(row, curve, state.slot, 50)
            if ret50 is not None and ret50 >= COVERAGE_RET50_BPS \
                    and _drawdown_bps(row, curve) \
                    >= COVERAGE_MAX_DRAWDOWN_BPS:
                found.append((1, -ret200, age, mint))
                continue
        if fallback_open \
                and FALLBACK_MIN_AGE <= age <= FALLBACK_MAX_AGE \
                and FALLBACK_MIN_REAL_QUOTE \
                <= curve.real_quote_reserves \
                <= FALLBACK_MAX_REAL_QUOTE \
                and len(row[4]) >= FALLBACK_MIN_BUYERS:
            found.append((2, -(ret200 or 0), age, mint))
    found.sort()
    return found


def _entry_orders(state, orders, elapsed, touched):
    """Spend the entry budget on ranked candidates, brake permitting.

    Stake is capped at 95% of the harness maximum for the mint, a
    cash reserve is always kept back, and equity 0.12 SOL under the
    hello capital stops all new risk.
    """
    global _coverage_used, _fallback_used, _entries_sent
    if _entries_sent >= MAX_ENTRIES:
        return
    open_cost = sum(h.cost_lamports for h in state.positions.values())
    if _initial_cash is not None \
            and state.cash + open_cost <= _initial_cash - LOSS_BRAKE:
        return
    tx_fee = state.tx_fee_lamports()
    free = state.free_cash_lamports()
    slots_free = MAX_POSITIONS - state.committed_position_count()
    sizes = (CORE_SIZE, COVERAGE_SIZE, FALLBACK_SIZE)
    for tier, _neg_ret, _age, mint in _candidates(state, elapsed, touched):
        if slots_free <= 0 or len(orders) >= MAX_ORDERS_PER_BATCH:
            break
        if _entries_sent >= MAX_ENTRIES:
            break
        if tier == 1 and _coverage_used >= MAX_COVERAGE:
            continue
        if tier == 2 and _fallback_used >= MAX_FALLBACK:
            continue
        cap = state.max_buy_lamports(mint) * CAP_NUM // CAP_DEN
        amount = sizes[tier] if sizes[tier] < cap else cap
        if amount < MIN_ORDER:
            continue
        if free - amount - tx_fee < CASH_RESERVE:
            continue
        orders.append({
            "side": "buy",
            "mint": mint,
            "quote_lamports": amount,
            "max_slippage_bps": BUY_SLIPPAGE_BPS,
        })
        _entered.add(mint)
        _pending_buy[mint] = [state.slot, 0, tier]
        _entries_sent += 1
        if tier == 1:
            _coverage_used += 1
        elif tier == 2:
            _fallback_used += 1
        free -= amount + tx_fee
        slots_free -= 1


def on_batch(state, batch):
    """One slot batch in, one deterministic orders list out."""
    global _start_slot, _initial_cash
    if _start_slot is None:
        _start_slot = state.slot
        _initial_cash = int(state.hello["capital"]["lamports"])
    elapsed = state.slot - _start_slot
    if elapsed < 0:
        elapsed = 0
    touched = _ingest_events(state, batch)
    _reconcile(state, batch)
    _cleanup_watch(state)
    orders = []
    _exit_orders(state, orders)
    _entry_orders(state, orders, elapsed, touched)
    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
