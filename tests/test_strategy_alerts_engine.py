from datetime import datetime, timedelta

from services.strategy_alerts import state_store
from services.strategy_alerts.engine import close_intraday_signals, evaluate_tick
from services.strategy_alerts.models import (
    EVENT_ENTRY,
    EVENT_INTRADAY_CLOSE,
    EVENT_REPEAT,
    EVENT_STOP_OUT,
    EVENT_TARGET,
    EVENT_TRADE_CANCELLED,
    new_metric,
    new_notification_config,
)

STRATEGY = {"id": "strat-1", "name": "PWHBUY", "active": True, "columns": []}
T0 = datetime(2026, 8, 3, 9, 30, 0)


def _num(v):
    return {"type": "num", "value": str(v)}


def _col(name):
    return {"type": "col", "value": name}


def _gt_condition(col_name, threshold):
    return [_col(col_name), {"type": "op", "value": ">"}, _num(threshold)]


def _row(signal=0, price=100, high=None, low=None, symbol="INFY", change=0):
    return {
        "Scrip Name": symbol,
        "Signal": signal,
        "Current": price,
        "High": high if high is not None else price,
        "Low": low if low is not None else price,
        "Change": change,
    }


def _make_config(debounce_minutes=2, stop_loss=95, target=110, direction="BUY"):
    cfg = new_notification_config()
    cfg["enabled"] = True
    cfg["direction"] = direction
    cfg["debounce_minutes"] = debounce_minutes
    cfg["trigger_condition"] = _gt_condition("Signal", 0)
    cfg["metrics"] = [
        new_metric("Stop Loss", "stop_loss", [_num(stop_loss)]),
        new_metric("Target 1", "target", [_num(target)]),
    ]
    return cfg


def test_no_events_when_condition_never_true():
    configs = {"strat-1": _make_config()}
    events = evaluate_tick([STRATEGY], configs, [_row(signal=0)], now=T0)
    assert events == []
    assert state_store.get_open_signals() == {}


def test_disabled_config_is_skipped():
    cfg = _make_config()
    cfg["enabled"] = False
    events = evaluate_tick([STRATEGY], {"strat-1": cfg}, [_row(signal=1)], now=T0)
    assert events == []
    assert state_store.get_open_signals() == {}


def test_condition_true_starts_pending_without_firing():
    configs = {"strat-1": _make_config(debounce_minutes=2)}
    events = evaluate_tick([STRATEGY], configs, [_row(signal=1)], now=T0)

    assert events == []
    signals = state_store.get_open_signals()
    assert len(signals) == 1
    signal = next(iter(signals.values()))
    assert signal["state"] == "pending"


def test_condition_false_before_debounce_clears_pending():
    configs = {"strat-1": _make_config(debounce_minutes=2)}
    evaluate_tick([STRATEGY], configs, [_row(signal=1)], now=T0)
    evaluate_tick([STRATEGY], configs, [_row(signal=0)], now=T0 + timedelta(minutes=1))

    assert state_store.get_open_signals() == {}


def test_condition_true_through_debounce_fires_entry():
    configs = {"strat-1": _make_config(debounce_minutes=2, stop_loss=95, target=110)}
    evaluate_tick([STRATEGY], configs, [_row(signal=1, price=100)], now=T0)
    events = evaluate_tick(
        [STRATEGY], configs, [_row(signal=1, price=101)], now=T0 + timedelta(minutes=3)
    )

    assert len(events) == 1
    event = events[0]
    assert event.kind == EVENT_ENTRY
    assert event.symbol == "INFY"
    assert event.payload["entry_price"] == 101
    assert event.payload["metrics"]
    stop_loss = next(m for m in event.payload["metrics"].values() if m["role"] == "stop_loss")
    assert stop_loss["value"] == 95
    assert "title" in event.payload and "message" in event.payload

    signals = state_store.get_open_signals()
    assert len(signals) == 1
    assert next(iter(signals.values()))["state"] == "open"


def test_duplicate_trigger_while_open_is_ignored():
    configs = {"strat-1": _make_config(debounce_minutes=2)}
    evaluate_tick([STRATEGY], configs, [_row(signal=1, price=100)], now=T0)
    evaluate_tick([STRATEGY], configs, [_row(signal=1, price=100)], now=T0 + timedelta(minutes=3))
    # Signal is now "open" — the trigger firing again for the same symbol
    # must not create a second pending/open entry.
    events = evaluate_tick(
        [STRATEGY], configs, [_row(signal=1, price=100)], now=T0 + timedelta(minutes=4)
    )

    assert events == []
    assert len(state_store.get_open_signals()) == 1


def test_target_hit_emits_event_and_stays_open_until_resolved():
    configs = {"strat-1": _make_config(debounce_minutes=2, stop_loss=95, target=110)}
    evaluate_tick([STRATEGY], configs, [_row(signal=1, price=100)], now=T0)
    evaluate_tick([STRATEGY], configs, [_row(signal=1, price=100)], now=T0 + timedelta(minutes=3))

    events = evaluate_tick(
        [STRATEGY], configs, [_row(signal=1, price=111, high=111)],
        now=T0 + timedelta(minutes=5),
    )

    assert len(events) == 1
    assert events[0].kind == EVENT_TARGET
    assert events[0].payload["metric_name"] == "Target 1"
    # Only one Target metric exists and it's now achieved -> signal resolves.
    assert state_store.get_open_signals() == {}
    history = state_store.get_alert_history()
    assert len(history) == 1
    assert history[0]["resolution"] == "all_targets_achieved"
    # Reports needs a real exit price for directional % yield — this tick's
    # own price (the one that crossed the target) is the fill.
    assert history[0]["exit_price"] == 111


def test_stop_loss_hit_resolves_as_stopped_out():
    configs = {"strat-1": _make_config(debounce_minutes=2, stop_loss=95, target=110)}
    evaluate_tick([STRATEGY], configs, [_row(signal=1, price=100)], now=T0)
    evaluate_tick([STRATEGY], configs, [_row(signal=1, price=100)], now=T0 + timedelta(minutes=3))

    events = evaluate_tick(
        [STRATEGY], configs, [_row(signal=1, price=94, low=94)],
        now=T0 + timedelta(minutes=5),
    )

    assert len(events) == 1
    assert events[0].kind == EVENT_STOP_OUT
    assert events[0].payload["metric_name"] == "Stop Loss"
    assert state_store.get_open_signals() == {}
    history = state_store.get_alert_history()
    assert history[0]["resolution"] == "stopped_out"
    # Reports needs a real exit price for directional % yield — this tick's
    # own price (the one that crossed the stop loss) is the fill.
    assert history[0]["exit_price"] == 94


def test_sell_direction_inverts_target_and_stop_loss_crossings():
    configs = {
        "strat-1": _make_config(debounce_minutes=2, stop_loss=105, target=90, direction="SELL")
    }
    evaluate_tick([STRATEGY], configs, [_row(signal=1, price=100)], now=T0)
    evaluate_tick([STRATEGY], configs, [_row(signal=1, price=100)], now=T0 + timedelta(minutes=3))

    # For a SELL, price dropping to/below target is a win.
    events = evaluate_tick(
        [STRATEGY], configs, [_row(signal=1, price=89, low=89)],
        now=T0 + timedelta(minutes=5),
    )
    assert len(events) == 1
    assert events[0].kind == EVENT_TARGET


def test_running_high_low_tracked_while_open():
    configs = {"strat-1": _make_config(debounce_minutes=2, stop_loss=50, target=200)}
    evaluate_tick([STRATEGY], configs, [_row(signal=1, price=100)], now=T0)
    evaluate_tick([STRATEGY], configs, [_row(signal=1, price=100)], now=T0 + timedelta(minutes=3))

    evaluate_tick(
        [STRATEGY], configs, [_row(signal=1, price=120, high=120, low=95)],
        now=T0 + timedelta(minutes=4),
    )

    signal = next(iter(state_store.get_open_signals().values()))
    assert signal["running_high"] == 120
    assert signal["running_low"] == 95


def test_target_value_none_at_entry_is_backfilled_on_a_later_tick():
    # Issue #34: a Target/Stop Loss metric whose formula references a
    # strategy column that isn't populated yet (e.g. [Target 1] depending
    # on ATR, which needs day-history still loading at market open) freezes
    # a permanent blank at entry. It must retry each tick and lock in the
    # value once the referenced column resolves.
    cfg = new_notification_config()
    cfg["enabled"] = True
    cfg["direction"] = "BUY"
    cfg["debounce_minutes"] = 0
    cfg["trigger_condition"] = _gt_condition("Signal", 0)
    cfg["metrics"] = [
        new_metric("Stop Loss", "stop_loss", [_num(90)]),
        new_metric("Target 1", "target", [_col("ATR Target")]),
    ]
    configs = {"strat-1": cfg}

    def row(price, atr_target=None):
        r = _row(signal=1, price=price)
        if atr_target is not None:
            r["ATR Target"] = atr_target
        return r

    # Entry fires while the "ATR Target" column is still blank.
    evaluate_tick([STRATEGY], configs, [row(100)], now=T0)
    events = evaluate_tick([STRATEGY], configs, [row(100)], now=T0 + timedelta(minutes=1))
    assert events[0].kind == EVENT_ENTRY
    target = next(m for m in events[0].payload["metrics"].values() if m["role"] == "target")
    assert target["value"] is None

    signal = next(iter(state_store.get_open_signals().values()))
    assert signal["metrics"][target_id_of(signal)]["value"] is None

    # Next tick: the column now has a value -> the frozen target backfills.
    evaluate_tick([STRATEGY], configs, [row(101, atr_target=115)], now=T0 + timedelta(minutes=2))
    signal = next(iter(state_store.get_open_signals().values()))
    assert signal["metrics"][target_id_of(signal)]["value"] == 115

    # And it stays frozen even if the column drifts afterwards.
    evaluate_tick([STRATEGY], configs, [row(102, atr_target=118)], now=T0 + timedelta(minutes=3))
    signal = next(iter(state_store.get_open_signals().values()))
    assert signal["metrics"][target_id_of(signal)]["value"] == 115


def target_id_of(signal):
    return next(mid for mid, m in signal["metrics"].items() if m["role"] == "target")


def test_multiple_targets_fire_subsequent_notifications_one_per_hit():
    # Matches the spreadsheet's "Target 1 / Target 2 / Target 3" fields:
    # each is its own metric, each gets its own follow-up notification when
    # crossed, and the signal only resolves once ALL of them are achieved —
    # not on the first one.
    cfg = new_notification_config()
    cfg["enabled"] = True
    cfg["direction"] = "BUY"
    cfg["debounce_minutes"] = 0
    cfg["trigger_condition"] = _gt_condition("Signal", 0)
    cfg["metrics"] = [
        new_metric("Stop Loss", "stop_loss", [_num(90)]),
        new_metric("Target 1", "target", [_num(110)]),
        new_metric("Target 2", "target", [_num(120)]),
        new_metric("Target 3", "target", [_num(130)]),
    ]
    configs = {"strat-1": cfg}

    evaluate_tick([STRATEGY], configs, [_row(signal=1, price=100)], now=T0)
    events = evaluate_tick([STRATEGY], configs, [_row(signal=1, price=100)], now=T0 + timedelta(minutes=1))
    assert len(events) == 1 and events[0].kind == EVENT_ENTRY

    # Target 1 hit — one notification, signal stays open (2 targets left).
    events = evaluate_tick(
        [STRATEGY], configs, [_row(signal=1, price=111, high=111)], now=T0 + timedelta(minutes=2),
    )
    assert len(events) == 1
    assert events[0].kind == EVENT_TARGET
    assert events[0].payload["metric_name"] == "Target 1"
    assert state_store.get_open_signals()  # still open
    assert state_store.get_alert_history() == []  # not resolved yet

    # Target 2 hit — a second, distinct notification, still open (1 target left).
    events = evaluate_tick(
        [STRATEGY], configs, [_row(signal=1, price=121, high=121)], now=T0 + timedelta(minutes=3),
    )
    assert len(events) == 1
    assert events[0].kind == EVENT_TARGET
    assert events[0].payload["metric_name"] == "Target 2"
    assert state_store.get_open_signals()
    assert state_store.get_alert_history() == []

    # Target 3 hit — final notification, and only now does it resolve.
    events = evaluate_tick(
        [STRATEGY], configs, [_row(signal=1, price=131, high=131)], now=T0 + timedelta(minutes=4),
    )
    assert len(events) == 1
    assert events[0].kind == EVENT_TARGET
    assert events[0].payload["metric_name"] == "Target 3"
    assert state_store.get_open_signals() == {}
    history = state_store.get_alert_history()
    assert len(history) == 1
    assert history[0]["resolution"] == "all_targets_achieved"
    achieved_names = {m["name"] for m in history[0]["metrics"].values() if m.get("achieved")}
    assert achieved_names == {"Target 1", "Target 2", "Target 3"}


def test_multiple_targets_hit_in_the_same_tick_both_notify():
    # A price gap can clear more than one target level in a single tick —
    # both should still be reported, not just the first.
    cfg = new_notification_config()
    cfg["enabled"] = True
    cfg["direction"] = "BUY"
    cfg["debounce_minutes"] = 0
    cfg["trigger_condition"] = _gt_condition("Signal", 0)
    cfg["metrics"] = [
        new_metric("Target 1", "target", [_num(110)]),
        new_metric("Target 2", "target", [_num(120)]),
    ]
    configs = {"strat-1": cfg}

    evaluate_tick([STRATEGY], configs, [_row(signal=1, price=100)], now=T0)
    evaluate_tick([STRATEGY], configs, [_row(signal=1, price=100)], now=T0 + timedelta(minutes=1))

    events = evaluate_tick(
        [STRATEGY], configs, [_row(signal=1, price=125, high=125)], now=T0 + timedelta(minutes=2),
    )

    assert len(events) == 2
    assert {e.payload["metric_name"] for e in events} == {"Target 1", "Target 2"}
    assert state_store.get_open_signals() == {}
    assert state_store.get_alert_history()[0]["resolution"] == "all_targets_achieved"


# ── Cooldown after resolution ─────────────────────────────────────────────────
# A signal resolving (target achieved or stopped out) while its trigger is
# STILL true — very often exactly why it resolved, e.g. price is still above
# the breakout level that triggered entry in the first place — must not
# immediately start a brand new pending→open→resolved cycle for what is
# really the same one continuous price move.

def test_resolved_target_does_not_immediately_restart_while_condition_still_true():
    configs = {"strat-1": _make_config(debounce_minutes=0, stop_loss=95, target=110)}
    evaluate_tick([STRATEGY], configs, [_row(signal=1, price=100)], now=T0)                 # pending
    evaluate_tick([STRATEGY], configs, [_row(signal=1, price=100)], now=T0 + timedelta(minutes=1))  # entry
    events = evaluate_tick(
        [STRATEGY], configs, [_row(signal=1, price=111, high=111)], now=T0 + timedelta(minutes=2),
    )
    assert events and events[0].kind == EVENT_TARGET
    assert state_store.get_open_signals() == {}

    # Trigger ("Signal" > 0) is still true — price hasn't dropped. Without
    # the cooldown, this tick would start a brand new pending signal.
    events = evaluate_tick(
        [STRATEGY], configs, [_row(signal=1, price=111, high=111)], now=T0 + timedelta(minutes=3),
    )
    assert events == []
    assert state_store.get_open_signals() == {}


def test_resolved_stop_out_does_not_immediately_restart_while_condition_still_true():
    configs = {"strat-1": _make_config(debounce_minutes=0, stop_loss=95, target=110)}
    evaluate_tick([STRATEGY], configs, [_row(signal=1, price=100)], now=T0)
    evaluate_tick([STRATEGY], configs, [_row(signal=1, price=100)], now=T0 + timedelta(minutes=1))
    events = evaluate_tick(
        [STRATEGY], configs, [_row(signal=1, price=94, low=94)], now=T0 + timedelta(minutes=2),
    )
    assert events and events[0].kind == EVENT_STOP_OUT

    events = evaluate_tick(
        [STRATEGY], configs, [_row(signal=1, price=94, low=94)], now=T0 + timedelta(minutes=3),
    )
    assert events == []
    assert state_store.get_open_signals() == {}


def test_cooldown_clears_once_condition_goes_false_and_rearms_on_next_true():
    configs = {"strat-1": _make_config(debounce_minutes=0, stop_loss=95, target=110)}
    evaluate_tick([STRATEGY], configs, [_row(signal=1, price=100)], now=T0)
    evaluate_tick([STRATEGY], configs, [_row(signal=1, price=100)], now=T0 + timedelta(minutes=1))
    events = evaluate_tick(
        [STRATEGY], configs, [_row(signal=1, price=111, high=111)], now=T0 + timedelta(minutes=2),
    )
    assert events and events[0].kind == EVENT_TARGET

    # Condition goes false — cooldown clears, but that alone doesn't start
    # anything (nothing is true yet).
    events = evaluate_tick(
        [STRATEGY], configs, [_row(signal=0, price=105)], now=T0 + timedelta(minutes=3),
    )
    assert events == []
    assert state_store.get_open_signals() == {}

    # A genuinely new true is a legitimate new signal — must fire normally.
    events = evaluate_tick(
        [STRATEGY], configs, [_row(signal=1, price=100)], now=T0 + timedelta(minutes=4),
    )
    assert events == []   # debounce_minutes=0 still needs to see it true on a later tick
    signals = state_store.get_open_signals()
    assert len(signals) == 1
    assert next(iter(signals.values()))["state"] == "pending"


# ── Backend-sync snapshot (event.payload["_signal"]) ────────────────────────
# See services/strategy_alerts/backend_sync.py: every entry/target/stop_out
# event carries a full point-in-time copy of the signal under "_signal", used
# to push a durable backend record. These tests are about engine.py's own
# contract for that snapshot, not the actual network push.

def test_entry_event_has_stable_id_and_full_signal_snapshot():
    configs = {"strat-1": _make_config(debounce_minutes=2, stop_loss=95, target=110)}
    evaluate_tick([STRATEGY], configs, [_row(signal=1, price=100)], now=T0)
    events = evaluate_tick(
        [STRATEGY], configs, [_row(signal=1, price=101)], now=T0 + timedelta(minutes=3)
    )

    event = events[0]
    signal = event.payload["_signal"]
    assert signal["id"]   # a real, non-empty id was assigned
    assert signal["state"] == "open"
    assert signal["symbol"] == "INFY"
    assert signal["entry_price"] == 101


def test_signal_id_stays_the_same_across_entry_and_resolve():
    configs = {"strat-1": _make_config(debounce_minutes=0, stop_loss=95, target=110)}
    evaluate_tick([STRATEGY], configs, [_row(signal=1, price=100)], now=T0)
    entry_events = evaluate_tick(
        [STRATEGY], configs, [_row(signal=1, price=100)], now=T0 + timedelta(minutes=1)
    )
    entry_id = entry_events[0].payload["_signal"]["id"]

    stop_out_events = evaluate_tick(
        [STRATEGY], configs, [_row(signal=1, price=94, low=94)], now=T0 + timedelta(minutes=2),
    )
    assert stop_out_events[0].payload["_signal"]["id"] == entry_id


def test_stop_out_event_snapshot_includes_resolution_and_resolved_at():
    configs = {"strat-1": _make_config(debounce_minutes=0, stop_loss=95, target=110)}
    evaluate_tick([STRATEGY], configs, [_row(signal=1, price=100)], now=T0)
    evaluate_tick([STRATEGY], configs, [_row(signal=1, price=100)], now=T0 + timedelta(minutes=1))
    events = evaluate_tick(
        [STRATEGY], configs, [_row(signal=1, price=94, low=94)], now=T0 + timedelta(minutes=2),
    )

    signal = events[0].payload["_signal"]
    assert signal["resolution"] == "stopped_out"
    assert signal["resolved_at"]


def test_last_of_multiple_targets_snapshot_reflects_final_resolved_state_not_stale():
    # Regression guard: several targets achieving on the SAME tick must each
    # get their OWN correct snapshot — a shallow dict(signal) would let a
    # later target's "achieved" flip leak into an earlier target's already-
    # captured snapshot, since both share the same nested "metrics" dict.
    cfg = new_notification_config()
    cfg["enabled"] = True
    cfg["direction"] = "BUY"
    cfg["debounce_minutes"] = 0
    cfg["trigger_condition"] = _gt_condition("Signal", 0)
    cfg["metrics"] = [
        new_metric("Target 1", "target", [_num(110)]),
        new_metric("Target 2", "target", [_num(120)]),
    ]
    configs = {"strat-1": cfg}

    evaluate_tick([STRATEGY], configs, [_row(signal=1, price=100)], now=T0)
    evaluate_tick([STRATEGY], configs, [_row(signal=1, price=100)], now=T0 + timedelta(minutes=1))

    events = evaluate_tick(
        [STRATEGY], configs, [_row(signal=1, price=125, high=125)], now=T0 + timedelta(minutes=2),
    )
    assert len(events) == 2

    # Both events resolved the SAME tick (all targets hit) — both snapshots
    # must show the fully-resolved state, not just the one built later.
    for event in events:
        signal = event.payload["_signal"]
        assert signal["resolution"] == "all_targets_achieved"
        achieved = {m["name"] for m in signal["metrics"].values() if m.get("achieved")}
        assert achieved == {"Target 1", "Target 2"}


def test_cooldown_is_per_symbol_not_per_strategy():
    configs = {"strat-1": _make_config(debounce_minutes=0, stop_loss=95, target=110)}
    evaluate_tick([STRATEGY], configs, [_row(signal=1, price=100, symbol="INFY")], now=T0)
    evaluate_tick(
        [STRATEGY], configs, [_row(signal=1, price=100, symbol="INFY")],
        now=T0 + timedelta(minutes=1),
    )
    events = evaluate_tick(
        [STRATEGY], configs,
        [_row(signal=1, price=111, high=111, symbol="INFY")],
        now=T0 + timedelta(minutes=2),
    )
    assert events and events[0].kind == EVENT_TARGET

    # A different stock hitting the same strategy's trigger is unaffected —
    # INFY's cooldown must not block TCS.
    events = evaluate_tick(
        [STRATEGY], configs, [_row(signal=1, price=100, symbol="TCS")],
        now=T0 + timedelta(minutes=3),
    )
    assert events == []
    signals = state_store.get_open_signals()
    assert len(signals) == 1


# ── Trade Cancelled: a Target/Stop Loss on the wrong side of the entry
# price for the signal's own direction (issue #32) — that trade could never
# have been legitimately taken, so it must resolve straight to
# "trade_cancelled" instead of being tracked as a normal open signal (which
# would otherwise report a Target/Stop Loss "hit" on this very first tick,
# since the price comparison is already trivially satisfied). ──────────────

def test_sell_target_above_entry_cancels_trade_not_achieves_it():
    """Direct repro of issue #32's report: a SELL signal whose Target sits
    ABOVE the entry price (should be BELOW, for a short) must not be
    reported as "Targets Achieved" the instant it opens."""
    configs = {
        "strat-1": _make_config(debounce_minutes=0, stop_loss=110, target=105, direction="SELL")
    }
    evaluate_tick([STRATEGY], configs, [_row(signal=1, price=100)], now=T0)
    events = evaluate_tick(
        [STRATEGY], configs, [_row(signal=1, price=100)], now=T0 + timedelta(minutes=1),
    )

    assert len(events) == 1
    event = events[0]
    assert event.kind == EVENT_TRADE_CANCELLED
    assert event.payload["resolution"] == "trade_cancelled"
    assert event.payload["invalid_metrics"] == [{"name": "Target 1", "role": "target", "value": 105}]
    assert "title" in event.payload and "message" in event.payload

    # Never tracked as a live signal, and no Target/Stop-out event either.
    assert state_store.get_open_signals() == {}
    history = state_store.get_alert_history()
    assert len(history) == 1
    assert history[0]["resolution"] == "trade_cancelled"
    assert history[0]["entry_price"] == 100
    assert history[0]["metrics"]   # target/stop-loss values kept for the detail view


def test_buy_target_below_entry_cancels_trade():
    configs = {"strat-1": _make_config(debounce_minutes=0, stop_loss=90, target=95)}  # target < entry (100)
    evaluate_tick([STRATEGY], configs, [_row(signal=1, price=100)], now=T0)
    events = evaluate_tick(
        [STRATEGY], configs, [_row(signal=1, price=100)], now=T0 + timedelta(minutes=1),
    )

    assert len(events) == 1
    assert events[0].kind == EVENT_TRADE_CANCELLED
    assert state_store.get_open_signals() == {}


def test_buy_target_equal_to_entry_also_cancels():
    """A zero-distance target (== entry, not just on the wrong side of it)
    is equally nonsensical — "achieved" the instant price is quoted at
    all."""
    configs = {"strat-1": _make_config(debounce_minutes=0, stop_loss=90, target=100)}
    evaluate_tick([STRATEGY], configs, [_row(signal=1, price=100)], now=T0)
    events = evaluate_tick(
        [STRATEGY], configs, [_row(signal=1, price=100)], now=T0 + timedelta(minutes=1),
    )
    assert events[0].kind == EVENT_TRADE_CANCELLED


def test_buy_stop_loss_above_entry_cancels_trade():
    """A BUY's Stop Loss must sit below entry — one placed above it would
    "stop out" immediately too, the mirror-image of the target bug."""
    configs = {"strat-1": _make_config(debounce_minutes=0, stop_loss=105, target=110)}  # SL > entry (100)
    evaluate_tick([STRATEGY], configs, [_row(signal=1, price=100)], now=T0)
    events = evaluate_tick(
        [STRATEGY], configs, [_row(signal=1, price=100)], now=T0 + timedelta(minutes=1),
    )

    assert len(events) == 1
    assert events[0].kind == EVENT_TRADE_CANCELLED
    assert events[0].payload["invalid_metrics"] == [{"name": "Stop Loss", "role": "stop_loss", "value": 105}]
    assert state_store.get_open_signals() == {}


def test_sell_stop_loss_below_entry_cancels_trade():
    configs = {
        "strat-1": _make_config(debounce_minutes=0, stop_loss=95, target=90, direction="SELL")
    }  # SL < entry (100), should be above for a SELL
    evaluate_tick([STRATEGY], configs, [_row(signal=1, price=100)], now=T0)
    events = evaluate_tick(
        [STRATEGY], configs, [_row(signal=1, price=100)], now=T0 + timedelta(minutes=1),
    )
    assert events[0].kind == EVENT_TRADE_CANCELLED


def test_valid_buy_setup_is_never_cancelled():
    """Regression guard: a normal, correctly-placed BUY (target above
    entry, stop loss below) must still open as a real tracked signal —
    this is the exact shape test_condition_true_through_debounce_fires_
    entry already covers, repeated here as a direct neighbor of the
    cancellation tests so the boundary is obvious at a glance."""
    configs = {"strat-1": _make_config(debounce_minutes=0, stop_loss=95, target=110)}
    evaluate_tick([STRATEGY], configs, [_row(signal=1, price=100)], now=T0)
    events = evaluate_tick(
        [STRATEGY], configs, [_row(signal=1, price=100)], now=T0 + timedelta(minutes=1),
    )
    assert events[0].kind == EVENT_ENTRY
    assert len(state_store.get_open_signals()) == 1


def test_entry_price_unparseable_skips_cancellation_check():
    """No entry price to compare against — proceeds as a normal open
    signal rather than refusing to ever open (same "can't evaluate, don't
    crash or falsely block" convention as everywhere else in this module)."""
    configs = {"strat-1": _make_config(debounce_minutes=0, stop_loss=105, target=95)}  # would be invalid...
    row_no_price = _row(signal=1, price=100)
    row_no_price["Current"] = None   # ...but entry_price can't be determined here
    evaluate_tick([STRATEGY], configs, [row_no_price], now=T0)
    events = evaluate_tick(
        [STRATEGY], configs, [row_no_price], now=T0 + timedelta(minutes=1),
    )
    assert events[0].kind == EVENT_ENTRY


def test_cancelled_trade_does_not_immediately_restart_while_condition_still_true():
    """Same cooldown rule as a resolved Target/Stop-out — otherwise a
    strategy with a permanently-misconfigured Target would fire a fresh
    "Trade Cancelled" notification every single tick for as long as the
    trigger condition stays true."""
    configs = {"strat-1": _make_config(debounce_minutes=0, stop_loss=90, target=95)}  # invalid target
    evaluate_tick([STRATEGY], configs, [_row(signal=1, price=100)], now=T0)
    events = evaluate_tick(
        [STRATEGY], configs, [_row(signal=1, price=100)], now=T0 + timedelta(minutes=1),
    )
    assert events[0].kind == EVENT_TRADE_CANCELLED

    events = evaluate_tick(
        [STRATEGY], configs, [_row(signal=1, price=100)], now=T0 + timedelta(minutes=2),
    )
    assert events == []
    assert state_store.get_open_signals() == {}


# ── Repeat Alerts (issue #43) ─────────────────────────────────────────────

def _make_open_config(**kwargs):
    """A config already driven open by T0+3min, for repeat-alert tests to
    build on without re-deriving the pending->open dance each time."""
    configs = {"strat-1": _make_config(debounce_minutes=2, **kwargs)}
    evaluate_tick([STRATEGY], configs, [_row(signal=1, price=100)], now=T0)
    evaluate_tick([STRATEGY], configs, [_row(signal=1, price=100)], now=T0 + timedelta(minutes=3))
    assert next(iter(state_store.get_open_signals().values()))["state"] == "open"
    return configs


def test_repeat_disabled_by_default_no_repeat_event():
    configs = _make_open_config()
    configs["strat-1"]["repeat_condition"] = _gt_condition("Change", 0)
    # repeat_enabled left at its default (False)
    events = evaluate_tick(
        [STRATEGY], configs, [_row(signal=1, price=100, change=1)], now=T0 + timedelta(minutes=4),
    )
    assert not any(e.kind == EVENT_REPEAT for e in events)


def test_repeat_fires_on_true_edge_then_stays_quiet_while_still_true():
    configs = _make_open_config()
    configs["strat-1"]["repeat_enabled"] = True
    configs["strat-1"]["repeat_condition"] = _gt_condition("Change", 0)
    configs["strat-1"]["repeat_min_gap_minutes"] = 5

    events = evaluate_tick(
        [STRATEGY], configs, [_row(signal=1, price=101, change=1)], now=T0 + timedelta(minutes=4),
    )
    repeats = [e for e in events if e.kind == EVENT_REPEAT]
    assert len(repeats) == 1
    assert repeats[0].symbol == "INFY"
    assert "title" in repeats[0].payload and "message" in repeats[0].payload
    # Never synced to the backend — a repeat doesn't change signal state.
    assert "_signal" not in repeats[0].payload

    # Condition stays continuously true, well within the min gap — must not
    # refire every tick.
    events = evaluate_tick(
        [STRATEGY], configs, [_row(signal=1, price=101, change=1)], now=T0 + timedelta(minutes=4, seconds=30),
    )
    assert not any(e.kind == EVENT_REPEAT for e in events)


def test_repeat_min_gap_blocks_immediate_refire_after_rearming():
    configs = _make_open_config()
    configs["strat-1"]["repeat_enabled"] = True
    configs["strat-1"]["repeat_condition"] = _gt_condition("Change", 0)
    configs["strat-1"]["repeat_min_gap_minutes"] = 5

    evaluate_tick(
        [STRATEGY], configs, [_row(signal=1, price=101, change=1)], now=T0 + timedelta(minutes=4),
    )
    # Goes false (rearms) then true again just 1 minute later — inside the
    # 5-minute floor, so this edge must NOT refire yet.
    evaluate_tick(
        [STRATEGY], configs, [_row(signal=1, price=101, change=0)], now=T0 + timedelta(minutes=4, seconds=30),
    )
    events = evaluate_tick(
        [STRATEGY], configs, [_row(signal=1, price=101, change=1)], now=T0 + timedelta(minutes=5),
    )
    assert not any(e.kind == EVENT_REPEAT for e in events)


def test_repeat_fires_again_once_condition_re_edges_past_the_gap():
    configs = _make_open_config()
    configs["strat-1"]["repeat_enabled"] = True
    configs["strat-1"]["repeat_condition"] = _gt_condition("Change", 0)
    configs["strat-1"]["repeat_min_gap_minutes"] = 5

    evaluate_tick(
        [STRATEGY], configs, [_row(signal=1, price=101, change=1)], now=T0 + timedelta(minutes=4),
    )
    evaluate_tick(
        [STRATEGY], configs, [_row(signal=1, price=101, change=0)], now=T0 + timedelta(minutes=6),
    )
    events = evaluate_tick(
        [STRATEGY], configs, [_row(signal=1, price=101, change=1)], now=T0 + timedelta(minutes=10),
    )
    assert len([e for e in events if e.kind == EVENT_REPEAT]) == 1


# ── Intraday close (issue #43) ────────────────────────────────────────────

def _open_signal_row_lookup(price=105):
    return [_row(signal=1, price=price)]


def test_close_intraday_signals_resolves_open_signal_with_exit_price():
    configs = _make_open_config()
    configs["strat-1"]["alert_mode"] = "intraday"

    events = close_intraday_signals(
        [STRATEGY], configs, _open_signal_row_lookup(price=105), T0 + timedelta(hours=6),
    )

    assert len(events) == 1
    event = events[0]
    assert event.kind == EVENT_INTRADAY_CLOSE
    assert event.symbol == "INFY"
    assert event.payload["exit_price"] == 105
    assert "_signal" in event.payload   # DOES sync — real state change

    assert state_store.get_open_signals() == {}
    history = state_store.get_alert_history()
    assert history[-1]["resolution"] == "intraday_closed"
    assert history[-1]["exit_price"] == 105


def test_close_intraday_signals_clears_pending_signal_silently():
    configs = {"strat-1": _make_config(debounce_minutes=2)}
    configs["strat-1"]["alert_mode"] = "intraday"
    evaluate_tick([STRATEGY], configs, [_row(signal=1, price=100)], now=T0)
    assert next(iter(state_store.get_open_signals().values()))["state"] == "pending"

    events = close_intraday_signals(
        [STRATEGY], configs, _open_signal_row_lookup(), T0 + timedelta(hours=6),
    )

    assert events == []   # no notification for a signal that never confirmed
    assert state_store.get_open_signals() == {}
    assert state_store.get_alert_history() == []   # not a real alert — no history entry


def test_close_intraday_signals_leaves_positional_signal_untouched():
    configs = _make_open_config()   # alert_mode defaults to "positional"

    events = close_intraday_signals(
        [STRATEGY], configs, _open_signal_row_lookup(), T0 + timedelta(hours=6),
    )

    assert events == []
    signals = state_store.get_open_signals()
    assert len(signals) == 1
    assert next(iter(signals.values()))["state"] == "open"


def test_close_intraday_signals_ignores_signal_with_no_matching_config():
    _make_open_config()

    events = close_intraday_signals(
        [STRATEGY], {}, _open_signal_row_lookup(), T0 + timedelta(hours=6),
    )

    assert events == []
    assert len(state_store.get_open_signals()) == 1


# ── #95: targets / stop-loss crossed between two ticks ──────────────────────

def _open_buy(stop_loss=95, target=110, entry=100, high=None, low=None, direction="BUY"):
    cfg = _make_config(debounce_minutes=0, stop_loss=stop_loss, target=target, direction=direction)
    configs = {"strat-1": cfg}
    evaluate_tick([STRATEGY], configs, [_row(signal=1, price=entry, high=high, low=low)], now=T0)
    evaluate_tick([STRATEGY], configs, [_row(signal=1, price=entry, high=high, low=low)], now=T0 + timedelta(seconds=1))
    assert next(iter(state_store.get_open_signals().values()))["state"] == "open"
    return configs


def test_target_is_achieved_when_a_new_high_crosses_it_between_ticks():
    configs = _open_buy(target=110)
    # the tick price (105) never reached 110 but the day's High did (spike)
    events = evaluate_tick([STRATEGY], configs, [_row(signal=1, price=105, high=112, low=100)],
                           now=T0 + timedelta(minutes=5))
    kinds = [e.kind for e in events]
    assert kinds == [EVENT_TARGET]
    assert events[0].payload["price"] == 110                 # the level itself, not the 105 tick
    assert events[0].payload["_signal"]["resolution"] == "all_targets_achieved"
    assert state_store.get_open_signals() == {}


def test_high_printed_before_the_signal_does_not_achieve_a_target():
    """The row's day High includes the minutes before entry — it must not count."""
    configs = _open_buy(target=110, high=120, low=99)        # day High is already 120 at entry
    events = evaluate_tick([STRATEGY], configs, [_row(signal=1, price=105, high=120, low=99)],
                           now=T0 + timedelta(minutes=5))
    assert events == []
    assert next(iter(state_store.get_open_signals().values()))["state"] == "open"


def test_stop_loss_is_hit_when_a_new_low_crosses_it_between_ticks_and_exits_at_the_stop():
    configs = _open_buy(stop_loss=95, target=130)
    events = evaluate_tick([STRATEGY], configs, [_row(signal=1, price=99, high=101, low=93)],
                           now=T0 + timedelta(minutes=5))
    assert [e.kind for e in events] == [EVENT_STOP_OUT]
    assert events[0].payload["price"] == 95
    history = state_store.get_alert_history()
    assert history[-1]["resolution"] == "stopped_out"
    assert history[-1]["exit_price"] == 95                    # filled at the stop, not at the 99 tick
    assert state_store.get_open_signals() == {}


def test_gap_through_the_stop_still_exits_at_the_tick_price():
    configs = _open_buy(stop_loss=95, target=130)
    events = evaluate_tick([STRATEGY], configs, [_row(signal=1, price=90, high=100, low=90)],
                           now=T0 + timedelta(minutes=5))
    assert [e.kind for e in events] == [EVENT_STOP_OUT]
    assert state_store.get_alert_history()[-1]["exit_price"] == 90


def test_sell_signal_uses_the_new_low_for_targets_and_the_new_high_for_the_stop():
    configs = _open_buy(stop_loss=105, target=90, direction="SELL")
    hit = evaluate_tick([STRATEGY], configs, [_row(signal=1, price=96, high=100, low=88)],
                        now=T0 + timedelta(minutes=5))
    assert [e.kind for e in hit] == [EVENT_TARGET]

    state_store.clear_all()
    configs = _open_buy(stop_loss=105, target=80, direction="SELL")
    stop = evaluate_tick([STRATEGY], configs, [_row(signal=1, price=101, high=107, low=100)],
                         now=T0 + timedelta(minutes=5))
    assert [e.kind for e in stop] == [EVENT_STOP_OUT]
    assert state_store.get_alert_history()[-1]["exit_price"] == 105


def test_signal_saved_before_extreme_tracking_baselines_on_its_first_tick():
    configs = _open_buy(target=110)
    signal = next(iter(state_store.get_open_signals().values()))
    signal.pop("last_seen_high"), signal.pop("last_seen_low")      # an older, persisted signal
    events = evaluate_tick([STRATEGY], configs, [_row(signal=1, price=105, high=120, low=100)],
                           now=T0 + timedelta(minutes=5))
    assert events == []                                           # can't tell when 120 happened
    events = evaluate_tick([STRATEGY], configs, [_row(signal=1, price=105, high=125, low=100)],
                           now=T0 + timedelta(minutes=6))
    assert [e.kind for e in events] == [EVENT_TARGET]              # a NEW high after that does count


def test_multiple_targets_are_each_achieved_by_the_same_spike():
    cfg = _make_config(debounce_minutes=0, stop_loss=95, target=105)
    cfg["metrics"].append(new_metric("Target 2", "target", [_num(108)]))
    cfg["metrics"].append(new_metric("Target 3", "target", [_num(120)]))
    configs = {"strat-1": cfg}
    evaluate_tick([STRATEGY], configs, [_row(signal=1, price=100)], now=T0)
    evaluate_tick([STRATEGY], configs, [_row(signal=1, price=100)], now=T0 + timedelta(seconds=1))
    events = evaluate_tick([STRATEGY], configs, [_row(signal=1, price=101, high=110, low=100)],
                           now=T0 + timedelta(minutes=2))
    assert sorted(e.payload["metric_name"] for e in events) == ["Target 1", "Target 2"]   # not Target 3 (120)
    signal = next(iter(state_store.get_open_signals().values()))
    assert signal["state"] == "open"                                # Target 3 still pending


def test_high_after_signal_is_kept_apart_from_the_days_high():
    """Issue #127 (SBIN, 16-Nov): day High 1,099 printed at 09:20, signal at
    12:49 @ 1,090.65, best price after the signal 1,092, stopped out later.
    running_high stays the day's High (1,099); high_after_signal is 1,092 —
    and active_since is when the trigger first turned true."""
    from services.strategy_alerts import backend_sync
    day = datetime(2026, 11, 16, 12, 47)
    configs = {"strat-1": _make_config(debounce_minutes=2, stop_loss=1086.29, target=1096.18)}

    def tick(minutes, price, high, low):
        return evaluate_tick([STRATEGY], configs, [_row(signal=1, price=price, high=high, low=low, symbol="SBIN")],
                             now=day + timedelta(minutes=minutes))

    tick(0, 1090.0, 1099.0, 1078.0)          # trigger true -> pending
    tick(2, 1090.65, 1099.0, 1078.0)         # 12:49 entry
    signal = next(iter(state_store.get_open_signals().values()))
    assert signal["entry_price"] == 1090.65
    assert signal["running_high"] == 1099.0 and signal["high_after_signal"] == 1090.65
    assert signal["active_since"] == day.isoformat()

    tick(10, 1091.5, 1099.0, 1078.0)
    tick(20, 1091.0, 1099.0, 1078.0)
    signal = next(iter(state_store.get_open_signals().values()))
    assert signal["high_after_signal"] == 1091.5
    assert signal["low_after_signal"] == 1090.65
    # The day's High never moved after the signal, so 1,099 must not count
    # as a post-signal high (and must not hit the 1,096.18 target).
    assert not any(m.get("achieved") for m in signal["metrics"].values())

    payload = backend_sync._to_payload(signal)
    assert payload["high_after_signal"] == 1091.5 and payload["running_high"] == 1099.0
    assert payload["active_since"] == day.isoformat()


def test_a_new_day_high_after_the_signal_counts():
    day = datetime(2026, 11, 16, 12, 47)
    configs = {"strat-1": _make_config(debounce_minutes=2, stop_loss=50, target=2000)}
    rows = [(0, 1090.0, 1095.0), (2, 1090.65, 1095.0), (5, 1094.0, 1097.0)]   # High 1095 -> 1097 after entry
    for minutes, price, high in rows:
        evaluate_tick([STRATEGY], configs, [_row(signal=1, price=price, high=high, low=1080.0, symbol="SBIN")],
                      now=day + timedelta(minutes=minutes))
    signal = next(iter(state_store.get_open_signals().values()))
    assert signal["high_after_signal"] == 1097.0 and signal["running_high"] == 1097.0


# ── Issue #168: previous session's High/Low at the open ─────────────────────

def _fire(configs, row, strategy=STRATEGY):
    evaluate_tick([strategy], configs, [row], now=T0)
    return evaluate_tick([strategy], configs, [row], now=T0 + timedelta(minutes=3))


def test_stale_previous_day_high_low_not_recorded_as_day_high_low():
    """BLUESTARCO 30-11-2026 09:17: the feed still showed yesterday's High/Low
    (1775.10 / 1710.00 == P.High / P.Low); the signal stored them as today's."""
    configs = {"strat-1": _make_config(debounce_minutes=2, stop_loss=1600, target=1900)}
    row = dict(_row(signal=1, price=1718.9, high=1775.1, low=1710.0), **{"P.High": 1775.1, "P.Low": 1710.0})
    events = _fire(configs, row)
    assert [e.kind for e in events] == [EVENT_ENTRY]
    signal = next(iter(state_store.get_open_signals().values()))
    assert signal["running_high"] == 1718.9
    assert signal["running_low"] == 1718.9

    # Feed catches up: today's real range shows from now on.
    fresh = dict(_row(signal=1, price=1750, high=1772.0, low=1718.0), **{"P.High": 1775.1, "P.Low": 1710.0})
    evaluate_tick([STRATEGY], configs, [fresh], now=T0 + timedelta(hours=1))
    signal = next(iter(state_store.get_open_signals().values()))
    assert signal["running_high"] == 1772.0
    assert signal["running_low"] == 1718.0
    assert signal["high_after_signal"] == 1772.0


def test_high_low_kept_when_feed_is_current():
    configs = {"strat-1": _make_config(debounce_minutes=2)}
    row = dict(_row(signal=1, price=100, high=104, low=97), **{"P.High": 110, "P.Low": 90})
    _fire(configs, row)
    signal = next(iter(state_store.get_open_signals().values()))
    assert (signal["running_high"], signal["running_low"]) == (104, 97)


def test_high_low_ignored_when_price_outside_them():
    configs = {"strat-1": _make_config(debounce_minutes=2)}
    _fire(configs, _row(signal=1, price=100, high=99, low=95))   # stale range, live price above it
    signal = next(iter(state_store.get_open_signals().values()))
    assert (signal["running_high"], signal["running_low"]) == (100, 100)


# ── Issue #169: cloned strategies sharing column names ──────────────────────

def test_trigger_reads_its_own_strategys_column_not_a_same_named_one():
    """Fuku Alpha Matrix Tier 2 Buy's trigger [SIGNAL_TIER] read the LAST
    active strategy's SIGNAL_TIER (Tier 3 — blank off its row filter), so no
    alert fired until the active set changed."""
    from services.strategy_engine import apply_strategies, strategy_own_column_values

    tier = [{"type": "num", "value": '"BUY"'}]
    buy = {"id": "buy", "name": "Tier Buy", "active": True,
           "columns": [{"name": "SIGNAL_TIER", "formula": tier}],
           "row_filter": [_col("SIGNAL_TIER"), {"type": "op", "value": "=="}, {"type": "num", "value": '"BUY"'}]}
    watch = {"id": "watch", "name": "Tier Watch", "active": True,
             "columns": [{"name": "SIGNAL_TIER", "formula": tier}],
             "row_filter": [_col("SIGNAL_TIER"), {"type": "op", "value": "=="}, {"type": "num", "value": '"WATCH"'}]}
    base = {"id": "base", "name": "Base", "active": True, "columns": [], "row_filter": []}
    active = [base, buy, watch]
    headers = ["Scrip Name", "Current", "High", "Low"]
    disp_headers, disp_data = apply_strategies(active, headers, [["INFY", 100, 100, 100]], {},
                                               include_streak_columns=True)
    all_dicts = [dict(zip(disp_headers, r)) for r in disp_data]
    assert all_dicts[0]["SIGNAL_TIER"] is None        # the merged row only has Tier Watch's (blank) copy

    cfg = new_notification_config()
    cfg.update(enabled=True, debounce_minutes=2,
               trigger_condition=[_col("SIGNAL_TIER"), {"type": "op", "value": "=="}, {"type": "num", "value": '"BUY"'}])
    configs = {"buy": cfg}
    own = strategy_own_column_values(active, disp_headers, disp_data, len(headers), only_ids={"buy"})

    assert evaluate_tick(active, configs, all_dicts, now=T0, own_values=own) == []
    events = evaluate_tick(active, configs, all_dicts, now=T0 + timedelta(minutes=3), own_values=own)
    assert [(e.kind, e.symbol, e.strategy_id) for e in events] == [(EVENT_ENTRY, "INFY", "buy")]


def test_strategy_own_column_values_skips_streak_columns_and_bails_on_mismatch():
    from services.strategy_engine import strategy_own_column_values
    a = {"id": "a", "name": "A", "columns": [{"name": "X", "formula": []}], "row_filter": [_col("X")]}
    b = {"id": "b", "name": "B", "columns": [{"name": "X", "formula": []}, {"name": "Y", "formula": []}]}
    headers = ["Scrip Name", "X", "A — Days True", "A — Since", "X", "Y"]
    rows = [["INFY", 1, 3, "2026-01-01", 2, 5]]
    own = strategy_own_column_values([a, b], headers, rows, 1)
    assert own == {"a": [{"X": 1}], "b": [{"X": 2, "Y": 5}]}
    assert strategy_own_column_values([b, a], headers, rows, 1) == {}
