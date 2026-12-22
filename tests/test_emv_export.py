"""Export button on the EMV View by Date popup (HistoricDataViewer), like LMV's."""
import sys

import openpyxl
import pytest
from PySide6.QtWidgets import QApplication, QFileDialog, QMessageBox, QPushButton


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication(sys.argv)


def _viewer(**kw):
    from screens.historic_viewer import HistoricDataViewer
    headers = ["Sector", "Symbol", "Close", "Volume", "Since"]
    rows = [
        ["Bank", "HDFC", 9.5, 100, "2026-10-01"],
        ["IT", "TCS", -3.0, 200, None],
        ["IT", "360ONE", 100.25, 300, "007"],
    ]
    return HistoricDataViewer(headers, rows, "16-Oct-2026",
                              frozen_headers=["Sector", "Symbol"], **kw)


@pytest.fixture
def viewer(qapp):
    return _viewer(export_name="emv_export")


def _has_export(v):
    return any("Export" in b.text() for b in v.findChildren(QPushButton))


def test_button_only_when_export_name_given(viewer):
    assert _has_export(viewer)
    assert not _has_export(_viewer())


def test_export_matches_screen(viewer, tmp_path, monkeypatch):
    """Hidden column, moved column, sector filter and sort all carry over."""
    viewer._apply_col_filter({0, 1, 2, 4})                      # hide Volume
    viewer._table.horizontalHeader().moveSection(4, 2)          # Since before Close
    viewer._sector_combo.setCurrentText("IT")
    viewer._sorter.sort_by("Close", descending=True)

    asked = []
    out = tmp_path / "out"                                       # no extension typed
    monkeypatch.setattr(QFileDialog, "getSaveFileName",
                        staticmethod(lambda *a, **k: (asked.append(a[2]), (str(out), ""))[1]))
    monkeypatch.setattr(QMessageBox, "information", staticmethod(lambda *a, **k: None))
    viewer._export_btn.click()

    assert asked == ["emv_export_16-Oct-2026.xlsx"]
    ws = openpyxl.load_workbook(str(out) + ".xlsx").active
    assert ws.title == "16-Oct-2026"
    assert [c.value for c in ws[1]] == ["Sector", "Symbol", "Since", "Close"]
    got = [[c.value for c in row] for row in ws.iter_rows(min_row=2)]
    assert [r[1] for r in got] == ["360ONE", "TCS"]
    assert got[0] == ["IT", "360ONE", "007", 100.25]             # number stays a number, "007" text
    assert got[1][2] in (None, "") and got[1][3] == -3


def test_cancel_and_empty_write_nothing(viewer, tmp_path, monkeypatch):
    import services.lmv_export as ex
    monkeypatch.setattr(ex, "export_xlsx", lambda *a, **k: pytest.fail("should not write"))
    monkeypatch.setattr(QFileDialog, "getSaveFileName", staticmethod(lambda *a, **k: ("", "")))
    viewer._export()
    said = []
    monkeypatch.setattr(QMessageBox, "information", staticmethod(lambda *a, **k: said.append(a[2])))
    viewer._search_box.setText("zzz")
    viewer._export()
    assert said and "Nothing to export" in said[0]
