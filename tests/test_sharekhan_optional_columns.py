"""Total Buy Qty / Total Sell Qty / Open Interest: read from the Sharekhan
sheet when present, shown in the LMV, saved in the daily snapshot — and an
account whose sheet doesn't have them keeps working."""
import openpyxl
import pytest

from config_defaults import MAIN_COLUMN_NAME_DATA, MAIN_COLUMN_ORDER_DATA
from services import scheduled_jobs
from services.com_reader import _read_sheet_cells_ex
from services.file_reader import (
    _SHAREKHAN_HEADER_ROW, _SHAREKHAN_HEADERS, _SHAREKHAN_OPTIONAL_HEADERS as OPT,
    optional_quantity, read_sharekhan,
)
from services.live_merge import LiveDataReader
from tests.test_com_reader import _FakeSheet

BASE = ["ABB"] + list(range(1, len(_SHAREKHAN_HEADERS)))


def _grid(headers, *rows):
    blank = [None] * len(headers)
    return [list(blank) for _ in range(_SHAREKHAN_HEADER_ROW)] + [headers, *rows]


def _xlsx(tmp_path, grid):
    wb = openpyxl.Workbook()
    for r in grid:
        wb.active.append(r)
    path = str(tmp_path / "sk.xlsx")
    wb.save(path)
    return path


def _read(kind, tmp_path, grid):
    if kind == "file":
        return read_sharekhan(_xlsx(tmp_path, grid))
    result, reason = _read_sheet_cells_ex(
        _FakeSheet(grid), _SHAREKHAN_HEADERS, _SHAREKHAN_HEADER_ROW, OPT)
    assert reason == ""
    return result


@pytest.mark.parametrize("kind", ["file", "com"])
def test_present_wherever_they_sit_in_the_sheet(kind, tmp_path):
    grid = _grid(["Open Interest", "total buy  qty"] + _SHAREKHAN_HEADERS + ["Total Sell Qty"],
                 [5394000.0, 36500.0] + BASE + [0.0])
    headers, rows = _read(kind, tmp_path, grid)
    assert headers == _SHAREKHAN_HEADERS + OPT
    assert rows == [BASE + [36500.0, 0.0, 5394000.0]]


@pytest.mark.parametrize("kind", ["file", "com"])
def test_old_sheet_without_them_still_loads(kind, tmp_path):
    headers, rows = _read(kind, tmp_path, _grid(_SHAREKHAN_HEADERS, BASE))
    assert headers == _SHAREKHAN_HEADERS + OPT
    assert rows == [BASE + [None, None, None]]


@pytest.mark.parametrize("raw, expected", [
    ("", None), (None, None), ("-", None), ("nan", None), (-2146826246, None),
    (0.0, 0.0), (1452307800.0, 1452307800.0), ("1,250", 1250.0),
])
def test_optional_quantity(raw, expected):
    assert optional_quantity(raw) == expected


def test_live_reader_asks_excel_for_them():
    reader = LiveDataReader("s", "r", [], [], use_com=True)
    calls = []

    class _Excel:
        def read_workbook_sheet(self, *a):
            calls.append(a)
            return ["h"], [["v"]]

    reader._excel = _Excel()
    reader._read_sharekhan()
    assert calls[0][3] == OPT


def test_saved_in_daily_snapshot_but_blanks_are_omitted(tmp_path):
    grid = _grid(_SHAREKHAN_HEADERS + OPT, BASE + [36500.0, 0.0, 5394000.0], BASE + ["", "", ""])
    headers, data = read_sharekhan(_xlsx(tmp_path, grid))
    full, blank = scheduled_jobs._build_lmv_snapshot_payload(headers, data, [])
    assert {k: full["metrics"][k] for k in OPT} == {
        "Total Buy Qty": 36500.0, "Total Sell Qty": 0.0, "Open Interest": 5394000.0}
    assert not set(OPT) & set(blank["metrics"])


def test_listed_in_config_editor_defaults():
    assert set(OPT) <= {r[0] for r in MAIN_COLUMN_ORDER_DATA}
    assert set(OPT) <= {r[0] for r in MAIN_COLUMN_NAME_DATA}
