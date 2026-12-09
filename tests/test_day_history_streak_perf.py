"""Issue #132: LMV stopped responding for minutes while an N-Day refresh ran
for many row-filtered strategies — every row filter was evaluated on every
day for every stock just to count each stock's trailing "Days True" run, and
every Std Dev / Variance was computed in exact Fractions.

Row-filter streak requests now evaluate each stock newest day first and stop
at its first falsy day. These tests pin that the streak answer (Days True,
Since, the "≥N" ceiling) is exactly what evaluating the whole window gives,
including padded inner look-backs and stocks missing on some days."""
import random
import statistics
from datetime import date, timedelta

import pytest

from services import formula_stats_engine as fse
from services import strategy_engine as se


def _col(name):
    return {"type": "col", "value": name}


def _op(v):
    return {"type": "op", "value": v}


def _num(v):
    return {"type": "num", "value": str(v)}


def _func(fn, col, n):
    return {"type": "func", "value": f"{fn}(", "col_arg": col, "days_arg": n}


def _response(n_days, symbols, seed, drop_rate=0.0):
    rng = random.Random(seed)
    start = date(2026, 8, 1)
    days = []
    for i in range(n_days):
        stocks = []
        for sym in symbols:
            if drop_rate and rng.random() < drop_rate:
                continue      # stock missing from this day's snapshot
            close = 100 + rng.uniform(-5, 5)
            stocks.append({"symbol": sym, "metrics": {
                "Close": f"{close:.2f}",              # numeric string, like real snapshots
                "Open": 100.0,
                "Flag": rng.random() < 0.8,
            }})
        days.append({"trade_date": (start + timedelta(days=i)).isoformat(), "stocks": stocks})
    return {"days": days}


SYMBOLS = [f"S{i}" for i in range(12)]

FILTERS = {
    # plain comparison: most stocks flip often
    "plain": [_col("Close"), _op(">"), _col("Open")],
    # mostly-true flag, long runs and some full-window ceilings
    "flag": [_col("Flag"), _op("=="), {"type": "num", "value": "True"}],
    # always true: every stock hits the ≥N ceiling
    "always": [_col("Open"), _op(">"), _num(0)],
    # inner look-back: forces a padded window (extra earlier days)
    "lookback": [_col("Close"), _op(">"), _func("AVG_DAYS", "Close", 5)],
    # cross-row reference: needs that day's other rows
    "of_row": [_col("Close"), _op(">="), {"type": "col", "value": "Close", "of": "S0"}],
}


def _strategies():
    return [{"id": key, "name": key, "active": True, "row_filter": tokens,
             "columns": [{"name": "C", "formula": [_col("Close")]}]}
            for key, tokens in FILTERS.items()]


def _reference(requests, response):
    """The old path: compute_stats over the whole (padded) window, trimmed."""
    by_window = {}
    for col_name, window, formula in requests:
        by_window.setdefault(window, []).append((col_name, formula))
    extra = {w: max(fse._inner_lookback_days(f) for _, f in e) for w, e in by_window.items()}
    sliced = fse._fetch_windows_single_pass(lambda n: {"days": response["days"][-n:]}, by_window, extra)
    out = {}
    for window, entries in by_window.items():
        computed = fse.compute_stats([{"name": c, "formula": f} for c, f in entries], sliced[window])
        if extra[window]:
            computed = fse._trim_to_window(computed, sliced[window].get("_window_dates"))
        for c, _ in entries:
            out[(c, window)] = {s: e["columns"][c] for s, e in computed.items()}
    return out


@pytest.mark.parametrize("n_days,drop_rate,seed", [
    (90, 0.0, 1),     # more history than the 60-day window
    (60, 0.0, 2),     # exactly the window
    (40, 0.0, 3),     # less history than the window
    (90, 0.15, 4),    # stocks missing on some days
    (75, 0.3, 5),
])
def test_streak_matches_full_window_evaluation(n_days, drop_rate, seed):
    response = _response(n_days, SYMBOLS, seed, drop_rate)
    requests = se.collect_day_requests(_strategies(), {})
    fast = fse.compute_day_history(requests, lambda n: {"days": response["days"][-n:]})
    ref = _reference(requests, response)

    assert fast.keys() == ref.keys()
    seen = {"0": 0, "run": 0, "ceiling": 0}
    for key in ref:
        assert fast[key].keys() == ref[key].keys()
        if not str(key[0]).startswith(se.STREAK_REQUEST_PREFIX):
            assert fast[key] == ref[key]      # e.g. the AVG_DAYS the look-back filter needs
            continue
        for symbol, entry in ref[key].items():
            expected = se.compute_streak(entry["daily"])
            assert se.compute_streak(fast[key][symbol]["daily"]) == expected, (key, symbol)
            seen["ceiling" if expected[2] else ("0" if expected[0] == 0 else "run")] += 1
    if n_days >= 60 and not drop_rate:
        # the comparison covered every kind of answer, not just zeros
        assert all(seen.values()), seen


def test_streak_columns_in_apply_strategies_are_unchanged():
    response = _response(90, SYMBOLS, 7, 0.1)
    strategies = _strategies()
    requests = se.collect_day_requests(strategies, {})
    fast = fse.compute_day_history(requests, lambda n: {"days": response["days"][-n:]})
    ref = _reference(requests, response)
    latest = {s["symbol"]: s["metrics"] for s in response["days"][-1]["stocks"]}
    headers = ["Scrip Name", "Close", "Open", "Flag"]
    rows = [[sym, m["Close"], m["Open"], m["Flag"]] for sym, m in latest.items()]
    assert (se.apply_strategies(strategies, headers, rows, day_history=fast)
            == se.apply_strategies(strategies, headers, rows, day_history=ref))


def test_streak_stops_at_the_first_false_day(monkeypatch):
    """A stock false today costs one evaluation, not one per window day."""
    response = {"days": [
        {"trade_date": f"2026-10-{d:02d}", "stocks": [{"symbol": "A", "metrics": {"X": 0 if d == 30 else 1}}]}
        for d in range(1, 31)
    ]}
    request = (se._streak_col_name("s"), 60, [_col("X"), _op(">"), _num(0)])
    calls = []
    real = fse.evaluate_compiled
    monkeypatch.setattr(fse, "evaluate_compiled", lambda *a, **k: calls.append(1) or real(*a, **k))
    out = fse.compute_day_history([request], lambda n: {"days": response["days"][-n:]})
    assert len(calls) == 1
    assert se.compute_streak(out[(request[0], 60)]["A"]["daily"]) == (0, None, False)


def test_non_streak_requests_still_get_aggregates():
    response = _response(30, ["A"], 9)
    out = fse.compute_day_history([("Close", 20, [_col("Close")])],
                                  lambda n: {"days": response["days"][-n:]})
    closes = [float(d["stocks"][0]["metrics"]["Close"]) for d in response["days"][-20:]]
    assert out[("Close", 20)]["A"]["Average"] == pytest.approx(statistics.mean(closes))
    assert out[("Close", 20)]["A"]["Std Dev"] == pytest.approx(statistics.stdev(closes))


@pytest.mark.parametrize("values", [
    [1.0, 2.0, 3.0, 4.0],
    [1163.85, 1170.2, 1158.0, 1181.45, 1175.0],
    [5, 5, 5],
    [1e9 + 1, 1e9 + 2, 1e9 + 3],
    [True, False, True],          # booleans are counted as numbers in daily aggregates
])
def test_float_variance_and_std_dev_match_statistics(values):
    assert fse._variance(values) == pytest.approx(statistics.variance(values), rel=1e-12, abs=1e-12)
    assert fse._std_dev(values) == pytest.approx(statistics.stdev(values), rel=1e-12, abs=1e-12)


def test_variance_and_std_dev_need_two_values():
    assert fse._variance([3.0]) is None
    assert fse._std_dev([3.0]) is None
