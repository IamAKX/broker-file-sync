"""Issue #132: a live tick restyled every cell of the grid (223 rows x 326
columns with six large strategies: ~1.2s of GUI thread per tick).
_update_cells_in_place now skips a cell whose text and style didn't change —
these pin that what's painted is still exactly right."""
import sys, os
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

import pytest
from PySide6.QtGui import QColor
from PySide6.QtWidgets import QApplication

HEADERS = ["Scrip Name", "Open", "Close", "Sig"]
STRATEGY = {"id": "s", "name": "S", "active": True, "category": "Daily", "row_filter": [],
            "columns": [{"name": "Sig", "formula": [], "fmt_rules": []}]}


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication(sys.argv)


@pytest.fixture
def lmv(qapp, tmp_path, monkeypatch):
    from services import strategy_store as store
    from services import config_store
    from services import strategy_engine
    monkeypatch.setattr(store, "_STORE_FILE", str(tmp_path / "s.json"))
    monkeypatch.setattr(config_store, "_STORE_FILE", str(tmp_path / "config.json"))
    monkeypatch.setattr(config_store, "load_column_order", lambda key=config_store.MAIN_COLUMN_ORDER: [])
    colors = {}   # (row symbol) -> {column: color}, set per test
    monkeypatch.setattr(strategy_engine, "get_row_fmt_colors",
                        lambda defs, row, base, row_dict, *a, **k: dict(colors.get(row_dict["Scrip Name"], {})))
    from screens.live_viewer import LiveViewerWindow
    w = LiveViewerWindow("", "", "", [])
    w._headers = HEADERS[:3]
    w._data = [["INFY", "100", "105"], ["TCS", "200", "195"]]
    w._visible_cols = set(range(len(HEADERS)))
    w._strategies = [dict(STRATEGY)]
    w.colors = colors
    return w


def _disp(data, sig):
    return HEADERS, [row + [s] for row, s in zip(data, sig)]


def _render(w, data, sig, tick=True):
    w._populate_table(data, changed_keys=None if tick else set(), precomputed_disp=_disp(data, sig))


def _painted(w):
    return [[(w._table.item(r, c).text(), w._table.item(r, c).background().color().name(),
              w._table.item(r, c).foreground().color().name())
             for c in range(w._table.columnCount())] for r in range(w._table.rowCount())]


def _expire_highlights(w):
    for key, (_, bg, fg) in list(w._highlights.items()):
        w._highlights[key] = (0, bg, fg)
    w._sweep_highlights()


def test_unchanged_tick_restyles_nothing(lmv, monkeypatch):
    _render(lmv, lmv._data, ["BUY", None], tick=False)
    calls = []
    real = type(lmv)._apply_cell_style
    monkeypatch.setattr(type(lmv), "_apply_cell_style", lambda self, *a: calls.append(a) or real(self, *a))
    _render(lmv, lmv._data, ["BUY", None])
    assert calls == []


def test_format_change_repaints_only_that_cell_and_matches_a_rebuild(lmv, monkeypatch):
    _render(lmv, lmv._data, ["BUY", None], tick=False)
    lmv.colors["INFY"] = {"Sig": "#ff0000", "Close": "#00ff00"}
    calls = []
    real = type(lmv)._apply_cell_style
    monkeypatch.setattr(type(lmv), "_apply_cell_style", lambda self, *a: calls.append(a[1]) or real(self, *a))
    _render(lmv, lmv._data, ["BUY", None])
    assert sorted(calls) == [2, 3]                      # INFY's Close and Sig only
    assert lmv._table.item(0, 3).background().color() == QColor("#ff0000")
    assert lmv._table.item(0, 2).background().color() == QColor("#00ff00")
    after_ticks = _painted(lmv)
    lmv._render_sig = None                              # force a from-scratch rebuild
    _render(lmv, lmv._data, ["BUY", None], tick=False)
    assert _painted(lmv) == after_ticks


def test_format_removed_goes_back_to_plain_and_strategy_colours(lmv):
    lmv.colors["INFY"] = {"Sig": "#ff0000", "Open": "#0000ff"}
    _render(lmv, lmv._data, ["BUY", None], tick=False)
    lmv.colors.clear()
    _render(lmv, lmv._data, ["BUY", None])
    painted = _painted(lmv)
    lmv._render_sig = None
    _render(lmv, lmv._data, ["BUY", None], tick=False)
    assert painted == _painted(lmv)


def test_changed_value_flashes_then_restores_its_current_format(lmv):
    _render(lmv, lmv._data, ["BUY", None], tick=False)
    amber = lmv._amber_bg_by_col[2].color()
    new_data = [["INFY", "100", "111"], ["TCS", "200", "195"]]
    lmv.colors["INFY"] = {"Close": "#123456"}           # formatting changes on the same tick
    _render(lmv, new_data, ["BUY", None])
    assert lmv._table.item(0, 2).text() == "111"
    assert lmv._table.item(0, 2).background().color() == amber
    # a quiet tick while still flashing keeps amber and the right base stash
    _render(lmv, new_data, ["BUY", None])
    assert lmv._table.item(0, 2).background().color() == amber
    _expire_highlights(lmv)
    assert lmv._table.item(0, 2).background().color() == QColor("#123456")
    painted = _painted(lmv)
    lmv._render_sig = None
    _render(lmv, new_data, ["BUY", None], tick=False)
    assert painted == _painted(lmv)


def test_rows_reordering_between_ticks_keeps_each_row_styled(lmv):
    lmv.colors["INFY"] = {"Sig": "#ff0000"}
    _render(lmv, lmv._data, ["BUY", None], tick=False)
    swapped = [lmv._data[1], lmv._data[0]]              # same layout, rows swapped
    _render(lmv, swapped, [None, "BUY"])
    _expire_highlights(lmv)
    assert lmv._table.item(1, 3).background().color() == QColor("#ff0000")
    assert lmv._table.item(0, 3).background().color() != QColor("#ff0000")
    painted = _painted(lmv)
    lmv._render_sig = None
    _render(lmv, swapped, [None, "BUY"], tick=False)
    assert painted == _painted(lmv)
