import re
import unicodedata
from datetime import date
from io import BytesIO
from pathlib import Path
from zipfile import BadZipFile, ZipFile

import pandas as pd
from openpyxl.utils.exceptions import InvalidFileException
from sqlalchemy import inspect

from analytics_tools import text_values
from database.connection import engine


MAX_UPLOAD_BYTES = 10 * 1024 * 1024
MAX_IMPORT_ROWS = 50000
MAX_IMPORT_COLUMNS = 100
MAX_WORKBOOK_UNCOMPRESSED_BYTES = 50 * 1024 * 1024
MAX_WORKBOOK_FILES = 10000
MAX_IMPORT_WORKSHEETS = 50
ALL_SHEETS = "*"


def normalize_table_name(table_name):
    normalized = str(table_name).strip()
    if not re.fullmatch(r"[a-z][a-z0-9_]{0,62}", normalized):
        raise ValueError(
            "Table name must start with a lowercase letter and contain only "
            "lowercase letters, numbers, or underscores (max 63 characters)."
        )
    return normalized


def _normalize_column_name(column, index):
    ascii_name = (
        unicodedata.normalize("NFKD", str(column))
        .encode("ascii", "ignore")
        .decode("ascii")
    )
    normalized = re.sub(r"[^a-zA-Z0-9]+", "_", ascii_name)
    normalized = normalized.strip("_").lower()
    if not normalized:
        normalized = f"column_{index}"
    if normalized[0].isdigit():
        normalized = f"column_{normalized}"
    return normalized[:63].rstrip("_")


def convert_text_columns(dataframe):
    """Store text dates as DATE and text amounts as numbers in the new table.

    A column is converted only when every filled value can be read, so nothing
    is lost; otherwise it stays text and reports read it on the fly."""
    for name in dataframe.columns:
        series = dataframe[name]
        if not (series.dtype == object or isinstance(series.dtype, pd.StringDtype)):
            continue
        filled = series.dropna()
        if filled.empty or not all(isinstance(v, str) for v in filled):
            continue
        kind = text_values.column_kind(name, filled, share=1.0)
        if kind == "date" and not any(text_values.is_empty(v) for v in filled):
            day_first = text_values.day_comes_first(filled)
            if not any(":" in v for v in filled):
                dataframe[name] = pd.Series(
                    [None if pd.isna(v) else text_values.parse_date(v, day_first) for v in series],
                    index=series.index, dtype=object)
        elif kind == "number" and not any(text_values.is_empty(v) for v in filled):
            if not any(sum(ch.isdigit() for ch in v) > 15 for v in filled):
                numbers = pd.to_numeric(pd.Series(
                    [None if pd.isna(v) else text_values.parse_number(v) for v in series],
                    index=series.index, dtype=object))
                if (numbers.dropna() % 1 == 0).all():
                    numbers = numbers.astype("Int64")
                dataframe[name] = numbers


def column_type_label(series) -> str:
    filled = series.dropna()
    if series.dtype == object and not filled.empty and all(isinstance(v, date) for v in filled):
        return "date"
    return str(series.dtype)


def readable_dates(dataframe):
    """A copy for the preview that shows 2025-04-13 instead of a timestamp."""
    shown = dataframe.copy()
    for name in shown.columns:
        if column_type_label(shown[name]) == "date":
            shown[name] = [None if pd.isna(v) else v.isoformat() for v in shown[name]]
    return shown


def read_upload_file(file_name, content, sheet_name=""):
    if len(content) > MAX_UPLOAD_BYTES:
        raise ValueError("File exceeds the 10 MB upload limit.")

    extension = Path(file_name or "").suffix.casefold()
    sheet_names = []
    selected_sheet = ""

    try:
        if extension == ".csv":
            if sheet_name:
                raise ValueError("CSV files do not have worksheets.")
            options = {"encoding": "utf-8-sig", "nrows": MAX_IMPORT_ROWS + 1}
            raw = pd.read_csv(BytesIO(content), dtype=str, **options)
            as_text = {
                name: str for name in raw.columns
                if raw[name].str.match(r"0\d+$", na=False).any()
            }
            dataframe = pd.read_csv(BytesIO(content), dtype=as_text, **options)
        elif extension == ".xlsx":
            with ZipFile(BytesIO(content)) as archive:
                entries = archive.infolist()
                if len(entries) > MAX_WORKBOOK_FILES:
                    raise ValueError("The Excel workbook contains too many files.")
                uncompressed_size = sum(entry.file_size for entry in entries)
                if uncompressed_size > MAX_WORKBOOK_UNCOMPRESSED_BYTES:
                    raise ValueError(
                        "The expanded Excel workbook exceeds the 50 MB limit."
                    )

            with pd.ExcelFile(
                BytesIO(content),
                engine="openpyxl",
            ) as workbook:
                sheet_names = workbook.sheet_names
                if not sheet_names:
                    raise ValueError(
                        "The Excel workbook does not contain a worksheet."
                    )
                selected_sheet = sheet_name or sheet_names[0]
                if selected_sheet not in sheet_names:
                    raise ValueError(
                        "The selected worksheet is not in this workbook."
                    )
                dataframe = pd.read_excel(
                    workbook,
                    sheet_name=selected_sheet,
                    nrows=MAX_IMPORT_ROWS + 1,
                )
        else:
            raise ValueError("Only .csv and .xlsx files are supported.")
    except (
        BadZipFile,
        InvalidFileException,
        UnicodeDecodeError,
        pd.errors.EmptyDataError,
        pd.errors.ParserError,
    ) as exc:
        raise ValueError(f"Could not read the uploaded file: {exc}") from exc

    if dataframe.empty:
        raise ValueError("The selected file or worksheet contains no data rows.")
    if len(dataframe) > MAX_IMPORT_ROWS:
        raise ValueError(
            f"Imports are limited to {MAX_IMPORT_ROWS:,} rows per file."
        )
    if len(dataframe.columns) > MAX_IMPORT_COLUMNS:
        raise ValueError(
            f"Imports are limited to {MAX_IMPORT_COLUMNS} columns per file."
        )

    normalized_columns = [
        _normalize_column_name(column, index)
        for index, column in enumerate(dataframe.columns, start=1)
    ]
    if len(set(normalized_columns)) != len(normalized_columns):
        raise ValueError(
            "Column headers must be unique after converting them to "
            "database-safe names."
        )
    dataframe.columns = normalized_columns
    convert_text_columns(dataframe)

    return dataframe, sheet_names, selected_sheet


def table_exists(table_name, bind=engine):
    schema = "public" if bind.dialect.name == "postgresql" else None
    return inspect(bind).has_table(table_name, schema=schema)


def create_table_from_dataframe(dataframe, table_name, bind=engine):
    table_name = normalize_table_name(table_name)
    schema = "public" if bind.dialect.name == "postgresql" else None

    if table_exists(table_name, bind=bind):
        raise ValueError(
            f"Table '{table_name}' already exists. Choose a new table name."
        )

    with bind.begin() as connection:
        dataframe.to_sql(
            table_name,
            connection,
            schema=schema,
            if_exists="fail",
            index=False,
            method="multi",
            chunksize=500,
        )

    from database.schema_discovery import refresh_schema

    refresh_schema()
    return len(dataframe)


def _sheet_table_part(sheet_name):
    ascii_name = (
        unicodedata.normalize("NFKD", str(sheet_name))
        .encode("ascii", "ignore")
        .decode("ascii")
    )
    part = re.sub(r"[^a-z0-9]+", "_", ascii_name.casefold()).strip("_")
    if not part:
        part = "sheet"
    if not part[0].isalpha():
        part = f"sheet_{part}"
    return part


def sheet_table_name(prefix, sheet_name):
    """Table name for one worksheet: <prefix>_<sheet>, at most 63 characters."""
    part = _sheet_table_part(sheet_name)[:62]
    room = 63 - len(part) - 1
    prefix = str(prefix)[:room].rstrip("_") if room > 0 else ""
    name = f"{prefix}_{part}" if prefix else part
    return normalize_table_name(name.rstrip("_"))


def list_worksheets(file_name, content):
    if Path(file_name or "").suffix.casefold() != ".xlsx":
        raise ValueError("Importing all worksheets needs an .xlsx workbook.")
    if len(content) > MAX_UPLOAD_BYTES:
        raise ValueError("File exceeds the 10 MB upload limit.")
    try:
        with ZipFile(BytesIO(content)) as archive:
            entries = archive.infolist()
            if len(entries) > MAX_WORKBOOK_FILES:
                raise ValueError("The Excel workbook contains too many files.")
            if sum(entry.file_size for entry in entries) > MAX_WORKBOOK_UNCOMPRESSED_BYTES:
                raise ValueError("The expanded Excel workbook exceeds the 50 MB limit.")
        with pd.ExcelFile(BytesIO(content), engine="openpyxl") as workbook:
            return list(workbook.sheet_names)
    except (BadZipFile, InvalidFileException) as exc:
        raise ValueError(f"Could not read the uploaded file: {exc}") from exc


def read_all_worksheets(file_name, content, prefix):
    """Reads every worksheet that has data.

    Returns (items, skipped, sheet_names) where each item is
    {"sheet", "table_name", "dataframe"}.
    """
    sheet_names = list_worksheets(file_name, content)
    if len(sheet_names) > MAX_IMPORT_WORKSHEETS:
        raise ValueError(
            f"Workbooks with more than {MAX_IMPORT_WORKSHEETS} worksheets "
            "cannot be imported at once."
        )

    items, skipped, used_names = [], [], {}
    for sheet in sheet_names:
        try:
            dataframe, _, _ = read_upload_file(file_name, content, sheet)
        except ValueError as exc:
            if "no data rows" in str(exc):
                skipped.append({"sheet": sheet, "reason": "No data rows."})
                continue
            raise ValueError(f"Worksheet '{sheet}': {exc}") from exc
        table_name = sheet_table_name(prefix, sheet)
        if table_name in used_names:
            raise ValueError(
                f"Worksheets '{used_names[table_name]}' and '{sheet}' would "
                f"both become table '{table_name}'. Rename one of them."
            )
        used_names[table_name] = sheet
        items.append(
            {"sheet": sheet, "table_name": table_name, "dataframe": dataframe}
        )
    if not items:
        raise ValueError("None of the worksheets contain data rows.")
    return items, skipped, sheet_names


def create_tables_from_worksheets(items, bind=engine):
    """Creates every table in one transaction: all of them or none."""
    schema = "public" if bind.dialect.name == "postgresql" else None
    existing = [
        item["table_name"]
        for item in items
        if table_exists(item["table_name"], bind=bind)
    ]
    if existing:
        raise ValueError(
            f"These tables already exist: {', '.join(existing)}. "
            "Delete them first or import a different file."
        )

    with bind.begin() as connection:
        for item in items:
            item["dataframe"].to_sql(
                item["table_name"],
                connection,
                schema=schema,
                if_exists="fail",
                index=False,
                method="multi",
                chunksize=500,
            )

    from database.schema_discovery import refresh_schema

    refresh_schema()
    return {item["table_name"]: len(item["dataframe"]) for item in items}
