"""
Per-tick evaluation of every strategy that has an enabled notification
config. Pure computation (no Qt, no network): reads the already-computed
per-row dicts the Live Master View builds each tick (see
screens/live_viewer.py's _update_cells_in_place, which already builds
all_dicts/sym_index/agg_cache for conditional-formatting colors — this
module reuses the exact same inputs), mutates services.strategy_alerts.
state_store, and returns a list of AlertEvent for the caller to actually
deliver (notifications + alert history are the caller's job — see
screens/live_viewer.py's wiring).

State machine per (strategy_id, symbol):
  no signal --(trigger true)--> pending --(trigger true continuously for
  debounce_minutes)--> open --(all Target metrics achieved, or a Stop
  Loss/Trailing Exit crossing)--> resolved (moved into alert history, entry
  removed from open_signals).

Only one pending/open signal per (strategy_id, symbol) at a time — a trigger
firing again for a symbol that already has one is ignored until it resolves.
"""

import copy
import uuid
from datetime import datetime, timedelta

from services.strategy_alerts import messages, state_store
from services.strategy_alerts.models import (
    ALERT_MODE_INTRADAY,
    DIRECTION_BUY,
    EVENT_ENTRY,
    EVENT_INTRADAY_CLOSE,
    EVENT_REPEAT,
    EVENT_STOP_OUT,
    EVENT_TARGET,
    EVENT_TRADE_CANCELLED,
    RESOLUTION_INTRADAY_CLOSED,
    RESOLUTION_TRADE_CANCELLED,
    ROLE_STOP_LOSS,
    ROLE_TARGET,
    ROLE_TRAILING_EXIT,
    AlertEvent,
)
from services.strategy_engine import SYMBOL_COLUMN, evaluate, evaluate_condition

_PRICE_COLUMN = "Current"
_HIGH_COLUMN = "High"
_LOW_COLUMN = "Low"


_PREV_HIGH_COLUMN = "P.High"
_PREV_LOW_COLUMN = "P.Low"


def _day_high_low(row: dict) -> tuple:
    """(High, Low) of the row — or (None, None) while the feed still shows
    the PREVIOUS session's range (issue #168: right after 09:15 the broker
    feed's High/Low can lag a tick or two, so a 09:17 signal recorded
    yesterday's high as "high of the day"; once stored, max() kept it and
    hid every real high below it for the rest of the day). Stale when High
    and Low both equal P.High/P.Low, or when the live price sits outside
    them."""
    high = _to_float(row.get(_HIGH_COLUMN))
    low = _to_float(row.get(_LOW_COLUMN))
    if high is None or low is None:
        return high, low
    prev_high = _to_float(row.get(_PREV_HIGH_COLUMN))
    prev_low = _to_float(row.get(_PREV_LOW_COLUMN))
    if prev_high is not None and prev_low is not None and high == prev_high and low == prev_low:
        return None, None
    price = _to_float(row.get(_PRICE_COLUMN))
    if price is not None and (price > high or price < low):
        return None, None
    return high, low


def _to_float(value) -> float | None:
    try:
        if value is None or value == "":
            return None
        return float(value)
    except (TypeError, ValueError):
        return None


def _find_metric_config(config: dict, metric_id: str) -> dict | None:
    for m in config.get("metrics", []):
        if m.get("id") == metric_id:
            return m
    return None


def _elapsed_str(start: datetime, end: datetime) -> str:
    minutes = max(0, int((end - start).total_seconds() // 60))
    return f"{minutes} minute{'s' if minutes != 1 else ''}"


def evaluate_tick(
    strategies: list,
    configs: dict,
    all_dicts: list,
    sym_index: dict | None = None,
    agg_cache: dict | None = None,
    now: datetime | None = None,
    day_history: dict | None = None,
    own_values: dict | None = None,
) -> list[AlertEvent]:
    """Evaluate every enabled notification config against this tick's rows.
    ``own_values`` (services.strategy_engine.strategy_own_column_values) —
    {strategy_id: per-row {column: value}}, parallel to ``all_dicts`` —
    overlays each strategy's OWN column values on the row before its trigger/
    metrics are evaluated, so a column name shared by several strategies
    resolves to this strategy's value, not whichever came last (#169).
    ``strategies`` is the full active-strategy list (same shape as passed to
    strategy_engine.apply_strategies) — used to skip configs whose strategy
    is no longer active. ``configs`` is
    strategy_alerts.config_store.load_configs()'s result. ``day_history``,
    forwarded to every evaluate()/evaluate_condition() call, resolves _DAYS
    historic aggregate functions in a trigger condition/metric/risk:reward
    formula — see services.strategy_engine.evaluate()'s docstring; the
    caller (screens/live_viewer.py) precomputes it on its own cadence, not
    once per tick. Returns events in the order they were detected; callers
    deliver them and persist alert history."""
    now = now or datetime.now()
    if agg_cache is None:
        agg_cache = {}
    events: list[AlertEvent] = []

    strategies_by_id = {s["id"]: s for s in strategies if s.get("active")}
    for strategy_id, config in configs.items():
        if not config.get("enabled"):
            continue
        strategy = strategies_by_id.get(strategy_id)
        if strategy is None:
            continue
        events.extend(
            _evaluate_strategy(strategy, config, all_dicts, sym_index, agg_cache,
                               now, day_history,
                               own_rows=(own_values or {}).get(strategy_id))
        )
    return events


def _evaluate_strategy(
    strategy: dict, config: dict, all_dicts: list, sym_index: dict | None,
    agg_cache: dict, now: datetime, day_history: dict | None = None,
    own_rows: list | None = None,
) -> list[AlertEvent]:
    events: list[AlertEvent] = []
    condition_tokens = config.get("trigger_condition", [])
    if not condition_tokens:
        return events

    strategy_id = strategy["id"]
    strategy_name = strategy.get("name", "")
    direction = config.get("direction", DIRECTION_BUY)
    debounce_minutes = config.get("debounce_minutes", 2)
    open_signals = state_store.get_open_signals()

    if own_rows is not None and len(own_rows) != len(all_dicts):
        own_rows = None
    for i, row in enumerate(all_dicts):
        if own_rows is not None:
            row = {**row, **own_rows[i]}
        symbol = row.get(SYMBOL_COLUMN)
        if not symbol:
            continue
        key = state_store.signal_key(strategy_id, symbol)
        signal = open_signals.get(key)
        is_true = evaluate_condition(
            condition_tokens, row, all_dicts, agg_cache=agg_cache,
            sym_index=sym_index, day_history=day_history,
        )

        if signal is None:
            if state_store.is_cooling_down(key):
                # Resolved (target achieved / stopped out) last time we saw
                # it, and the trigger hasn't gone false since — don't start
                # a new signal for what's still the same continuous move.
                # Once it finally does go false, this key is fully rearmed.
                if not is_true:
                    state_store.clear_cooldown(key)
                continue
            if is_true:
                state_store.set_open_signal(
                    key,
                    {
                        "state": "pending",
                        "strategy_id": strategy_id,
                        "strategy_name": strategy_name,
                        "symbol": symbol,
                        "direction": direction,
                        "first_true_at": now.isoformat(),
                    },
                    force_flush=True,
                )
            continue

        if signal.get("state") == "pending":
            if not is_true:
                state_store.clear_open_signal(key)
                continue
            first_true_at = datetime.fromisoformat(signal["first_true_at"])
            if now - first_true_at >= timedelta(minutes=debounce_minutes):
                events.append(
                    _fire_entry(
                        strategy, config, row, all_dicts, sym_index, agg_cache,
                        symbol, direction, now, key, day_history,
                        active_since=signal.get("first_true_at"),
                    )
                )
            continue

        if signal.get("state") == "open":
            events.extend(
                _update_open_signal(
                    config, signal, row, all_dicts, sym_index, agg_cache, now, key,
                    day_history,
                )
            )

    return events


def _fire_entry(
    strategy: dict, config: dict, row: dict, all_dicts: list, sym_index, agg_cache,
    symbol: str, direction: str, now: datetime, key: str, day_history: dict | None = None,
    active_since: str | None = None,
) -> AlertEvent:
    entry_price = _to_float(row.get(_PRICE_COLUMN))
    metrics_state: dict = {}
    for m in config.get("metrics", []):
        value = evaluate(
            m.get("formula", []), row, all_dicts, agg_cache=agg_cache,
            sym_index=sym_index, day_history=day_history,
        )
        entry = {"name": m.get("name", ""), "role": m.get("role"), "value": _to_float(value)}
        if m.get("role") == ROLE_TARGET:
            entry["achieved"] = False
            entry["achieved_at"] = None
        metrics_state[m["id"]] = entry

    risk_reward = None
    rr_cfg = config.get("risk_reward")
    if rr_cfg:
        numerator = _to_float(
            evaluate(rr_cfg.get("numerator", []), row, all_dicts, agg_cache=agg_cache,
                    sym_index=sym_index, day_history=day_history)
        )
        denominator = _to_float(
            evaluate(rr_cfg.get("denominator", []), row, all_dicts, agg_cache=agg_cache,
                    sym_index=sym_index, day_history=day_history)
        )
        ratio = (numerator / denominator) if (numerator is not None and denominator) else None
        risk_reward = {"numerator": numerator, "denominator": denominator, "ratio": ratio}

    high, low = _day_high_low(row)
    # Until the feed shows today's range, the day's High/Low so far is the
    # entry price itself (#168).
    if high is None:
        high = entry_price
    if low is None:
        low = entry_price

    signal = {
        # A stable id, assigned exactly once here (entry is the first
        # notification-worthy transition — see backend_sync.py) and carried
        # unchanged through every later mutation of this same signal dict,
        # including once it's moved into alert history on resolve. Lets the
        # backend sync (services/strategy_alerts/backend_sync.py) upsert the
        # SAME durable row on every subsequent Target/Stop-out update
        # instead of creating a new one each time.
        "id": str(uuid.uuid4()),
        "state": "open",
        "strategy_id": strategy["id"],
        "strategy_name": strategy.get("name", ""),
        "symbol": symbol,
        "sector": row.get("Sector"),
        "direction": direction,
        "entry_time": now.isoformat(),
        "entry_price": entry_price,
        "metrics": metrics_state,
        "risk_reward": risk_reward,
        "score": config.get("score"),
        "last_price": entry_price,
        "last_tick_time": now.isoformat(),
        # The row's day High/Low — includes prices from BEFORE the signal
        # fired (e.g. a 09:20 high on a 12:49 signal).
        "running_high": high,
        "running_low": low,
        # Issue #127: the high/low made AFTER the signal — starts at the
        # entry price, then follows every later tick (see
        # _update_after_signal_extremes). Lets the report and Live Alerts
        # tell "high of the day" apart from "high after the signal".
        "high_after_signal": entry_price,
        "low_after_signal": entry_price,
        # When the trigger condition first turned true (the "pending" start,
        # before the debounce) — "active since" on Live Alerts (#127).
        "active_since": active_since or now.isoformat(),
        # The row's High/Low as of the previous tick — see _new_extremes.
        "last_seen_high": high,
        "last_seen_low": low,
    }

    # Issue #32: a Target/Stop Loss on the wrong side of the entry price for
    # this direction can never be legitimately traded — resolve straight to
    # "cancelled" instead of tracking this as a normal open signal (which
    # would otherwise report it "Achieved"/stopped-out on this very tick,
    # since the hit test is already trivially satisfied). See
    # _invalid_metrics' own docstring.
    invalid = _invalid_metrics(direction, entry_price, metrics_state)
    if invalid:
        signal["resolved_at"] = now.isoformat()
        signal["resolution"] = RESOLUTION_TRADE_CANCELLED
        state_store.append_alert_history(signal)
        # The caller (_evaluate_strategy) got here via the *pending* branch
        # of open_signals[key] — that placeholder ("state": "pending", no
        # resolution) is still sitting there and must be cleared, exactly
        # like _update_open_signal's own resolve path does for an "open"
        # signal, or every following tick would keep finding a non-None
        # (stale, still-"pending") entry for this key and never reach the
        # `signal is None` branch that both re-evaluates the trigger fresh
        # and checks the cooldown set below — silently reproducing this
        # exact same "Trade Cancelled" event on every single tick instead
        # of firing once and then going quiet.
        state_store.clear_open_signal(key)
        # Same rationale as _update_open_signal's own resolve path — don't
        # let this symbol/strategy immediately re-fire into a brand new
        # signal while the trigger condition (very likely still true right
        # now) hasn't gone false even once yet.
        state_store.set_cooldown(key)

        event = AlertEvent(
            kind=EVENT_TRADE_CANCELLED, strategy_id=strategy["id"], strategy_name=strategy.get("name", ""),
            symbol=symbol, timestamp=now, payload=dict(signal),
        )
        event.payload["invalid_metrics"] = invalid
        event.payload["title"] = messages.render_title(event)
        event.payload["message"] = messages.render_message(event)
        event.payload["_signal"] = copy.deepcopy(signal)
        return event

    state_store.set_open_signal(key, signal, force_flush=True)

    event = AlertEvent(
        kind=EVENT_ENTRY, strategy_id=strategy["id"], strategy_name=strategy.get("name", ""),
        symbol=symbol, timestamp=now, payload=dict(signal),
    )
    event.payload["title"] = messages.render_title(event)
    event.payload["message"] = messages.render_message(event)
    # A deep, point-in-time copy — see _update_open_signal's comment on why
    # a shallow dict(signal) risks a later-in-tick mutation leaking into an
    # earlier event's snapshot (not a risk for entry specifically, since it
    # only ever fires once per signal, but kept uniform across all three
    # event kinds so callers (screens/live_viewer.py's backend push) have
    # one consistent shape regardless of which kind fired).
    event.payload["_signal"] = copy.deepcopy(signal)
    return event


def _invalid_metrics(direction: str, entry_price: float | None, metrics: dict) -> list[dict]:
    """Targets/Stop Losses frozen at entry (see _fire_entry) that sit on the
    wrong side of the entry price for this signal's own direction — issue
    #32. A BUY target must be above entry (and its stop loss below); a SELL
    target must be below entry (and its stop loss above). Otherwise
    _update_open_signal's own "hit" test (price >= target for BUY, <= for
    SELL, and the mirror for stop loss) is already satisfied on the very
    first tick after entry, silently reporting a trade that could never
    have been legitimately entered and exited as if it played out
    successfully (the reported repro: a SELL with both targets ABOVE the
    173.78 entry price, both marked "Achieved" at the same timestamp as the
    signal itself).

    trailing_exit is deliberately excluded — it's re-evaluated fresh every
    tick (see _update_open_signal), not frozen at entry, so "wrong side at
    entry" doesn't mean the same thing for it. entry_price being
    unparseable (None) skips the check entirely — nothing to compare
    against, same "blank rather than crash" convention as everywhere else
    in this module.
    """
    if entry_price is None:
        return []
    invalid = []
    for m in metrics.values():
        role = m.get("role")
        value = m.get("value")
        if role not in (ROLE_TARGET, ROLE_STOP_LOSS) or value is None:
            continue
        if role == ROLE_TARGET:
            bad = value <= entry_price if direction == DIRECTION_BUY else value >= entry_price
        else:  # ROLE_STOP_LOSS
            bad = value >= entry_price if direction == DIRECTION_BUY else value <= entry_price
        if bad:
            invalid.append({"name": m.get("name", ""), "role": role, "value": value})
    return invalid


def _pct_move(entry_price, extreme) -> float | None:
    if entry_price in (None, 0) or extreme is None:
        return None
    return (extreme - entry_price) / entry_price * 100


def _new_extremes(signal: dict, high, low) -> tuple:
    """(new_high, new_low) — a High/Low the stock printed SINCE the previous
    tick (None when the row's High/Low didn't move). Target / stop-loss hits
    are judged on these as well as on the tick price (issue #95): ticks are
    samples, so a spike through a target or the stop-loss between two polls
    never showed in the price column, and the alert stayed open although the
    day's High/Low plainly crossed the level.

    Only an extreme that moved after the last tick counts — the row's day
    High/Low also contains prices from BEFORE the signal fired, which must
    not achieve a target the trade never saw. The baseline (last_seen_*) is
    refreshed every tick, so a new trading day (High/Low restart) re-baselines
    harmlessly; a signal saved before this field existed baselines on its
    first tick."""
    new_high = new_low = None
    seen_high, seen_low = signal.get("last_seen_high"), signal.get("last_seen_low")
    if high is not None:
        if seen_high is not None and high > seen_high:
            new_high = high
        signal["last_seen_high"] = high
    if low is not None:
        if seen_low is not None and low < seen_low:
            new_low = low
        signal["last_seen_low"] = low
    return new_high, new_low


def _update_after_signal_extremes(signal: dict, price, new_high, new_low) -> None:
    """high_after_signal/low_after_signal (#127): the tick price and any new
    High/Low the row printed since the previous tick (_new_extremes — only
    ever prices after the signal fired). A signal opened before this field
    existed starts from its entry price."""
    for key, extremes, pick in (("high_after_signal", (price, new_high), max),
                                ("low_after_signal", (price, new_low), min)):
        values = [v for v in (signal.get(key), *extremes) if v is not None]
        if signal.get(key) is None and signal.get("entry_price") is not None:
            values.append(signal["entry_price"])
        if values:
            signal[key] = pick(values)


def _update_open_signal(
    config: dict, signal: dict, row: dict, all_dicts: list, sym_index, agg_cache,
    now: datetime, key: str, day_history: dict | None = None,
) -> list[AlertEvent]:
    events: list[AlertEvent] = []
    price = _to_float(row.get(_PRICE_COLUMN))
    high, low = _day_high_low(row)
    new_high, new_low = _new_extremes(signal, high, low)
    _update_after_signal_extremes(signal, price, new_high, new_low)
    if price is not None:
        # Latest live price + when it was seen — the Fuku Live Report's
        # "Current" (a signal otherwise only stores entry/high/low).
        signal["last_price"] = price
        signal["last_tick_time"] = now.isoformat()
    if high is not None:
        signal["running_high"] = max(signal.get("running_high"), high) if signal.get("running_high") is not None else high
    if low is not None:
        signal["running_low"] = min(signal.get("running_low"), low) if signal.get("running_low") is not None else low

    direction = signal.get("direction", DIRECTION_BUY)
    entry_time = datetime.fromisoformat(signal["entry_time"])
    strategy_id = signal["strategy_id"]
    strategy_name = signal["strategy_name"]
    symbol = signal["symbol"]
    stopped_out = False

    # Re-evaluate trailing_exit metrics fresh every tick — they're expected
    # to move as price moves, unlike Stop Loss/Target which are frozen at entry.
    for metric_id, m in signal["metrics"].items():
        if m.get("role") != ROLE_TRAILING_EXIT:
            continue
        cfg_metric = _find_metric_config(config, metric_id)
        if cfg_metric is None:
            continue
        m["value"] = _to_float(
            evaluate(cfg_metric.get("formula", []), row, all_dicts, agg_cache=agg_cache,
                    sym_index=sym_index, day_history=day_history)
        )

    # Backfill Stop Loss / Target metrics that couldn't be resolved at entry
    # (issue #34): a metric whose formula references a strategy column that
    # depends on day-history — e.g. [Target 1] = [Close] + [ATR] * 0.618,
    # where [ATR] resolves through AVG_DAYS/VALUE_DAYS_AGO — evaluates to
    # None on any tick where that history isn't loaded yet (app just
    # started, market just opened). The entry then froze a permanent blank
    # while the Live Master View grid filled in seconds later. Retry each
    # tick until it yields a real number, then leave it frozen like every
    # other entry-time value. A metric that already has a value is never
    # recomputed — Stop Loss / Target stay fixed once set.
    for metric_id, m in signal["metrics"].items():
        if m.get("role") not in (ROLE_STOP_LOSS, ROLE_TARGET) or m.get("value") is not None:
            continue
        cfg_metric = _find_metric_config(config, metric_id)
        if cfg_metric is None:
            continue
        backfilled = _to_float(
            evaluate(cfg_metric.get("formula", []), row, all_dicts, agg_cache=agg_cache,
                    sym_index=sym_index, day_history=day_history)
        )
        if backfilled is not None:
            m["value"] = backfilled

    # Issue #43: repeat alerts — re-notify this still-open signal whenever
    # repeat_condition re-triggers (edge-triggered, same "armed" idiom
    # state_store's cooldown set uses at the top-level entry/resolve boundary
    # — fires once per false->true edge, not once per tick it stays true),
    # gated by repeat_min_gap_minutes so a condition that stays true for many
    # consecutive ticks (e.g. "% change increasing") can't refire every tick —
    # see this module's own docstring / the plan behind issue #43 for why
    # that floor exists (the alert-email spam-filtering lesson).
    if config.get("repeat_enabled") and config.get("repeat_condition"):
        repeat_is_true = evaluate_condition(
            config["repeat_condition"], row, all_dicts, agg_cache=agg_cache,
            sym_index=sym_index, day_history=day_history,
        )
        if repeat_is_true and signal.get("repeat_armed", True):
            last_repeat_at = signal.get("last_repeat_at")
            gap = timedelta(minutes=config.get("repeat_min_gap_minutes", 5))
            if last_repeat_at is None or now - datetime.fromisoformat(last_repeat_at) >= gap:
                signal["last_repeat_at"] = now.isoformat()
                signal["repeat_armed"] = False
                event = AlertEvent(
                    kind=EVENT_REPEAT, strategy_id=strategy_id, strategy_name=strategy_name,
                    symbol=symbol, timestamp=now,
                    payload={
                        "direction": direction, "sector": signal.get("sector"),
                        "price": price, "time": now, "entry_time": signal.get("entry_time"),
                        "metrics": signal["metrics"],
                    },
                )
                event.payload["title"] = messages.render_title(event)
                event.payload["message"] = messages.render_message(event)
                # Deliberately NO "_signal" key here — see this module's
                # docstring: a repeat never changes the signal's state, so
                # backend_sync.sync_event (which no-ops without "_signal")
                # correctly never fires a network call for it.
                events.append(event)
        elif not repeat_is_true:
            signal["repeat_armed"] = True

    stop_fill = None   # set when the stop-loss was hit only by a High/Low between ticks
    if price is not None or new_high is not None or new_low is not None:
        # The extreme a target / stop-loss is also tested against: a BUY's
        # target is above entry (the High matters), its stop below (the Low).
        up_extreme = new_high if direction == DIRECTION_BUY else new_low     # towards the targets
        down_extreme = new_low if direction == DIRECTION_BUY else new_high   # towards the stop

        def _crossed(level, by_price, extreme, upward: bool) -> bool:
            if upward:   # BUY target / SELL stop-loss: price must rise to the level
                return (price is not None and by_price(price, level)) or (
                    extreme is not None and extreme >= level)
            return (price is not None and by_price(price, level)) or (extreme is not None and extreme <= level)

        for metric_id, m in signal["metrics"].items():
            if m.get("role") != ROLE_TARGET or m.get("achieved") or m.get("value") is None:
                continue
            if direction == DIRECTION_BUY:
                hit = _crossed(m["value"], lambda p, v: p >= v, up_extreme, upward=True)
            else:
                hit = _crossed(m["value"], lambda p, v: p <= v, up_extreme, upward=False)
            if not hit:
                continue
            m["achieved"] = True
            m["achieved_at"] = now.isoformat()
            # Hit between ticks: report the level itself, not a price that
            # hadn't reached it at this tick.
            by_price = price is not None and (
                price >= m["value"] if direction == DIRECTION_BUY else price <= m["value"])
            event = AlertEvent(
                kind=EVENT_TARGET, strategy_id=strategy_id, strategy_name=strategy_name,
                symbol=symbol, timestamp=now,
                payload={
                    "metric_name": m["name"], "price": price if by_price else m["value"],
                    "achieved_at": now, "elapsed": _elapsed_str(entry_time, now),
                },
            )
            event.payload["title"] = messages.render_title(event)
            event.payload["message"] = messages.render_message(event)
            events.append(event)

        for metric_id, m in signal["metrics"].items():
            if m.get("role") not in (ROLE_STOP_LOSS, ROLE_TRAILING_EXIT) or m.get("value") is None:
                continue
            by_price = price is not None and (
                price <= m["value"] if direction == DIRECTION_BUY else price >= m["value"])
            # Only the frozen stop-loss is also tested against a High/Low
            # printed between ticks; a trailing exit is re-evaluated each tick
            # against the current price, so an old extreme says nothing about it.
            by_extreme = (m.get("role") == ROLE_STOP_LOSS and down_extreme is not None and (
                down_extreme <= m["value"] if direction == DIRECTION_BUY else down_extreme >= m["value"]))
            if not (by_price or by_extreme):
                continue
            stopped_out = True
            if not by_price:
                stop_fill = m["value"]
            event = AlertEvent(
                kind=EVENT_STOP_OUT, strategy_id=strategy_id, strategy_name=strategy_name,
                symbol=symbol, timestamp=now,
                payload={
                    "metric_name": m["name"], "price": price if by_price else m["value"], "time": now,
                    "running_high": signal.get("running_high"), "running_low": signal.get("running_low"),
                    "pct_move": _pct_move(
                        signal.get("entry_price"),
                        signal.get("running_high") if direction == DIRECTION_BUY else signal.get("running_low"),
                    ),
                },
            )
            event.payload["title"] = messages.render_title(event)
            event.payload["message"] = messages.render_message(event)
            events.append(event)
            break

    targets = [m for m in signal["metrics"].values() if m.get("role") == ROLE_TARGET]
    all_targets_hit = bool(targets) and all(m.get("achieved") for m in targets)

    if stopped_out or all_targets_hit:
        signal["resolved_at"] = now.isoformat()
        signal["resolution"] = "stopped_out" if stopped_out else "all_targets_achieved"
        # Reports needs a real exit price to compute directional % yield —
        # this tick's own price IS the fill this signal resolved on (the
        # target-hit/stop-out checks above compared this same `price`
        # against each metric's threshold). Mirrors close_intraday_signals'
        # own "Current price as the exit" below. None only if this tick's
        # row had no parseable price at all (see `price = _to_float(...)`
        # above) — reports fall back to the target/SL threshold value then.
        signal["exit_price"] = stop_fill if stop_fill is not None else price
        state_store.append_alert_history(signal)
        state_store.clear_open_signal(key)
        # Don't let this symbol/strategy re-arm into a brand new signal
        # while its trigger is still sitting true — very often exactly why
        # it resolved in the first place (e.g. still above the breakout
        # level that got it in). See state_store.py's cooldown docs.
        state_store.set_cooldown(key)
    else:
        state_store.set_open_signal(key, signal, force_flush=bool(events))

    if events:
        # ONE deepcopy of the FINAL post-mutation state (including
        # resolved_at/resolution if this tick resolved it), attached to
        # every event produced this call — all of them describe the same
        # (strategy_id, symbol) signal, and taking the snapshot only now
        # (rather than at each event's own construction point above) is
        # what lets a target event that happens to be the one completing
        # all_targets_hit still carry the resolved state, not a stale
        # still-open one. A shallow dict(signal) would be unsafe for the
        # SAME reason noted where target events are built above (shared
        # nested "metrics"/"risk_reward" dict objects); nothing mutates
        # `signal` again after this point, so sharing one copy across every
        # event here (rather than one deepcopy per event) is safe.
        snapshot = copy.deepcopy(signal)
        for event in events:
            # EVENT_REPEAT deliberately excluded — see its own construction
            # above: a repeat never changes the signal's state, so it must
            # stay without a "_signal" key or backend_sync.sync_event would
            # push a pointless duplicate "open" upsert for every repeat.
            if event.kind == EVENT_REPEAT:
                continue
            event.payload["_signal"] = snapshot

    return events


def close_intraday_signals(
    strategies: list, configs: dict, all_dicts: list, now: datetime,
) -> list[AlertEvent]:
    """Issue #43: force-resolve every OPEN signal belonging to an "intraday"
    alert_mode strategy, using this tick's own row data for the exit price —
    called exactly once per day, right as the alert window closes (see
    services.strategy_alerts.alert_schedule.should_close_intraday_now; the
    one caller, screens.live_viewer.LiveViewerWindow._run_strategy_alert_checks,
    checks that BEFORE its own should_run_now() gate, since by definition the
    window has just closed). A merely-PENDING signal for an intraday strategy
    is dropped silently instead (no history entry, no notification) — it
    never became a real alert, and letting it survive to tomorrow would fire
    an entry the instant the market reopens with its debounce window already
    satisfied purely by elapsed wall-clock time, which isn't what "intraday"
    means. Positional-mode signals (the default), and any signal whose
    strategy has since been deleted/disabled (config missing), are left
    completely untouched — same as any other tick.

    ``strategies``/``configs`` match evaluate_tick's own params. ``all_dicts``
    is this tick's already-computed rows (same data evaluate_tick itself
    reads) — used only to look up each signal's symbol's current row for its
    exit price, not to re-evaluate any condition."""
    events: list[AlertEvent] = []
    row_by_symbol = {row.get(SYMBOL_COLUMN): row for row in all_dicts}
    open_signals = state_store.get_open_signals()

    for key, signal in list(open_signals.items()):
        config = configs.get(signal.get("strategy_id"))
        if not config or config.get("alert_mode") != ALERT_MODE_INTRADAY:
            continue

        if signal.get("state") == "pending":
            state_store.clear_open_signal(key)
            continue

        if signal.get("state") != "open":
            continue

        row = row_by_symbol.get(signal.get("symbol"))
        exit_price = _to_float(row.get(_PRICE_COLUMN)) if row else None

        signal["resolved_at"] = now.isoformat()
        signal["resolution"] = RESOLUTION_INTRADAY_CLOSED
        signal["exit_price"] = exit_price
        state_store.append_alert_history(signal)
        state_store.clear_open_signal(key)
        # Same rationale as every other resolve path in this module — don't
        # let this symbol/strategy immediately re-arm into a brand new
        # signal while its trigger is very possibly still sitting true.
        state_store.set_cooldown(key)

        event = AlertEvent(
            kind=EVENT_INTRADAY_CLOSE, strategy_id=signal["strategy_id"],
            strategy_name=signal.get("strategy_name", ""), symbol=signal["symbol"], timestamp=now,
            payload={
                "exit_price": exit_price, "time": now,
                "entry_price": signal.get("entry_price"), "entry_time": signal.get("entry_time"),
                "direction": signal.get("direction"),
            },
        )
        event.payload["title"] = messages.render_title(event)
        event.payload["message"] = messages.render_message(event)
        event.payload["_signal"] = copy.deepcopy(signal)
        events.append(event)

    return events
