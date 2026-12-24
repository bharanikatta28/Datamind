"""Write table records to CSV or Excel. Local only: nothing here talks to an LLM.

Both writers take rows in batches, so a large table is never held in memory
as a whole (CSV streams; Excel is capped, see EXCEL_MAX_ROWS)."""
import csv
import io
import re
from datetime import date, datetime, time
from decimal import Decimal

EXCEL_MAX_ROWS = 1_048_575
_FORMULA_START = ("=", "+", "-", "@", "\t", "\r")
_ILLEGAL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


def safe_text(value):
    """Stop spreadsheet programs from running text such as =HYPERLINK(...) as a formula."""
    if isinstance(value, str) and value.startswith(_FORMULA_START):
        return "'" + value
    return value


def csv_stream(columns, batches):
    """Yield CSV text chunks. Starts with a BOM so Excel reads UTF-8 (₹, é) correctly."""
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow([safe_text(c) for c in columns])
    yield "\ufeff" + buffer.getvalue()
    for batch in batches:
        buffer.seek(0)
        buffer.truncate()
        writer.writerows([[_plain(v) for v in row] for row in batch])
        yield buffer.getvalue()


def _plain(value):
    """Text for CSV. Real text is protected against formulas; numbers and dates are not touched."""
    if isinstance(value, str):
        return safe_text(value)
    if value is None or isinstance(value, (int, float, bool)):
        return value
    if isinstance(value, (date, datetime, time)):
        return value.isoformat()
    return str(value)


def _cell(value):
    if isinstance(value, str):
        return safe_text(_ILLEGAL.sub("", value))
    if value is None or isinstance(value, (int, float, bool, Decimal, date)):
        if isinstance(value, datetime) and value.tzinfo:
            return value.replace(tzinfo=None)
        return value
    if isinstance(value, time):
        return value.replace(tzinfo=None)
    return safe_text(_ILLEGAL.sub("", str(value)))


def excel_bytes(columns, batches, sheet_name="Records", total_rows=None) -> bytes:
    from openpyxl import Workbook

    if total_rows is not None and total_rows > EXCEL_MAX_ROWS:
        raise ValueError("Too many rows for one Excel sheet. Export as CSV instead.")

    workbook = Workbook(write_only=True)
    sheet = workbook.create_sheet(sheet_name[:31])
    sheet.append([safe_text(c) for c in columns])
    written = 0
    for batch in batches:
        for row in batch:
            if written >= EXCEL_MAX_ROWS:
                workbook.close()
                raise ValueError("Too many rows for one Excel sheet. Export as CSV instead.")
            sheet.append([_cell(v) for v in row])
            written += 1
    out = io.BytesIO()
    workbook.save(out)
    return out.getvalue()
