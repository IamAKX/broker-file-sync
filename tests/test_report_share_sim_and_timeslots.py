"""#106 (simulated return for N shares per stock) and #108 (top gainers/losers and
time-based classification) in the LMV strategy report and the shared back-test report."""
from datetime import date

import pytest

from services import backtest_report, lmv_report_data, report_metrics, strategy_store
from services.strategy_alerts import state_store
from tests.test_lmv_report_data import _seed_strategy, _trade


# ── #106: the issue's own worked example ────────────────────────────────

ISSUE_ITEMS = [  # entry, exit
    ("ABB", 10, 15), ("DLF", 15, 13), ("TCS", 20, 24), ("INFY", 25, 22), ("BEL", 30, 40)]


def _items(direction="BUY"):
    out = []
    for sym, entry, exit_ in ISSUE_ITEMS:
        y = report_metrics.directional_yield(entry, exit_, direction)
        out.append({"symbol": sym, "entry": entry, "yield": y})
    return out


def test_share_simulation_matches_the_issue_example():
    sim = report_metrics.share_simulation(_items(), 5)
    assert [r["investment"] for r in sim["rows"]] == pytest.approx([50, 75, 100, 125, 150])
    assert [r["return"] for r in sim["rows"]] == pytest.approx([25, -10, 20, -15, 50])
    assert sim["investment"] == pytest.approx(500)
    assert sim["total_return"] == pytest.approx(70)
    assert sim["return_pct"] == pytest.approx(14.0)
    assert sim["count"] == 5 and sim["skipped"] == 0


def test_share_simulation_sell_flips_the_sign():
    sim = report_metrics.share_simulation(_items("SELL"), 5)
    assert sim["total_return"] == pytest.approx(-70)
    assert sim["return_pct"] == pytest.approx(-14.0)


def test_share_simulation_skips_unpriced_trades_and_bad_share_counts():
    sim = report_metrics.share_simulation(
        [{"symbol": "A", "entry": 100, "yield": 10}, {"symbol": "B", "entry": None, "yield": 5},
         {"symbol": "C", "entry": 50, "yield": None}], 2)
    assert sim["count"] == 1 and sim["skipped"] == 2
    assert sim["investment"] == 200 and sim["total_return"] == pytest.approx(20)
    assert sim["rows"][1]["return"] is None
    for bad in (0, -3, None):
        empty = report_metrics.share_simulation([{"symbol": "A", "entry": 100, "yield": 10}], bad)
        assert empty["total_return"] is None and empty["return_pct"] is None


def _seed_issue_trades():
    _seed_strategy("s1", "Strat")
    for i, (sym, entry, exit_) in enumerate(ISSUE_ITEMS):
        state_store.append_alert_history(_trade(
            "s1", sym, "BUY", entry, exit_, "all_targets_achieved", f"2026-03-02T1{i}:00:00",
            entry_time=f"2026-03-02T09:3{i}:00"))


def test_report_data_and_html_carry_the_share_simulation():
    _seed_issue_trades()
    data = lmv_report_data.build_report_data(
        "s1", None, "daily", date(2026, 3, 1), date(2026, 3, 5), shares_per_stock=5)
    sim = data["summary_a"]["share_sim"]
    assert sim["investment"] == pytest.approx(500) and sim["total_return"] == pytest.approx(70)
    assert data["summary_a"]["rows"][0]["sim_investment"] == pytest.approx(50)
    html = lmv_report_data.build_report_html(data)
    assert "Simulated Strategy Return" in html and "5 share(s) per stock" in html
    assert "Investment (₹)" in html and "Return (₹)" in html
    assert "₹500.00" in html and "₹+70.00" in html and "+14.00%" in html


def test_no_share_section_when_shares_not_given():
    _seed_issue_trades()
    data = lmv_report_data.build_report_data("s1", None, "daily", date(2026, 3, 1), date(2026, 3, 5))
    assert data["summary_a"]["share_sim"] is None and data["shares_per_stock"] is None
    html = lmv_report_data.build_report_html(data)
    assert "Simulated Strategy Return" not in html and "Investment (₹)" not in html


def test_per_stock_report_has_the_share_simulation():
    _seed_issue_trades()
    data = lmv_report_data.build_report_data(
        "s1", None, "daily", date(2026, 3, 1), date(2026, 3, 5), stock="TCS", shares_per_stock=10)
    assert data["summary_a"]["share_sim"]["total_return"] == pytest.approx(40)  # (24-20)*10


def _bt_trade(sym, entry, exit_, direction="BUY"):
    y = report_metrics.directional_yield(entry, exit_, direction)
    return {"symbol": sym, "sector": "IT", "direction": direction, "entry_date": date(2026, 3, 2),
            "exit_date": date(2026, 3, 3), "entry": entry, "exit": exit_, "yield": y,
            "outcome": "Exit signal", "kind": "positive" if y >= 0 else "negative", "extra": {}}


def test_backtest_report_has_the_share_simulation():
    result = {"kind": "EMV", "name": "S", "symbol": None, "date_from": date(2026, 3, 1), "date_to": date(2026, 3, 5),
              "investment_amount": 5000, "trades": [_bt_trade(s, e, x) for s, e, x in ISSUE_ITEMS],
              "open_trades": 0, "notes": [], "method": "", "shares_per_stock": 5}
    html = backtest_report.build_html(result)
    assert "5 share(s) per stock" in html and "₹500.00" in html and "₹+70.00" in html and "+14.00%" in html
    assert "Return (₹)" in html
    result["shares_per_stock"] = None
    assert "Simulated Strategy Return" not in backtest_report.build_html(result)


# ── #108: top gainers / losers ──────────────────────────────────────────

def _summary(rows):
    return {"rows": [{"symbol": s, "yield": y, "trade": {"sector": sec, "entry_time": et, "resolved_at": rt,
                                                       "resolution": res}}
                     for s, y, sec, et, rt, res in rows]}


def test_top_bottom_stocks_ranks_and_never_repeats_a_stock():
    summ = _summary([("A", 5.0, "IT", None, None, None), ("B", 3.0, "IT", None, None, None),
                     ("C", 1.0, "Bank", None, None, None), ("D", -1.0, "Bank", None, None, None),
                     ("E", -4.0, "Auto", None, None, None), ("F", -6.0, "Auto", None, None, None),
                     ("G", 0.5, "Auto", None, None, None)])
    gl = lmv_report_data.top_bottom_stocks(summ)
    assert [e["symbol"] for e in gl["top"]] == ["A", "B", "C"]
    assert [e["symbol"] for e in gl["bottom"]] == ["F", "E", "D"]
    assert gl["top"][0]["sector"] == "IT"


def test_top_bottom_short_list_is_not_shown_as_both():
    gl = lmv_report_data.top_bottom_stocks(_summary([("A", 2.0, "IT", None, None, None)]))
    assert [e["symbol"] for e in gl["top"]] == ["A"] and gl["bottom"] == []
    gl = lmv_report_data.top_bottom_stocks(_summary([("A", -2.0, "IT", None, None, None)]))
    assert gl["top"] == [] and [e["symbol"] for e in gl["bottom"]] == ["A"]


def test_top_bottom_sums_a_stocks_repeat_trades():
    gl = lmv_report_data.top_bottom_stocks(_summary(
        [("A", 2.0, "IT", None, None, None), ("A", 3.0, "IT", None, None, None), ("B", 4.0, "IT", None, None, None)]))
    assert gl["top"][0]["symbol"] == "A" and gl["top"][0]["yield"] == 5.0 and gl["top"][0]["trades"] == 2


# ── #108: time-based classification ─────────────────────────────────────

def test_hourly_classification_buckets_from_first_to_last_alert():
    summ = _summary([
        ("A", 2.0, "IT", "2026-03-02T09:20:00", "2026-03-02T10:30:00", "all_targets_achieved"),
        ("B", -1.0, "IT", "2026-03-02T09:50:00", "2026-03-02T12:10:00", "stopped_out"),
        ("C", 4.0, "IT", "2026-03-03T10:05:00", "2026-03-03T10:45:00", "all_targets_achieved"),
        ("D", 1.0, "IT", "2026-03-03T11:00:00", None, "targets_partially_achieved"),  # open: entry only
    ])
    slots = {s["slot"]: s for s in lmv_report_data.hourly_classification(summ)}
    assert list(slots) == ["9-10", "10-11", "11-12", "12-13"]  # gaps are kept as zero rows
    assert (slots["9-10"]["entries"], slots["9-10"]["exits"]) == (2, 0)
    assert (slots["10-11"]["entries"], slots["10-11"]["exits"]) == (1, 2)
    assert slots["10-11"]["yield"] == pytest.approx(6.0)  # A + C exited in the hour
    assert (slots["11-12"]["entries"], slots["11-12"]["exits"], slots["11-12"]["yield"]) == (1, 0, 0)
    assert slots["12-13"]["exits"] == 1 and slots["12-13"]["yield"] == pytest.approx(-1.0)


def test_hourly_last_slot_runs_to_1540_and_late_times_fall_in_it():
    summ = _summary([("A", 1.0, "IT", "2026-03-02T15:05:00", "2026-03-02T15:50:00", "intraday_closed")])
    assert [s["slot"] for s in lmv_report_data.hourly_classification(summ)] == ["15-15:40"]


def test_hourly_empty_without_times():
    assert lmv_report_data.hourly_classification(_summary([("A", 1.0, "IT", None, None, None)])) == []


def test_report_html_has_gainers_losers_and_time_sections_before_the_ratios():
    _seed_issue_trades()
    html = lmv_report_data.build_report_html(lmv_report_data.build_report_data(
        "s1", None, "daily", date(2026, 3, 1), date(2026, 3, 5)))
    assert "Stock of the Strategy" in html and "Top Gainers and Losers" in html
    assert "Time-based Classification" in html and "Sum of % Yield" in html
    assert html.index("Top Gainers and Losers") < html.index("Efficiency Ratios")
    assert html.index("Time-based Classification") < html.index("Efficiency Ratios")


def test_backtest_and_single_stock_reports_skip_the_hourly_section():
    _seed_issue_trades()
    data = lmv_report_data.build_report_data(
        "s1", None, "daily", date(2026, 3, 1), date(2026, 3, 5), stock="TCS")
    assert "Time-based Classification" not in lmv_report_data.build_report_html(data)


def test_count_and_line_chart_renders_and_handles_empty():
    from services.report_engine import charts
    svg = charts.count_and_line_chart(
        ["9-10", "10-11"], [{"label": "Entries", "color": "#00f", "values": [2, 0]},
                            {"label": "Exits", "color": "#f00", "values": [0, 3]}],
        {"label": "Sum of % yield", "color": "#80f", "values": [0.0, -2.5]})
    assert svg.startswith("<svg") and "Entries" in svg and "Sum of % yield" in svg
    assert "No data" in charts.count_and_line_chart([], [], {"label": "x", "values": []})
