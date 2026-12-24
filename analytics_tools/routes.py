from sqlalchemy.exc import DataError, ProgrammingError
from fastapi import APIRouter, HTTPException, Response
from fastapi.responses import StreamingResponse
from sqlalchemy import func, select

from agents.permission_service import PermissionService
from analytics_tools import analysis, export, insights, pdf_report, report_summary
from database.executor import read_only_engine
from database.schema_discovery import discover_schema

router = APIRouter(prefix="/insights")


def _schema():
    return PermissionService().filter_schema(discover_schema())


def _safe(action):
    try:
        return action()
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error))
    except (ProgrammingError, DataError):
        raise HTTPException(status_code=422, detail=(
            "These columns can't be used for this report. Pick a date column "
            "and a numeric amount column."))


@router.get("/quality")
def quality(table: str):
    return _safe(lambda: insights.quality_report(read_only_engine, _schema(), table))


@router.get("/forecast")
def predict(table: str, date_column: str, amount_column: str, periods: int = 3):
    def run():
        history = insights.monthly_totals(read_only_engine, _schema(), table, date_column, amount_column)
        return {"history": history, "forecast": insights.forecast(history, min(max(periods, 1), 12)),
                "note": "Linear trend estimate, not a guarantee. Seasonality is not modelled."}
    return _safe(run)


def _report_data(table, date_column, amount_column, period):
    schema = _schema()
    history = insights.period_totals(read_only_engine, schema, table, date_column, amount_column, period)
    insights.validate_period_history(history, period)
    quality = insights.quality_report(read_only_engine, schema, table)
    parts = insights.breakdowns(read_only_engine, schema, table, amount_column)
    label = f"{amount_column} in {table.rsplit('.', 1)[-1]}"
    return history, report_summary.next_periods(history, period), quality, label, parts


@router.get("/summary")
def summary(table: str, date_column: str, amount_column: str, period: str = "monthly"):
    """Rule-based summary over PostgreSQL aggregates; no raw rows reach Python."""
    def run():
        history, predicted, quality, label, parts = _report_data(table, date_column, amount_column, period)
        return report_summary.summarize(history, predicted, quality, label, period, parts)
    return _safe(run)


@router.get("/report.xlsx")
def report(table: str, date_column: str, amount_column: str, period: str = "monthly"):
    def run():
        history, predicted, quality, label, parts = _report_data(table, date_column, amount_column, period)
        content = insights.excel_report(history, predicted, quality, label, period, parts)
        return Response(content, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                        headers={"Content-Disposition": "attachment; filename=datamind_report.xlsx"})
    return _safe(run)


@router.get("/report.pdf")
def pdf(table: str, date_column: str, amount_column: str, period: str = "monthly"):
    def run():
        history, predicted, quality, label, parts = _report_data(table, date_column, amount_column, period)
        content = pdf_report.build(label, history, predicted, quality, period, parts)
        return Response(content, media_type="application/pdf",
                        headers={"Content-Disposition": "attachment; filename=datamind_report.pdf"})
    return _safe(run)


@router.get("/employees")
def employees(table: str, group_column: str, salary_column: str = None):
    def run():
        schema = _schema()
        names = {c["name"] for c in schema.get(table, {}).get("columns", [])}
        if group_column not in names or (salary_column and salary_column not in names):
            raise ValueError("Unknown or restricted table or column")
        return analysis.employee_summary(read_only_engine, schema, table, group_column, salary_column)
    return _safe(run)


@router.get("/sales")
def sales(table: str, amount_column: str, group_column: str, top: int = 10):
    return _safe(lambda: insights.sales_summary(
        read_only_engine, _schema(), table, amount_column, group_column, min(max(top, 1), 100)))


@router.get("/finance")
def finance(table: str, revenue: str, cost: str = None, expense: str = None, tax: str = None):
    return _safe(lambda: insights.finance_summary(
        read_only_engine, _schema(), table, revenue, cost, expense, tax))


BATCH_ROWS = 5000


def _file_name(table: str, extension: str) -> str:
    safe = "".join(ch if ch.isalnum() or ch in "._-" else "_" for ch in table)
    return f"{safe}.{extension}"


def _batches(source, query):
    """Read in batches so a large table is never loaded whole."""
    with source.connect().execution_options(stream_results=True) as conn:
        for batch in conn.execute(query).partitions(BATCH_ROWS):
            yield [tuple(row) for row in batch]


@router.get("/export.csv")
def export_csv(table: str):
    """All permitted columns of one table as CSV. Streamed; records stay in this app."""
    def run():
        target = insights._table(_schema(), table)
        names = [c.name for c in target.columns]
        return StreamingResponse(
            export.csv_stream(names, _batches(read_only_engine, select(target))),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{_file_name(table, "csv")}"'})
    return _safe(run)


@router.get("/export.xlsx")
def export_xlsx(table: str):
    def run():
        target = insights._table(_schema(), table)
        with read_only_engine.connect() as conn:
            total = conn.scalar(select(func.count()).select_from(target))
        content = export.excel_bytes([c.name for c in target.columns],
                                     _batches(read_only_engine, select(target)),
                                     sheet_name=table.rsplit(".", 1)[-1], total_rows=total)
        return Response(content, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                        headers={"Content-Disposition": f'attachment; filename="{_file_name(table, "xlsx")}"'})
    return _safe(run)
