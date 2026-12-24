import datetime as dt
import io
from decimal import Decimal

import pytest
from openpyxl import load_workbook

from analytics_tools import export

COLUMNS = ["id", "name", "amount", "when"]
ROWS = [[1, "Asha ₹", Decimal("12.50"), dt.date(2026, 1, 5)],
        [2, "=HYPERLINK(\"http://x\")", Decimal("-3"), None],
        [3, "-5 units", -4, dt.datetime(2026, 2, 1, 9, 30)]]


def test_csv_streams_in_batches_with_bom_and_formula_protection():
    text = "".join(export.csv_stream(COLUMNS, [ROWS[:1], ROWS[1:]]))
    lines = text.splitlines()
    assert text.startswith("\ufeffid,name,amount,when")
    assert "₹" in text
    assert "'=HYPERLINK" in text and "'-5 units" in text
    assert lines[2].split(",")[2] == "-3"


def test_empty_table_gives_header_only():
    assert "".join(export.csv_stream(COLUMNS, [])).strip("\ufeff\r\n") == "id,name,amount,when"


def test_excel_round_trip_keeps_numbers_and_dates():
    book = load_workbook(io.BytesIO(export.excel_bytes(COLUMNS, [ROWS])))
    rows = list(book.active.iter_rows(values_only=True))
    assert rows[0] == tuple(COLUMNS)
    assert rows[1][2] == 12.5 and rows[2][2] == -3 and rows[3][2] == -4
    assert rows[2][1].startswith("'=")


def test_excel_row_limit_is_checked_before_writing(monkeypatch):
    monkeypatch.setattr(export, "EXCEL_MAX_ROWS", 2)
    with pytest.raises(ValueError, match="CSV"):
        export.excel_bytes(COLUMNS, [ROWS], total_rows=3)
