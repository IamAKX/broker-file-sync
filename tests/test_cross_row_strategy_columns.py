"""Issue #131: "[Col of Symbol]" where Col is a strategy column — e.g. a sector
momentum column ([IS_ACTIVE_MOVE of TECHM] + [IS_ACTIVE_MOVE of WIPRO] ...) —
came back blank in LMV and failed Compile & Test with "one of the cells it
uses is empty": the other stocks' rows only ever carried raw sheet columns."""
import sys

import pytest

from services import strategy_engine as se

HEADERS = ["Scrip Name", "Close", "Open"]
DATA = [["TECHM", 110.0, 100.0], ["WIPRO", 95.0, 100.0], ["INFY", 130.0, 100.0]]


def _col(name, of=None):
    tok = {"type": "col", "value": name}
    if of:
        tok["of"] = of
    return tok


def _op(v):
    return {"type": "op", "value": v}


def _num(v):
    return {"type": "num", "value": str(v)}


def _strategy(sid, columns, row_filter=None, name=None):
    return {"id": sid, "name": name or sid, "active": True, "row_filter": row_filter or [],
            "columns": [{"name": n, "formula": f} for n, f in columns]}


MOVE = [_col("Close"), _op("-"), _col("Open")]          # TECHM 10, WIPRO -5, INFY 30


def _by_symbol(headers, rows, column):
    i = headers.index(column)
    return {r[0]: r[i] for r in rows}


def test_reads_another_stocks_own_strategy_column():
    s = _strategy("s", [("MOVE", MOVE),
                        ("IT", [_col("MOVE", "TECHM"), _op("+"), _col("MOVE", "WIPRO")])])
    headers, rows = se.apply_strategies([s], HEADERS, DATA)
    assert set(_by_symbol(headers, rows, "IT").values()) == {5.0}


def test_reference_to_a_later_column_and_a_chain_of_references():
    s = _strategy("s", [
        ("FIRST", [_col("LAST", "INFY")]),                     # later column of another stock
        ("MOVE", MOVE),
        ("DOUBLE_OF_TECHM", [_col("MOVE", "TECHM"), _op("*"), _num(2)]),
        ("LAST", [_col("DOUBLE_OF_TECHM", "WIPRO"), _op("+"), _num(1)]),   # reads a cross-row column
    ])
    headers, rows = se.apply_strategies([s], HEADERS, DATA)
    assert set(_by_symbol(headers, rows, "DOUBLE_OF_TECHM").values()) == {20.0}
    assert set(_by_symbol(headers, rows, "LAST").values()) == {21.0}
    assert set(_by_symbol(headers, rows, "FIRST").values()) == {21.0}


def test_reads_a_column_of_another_active_strategy():
    a = _strategy("a", [("MOVE", MOVE)])
    b = _strategy("b", [("INFY MOVE", [_col("MOVE", "INFY")])])
    headers, rows = se.apply_strategies([a, b], HEADERS, DATA)
    assert set(_by_symbol(headers, rows, "INFY MOVE").values()) == {30.0}


def test_cloned_strategies_each_read_their_own_copy():
    # Same column name, different formulas (cloned strategies — issue #169).
    a = _strategy("a", [("SIG", [_num(1)]), ("PEER", [_col("SIG", "TECHM")])])
    b = _strategy("b", [("SIG", [_num(2)]), ("PEER", [_col("SIG", "TECHM")])])
    headers, rows = se.apply_strategies([a, b], HEADERS, DATA)
    first_peer = headers.index("PEER")
    second_peer = len(headers) - 1
    assert {r[first_peer] for r in rows} == {1.0}
    assert {r[second_peer] for r in rows} == {2.0}


def test_value_is_read_even_when_that_stock_fails_the_row_filter():
    # Only TECHM passes; it reads INFY's MOVE although INFY's row is filtered out.
    s = _strategy("s", [("MOVE", MOVE), ("INFY MOVE", [_col("MOVE", "INFY")])],
                  row_filter=[_col("Scrip Name"), _op("=="), {"type": "num", "value": '"TECHM"'}])
    headers, rows = se.apply_strategies([s], HEADERS, DATA, include_streak_columns=False)
    assert [r[0] for r in rows] == ["TECHM"]
    assert _by_symbol(headers, rows, "INFY MOVE") == {"TECHM": 30.0}


def test_row_filter_can_read_another_stocks_strategy_column():
    s = _strategy("s", [("MOVE", MOVE)],
                  row_filter=[_col("MOVE"), _op(">"), _col("MOVE", "TECHM")])
    headers, rows = se.apply_strategies([s], HEADERS, DATA, include_streak_columns=False)
    assert [r[0] for r in rows] == ["INFY"]


def test_sheet_column_is_not_shadowed_by_a_strategy_column_of_the_same_name():
    s = _strategy("s", [("Close", [_num(0)]), ("TECHM CLOSE", [_col("Close", "TECHM")])])
    headers, rows = se.apply_strategies([s], HEADERS, DATA)
    assert set(_by_symbol(headers, rows, "TECHM CLOSE").values()) == {110.0}


def test_no_cross_row_strategy_reference_leaves_output_unchanged(monkeypatch):
    calls = []
    real = se.build_symbol_index
    monkeypatch.setattr(se, "build_symbol_index", lambda *a, **k: calls.append(1) or real(*a, **k))
    s = _strategy("s", [("MOVE", MOVE), ("TECHM CLOSE", [_col("Close", "TECHM")])])
    headers, rows = se.apply_strategies([s], HEADERS, DATA)
    assert len(calls) == 1                     # just the usual sheet index
    assert set(_by_symbol(headers, rows, "TECHM CLOSE").values()) == {110.0}


# ── Strategy Builder Compile & Test ────────────────────────────────────────

@pytest.fixture(scope="module")
def qapp():
    from PySide6.QtWidgets import QApplication
    return QApplication.instance() or QApplication(sys.argv)


def _editor(qapp):
    from screens.strategy_builder import StrategyEditor
    from services.strategy_store import new_strategy
    s = new_strategy("Sector momentum")
    s["columns"] = [{"name": "IS_ACTIVE_MOVE", "formula": MOVE, "fmt_rules": []}]
    editor = StrategyEditor(s, [], None)
    rows = [dict(zip(HEADERS, r)) for r in DATA]
    editor.update_lmv_data(rows[0], rows)
    return editor


def test_compile_test_resolves_another_stocks_strategy_column(qapp):
    editor = _editor(qapp)
    tokens = [_col("IS_ACTIVE_MOVE", "TECHM"), _op("+"), _col("IS_ACTIVE_MOVE", "INFY")]
    _, extra = editor._combined_headers_and_values()
    test_row = dict(editor._lmv_first_row, **extra)

    ok, msg = se.compile_check(tokens, test_row, editor._rows_with_own_columns(),
                               lmv_headers=list(editor._lmv_first_row))
    assert ok, msg
    assert msg == "40.0"

    # What the editor tested against before: the raw rows only.
    ok, msg = se.compile_check(tokens, test_row, editor._all_lmv_data,
                               lmv_headers=list(editor._lmv_first_row))
    assert not ok and "empty" in msg


def test_rows_with_own_columns_excludes_the_column_being_edited(qapp):
    editor = _editor(qapp)
    rows = editor._rows_with_own_columns(exclude_idx=0)
    assert all("IS_ACTIVE_MOVE" not in rd for rd in rows)
    assert [rd["Scrip Name"] for rd in rows] == ["TECHM", "WIPRO", "INFY"]


def test_column_editor_gets_rows_with_own_columns(qapp, monkeypatch):
    import screens.strategy_builder as sb
    editor = _editor(qapp)
    seen = {}

    class _Dialog:
        def __init__(self, col, headers, theme, **kwargs):
            seen.update(kwargs)

        def exec(self):
            return 0

    monkeypatch.setattr(sb, "ColumnEditorDialog", _Dialog)
    editor._add_column()
    assert {rd["Scrip Name"]: rd["IS_ACTIVE_MOVE"] for rd in seen["all_lmv_data"]} == {
        "TECHM": 10.0, "WIPRO": -5.0, "INFY": 30.0}
