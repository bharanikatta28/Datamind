"""Local business insights. No LLM calls: results never leave the app."""
from analytics_tools.semantic_finance import is_outgoing
import logging
from datetime import date, timedelta
from io import BytesIO

import numpy as np
from openpyxl import Workbook
from openpyxl.chart import LineChart, Reference
from sqlalchemy import and_, column, distinct, func, literal_column, select, table, cast, Text

from analytics_tools import quality_rules, report_summary, text_values

logger = logging.getLogger(__name__)

MIN_MONTHS = 6


def _table(schema: dict, name: str):
    if name not in schema:
        raise ValueError("Unknown or restricted table")
    owner, _, short = name.rpartition(".")
    cols = [column(c["name"]) for c in schema[name]["columns"]]
    return table(short, *cols, schema=owner or None)


def quality_report(engine, schema: dict, name: str) -> dict:
    t = _table(schema, name)
    keys = set(schema[name].get("primary_keys", []))
    data_cols = [c for c in t.columns if c.name not in keys]
    with engine.connect() as conn:
        numbers = [
            info["name"] for info in schema[name]["columns"]
            if info["name"] not in keys and "INTERVAL" not in info["type"].upper()
            and any(k in info["type"].upper()
                    for k in ("INT", "NUMERIC", "DECIMAL", "FLOAT", "DOUBLE", "REAL"))
        ]
        columns = list(t.columns)
        counts = conn.execute(select(
            func.count(),
            *[func.count(c) for c in columns],
            *[func.count().filter(t.c[n] < 0) for n in numbers],
        ).select_from(t)).one()
        total = counts[0]
        missing = {c.name: total - n for c, n in zip(columns, counts[1:]) if total - n}
        negatives = {n: v for n, v in zip(numbers, counts[1 + len(columns):]) if v}
        duplicates = 0
        if data_cols:
            json_cols = {i["name"] for i in schema[name]["columns"] if i["type"].upper() == "JSON"}
            keys_by_value = [cast(c, Text) if c.name in json_cols else c for c in data_cols]
            groups = (select(func.count().label("n")).select_from(t)
                      .group_by(*keys_by_value).having(func.count() > 1).subquery())
            duplicates = conn.scalar(select(func.coalesce(func.sum(groups.c.n - 1), 0)))
    return {"table": name, "rows": total, "missing_values": missing,
            "duplicate_rows": int(duplicates), "negative_values": negatives,
            "issues": data_quality_issues(engine, schema, name)}


def data_quality_issues(engine, schema: dict, name: str) -> list:
    """Invalid emails and phones, stray spaces, inconsistent spellings. All counting is
    done inside PostgreSQL, so no rows are loaded here. A failed check is skipped, not fatal."""
    t = _table(schema, name)
    info = schema[name]
    issues = []
    for col_name, rule in quality_rules.rules_for(info["columns"], info.get("primary_keys", [])):
        c = t.c[col_name]
        present = and_(c.is_not(None), func.trim(c) != "")
        if rule == "email":
            query = select(func.count()).select_from(t).where(present, c.op("!~")(quality_rules.EMAIL_PATTERN))
        elif rule == "phone":
            low, high = quality_rules.PHONE_DIGITS
            digits = func.length(func.regexp_replace(c, "[^0-9]", "", "g"))
            query = select(func.count()).select_from(t).where(present, (digits < low) | (digits > high))
        elif rule == "whitespace":
            query = select(func.count()).select_from(t).where(c.is_not(None), c != func.trim(c))
        else:
            query = select(func.count(distinct(c)) - func.count(distinct(func.lower(func.trim(c))))).select_from(t)
        try:
            with engine.connect() as conn:
                affected = int(conn.scalar(query) or 0)
        except Exception:
            logger.warning("Quality check %s on %s.%s was skipped", rule, name, col_name)
            continue
        if affected > 0:
            issues.append({"table": name, "column": col_name, "problem": quality_rules.PROBLEMS[rule],
                           "affected": affected, "suggestion": quality_rules.SUGGESTIONS[rule]})
    return sorted(issues, key=lambda item: -item["affected"])


PERIODS = {"daily": "day", "weekly": "week", "monthly": "month", "quarterly": "quarter", "annual": "year"}
MIN_PERIODS = {"daily": 7, "weekly": 6, "monthly": 6, "quarterly": 4, "annual": 2}


_TEXT_TYPES = ("TEXT", "VARCHAR", "CHAR")
_SAMPLE_ROWS = 200


def _is_text(kind: str) -> bool:
    return kind.upper().startswith(_TEXT_TYPES)


def text_column_kinds(engine, schema: dict, name: str) -> dict:
    """{column: 'date' or 'number'} for text columns that hold dates or numbers."""
    t = _table(schema, name)
    columns = [c["name"] for c in schema[name]["columns"] if _is_text(c["type"])]
    found = {}
    if not columns:
        return found
    with engine.connect() as conn:
        for col in columns:
            value = func.trim(t.c[col])
            sample = conn.scalars(select(value).where(value != "").limit(_SAMPLE_ROWS)).all()
            kind = text_values.column_kind(col, sample)
            if kind:
                found[col] = kind
    return found


def _text_period_totals(engine, t, date_column, amount_column, period, amount_as_text):
    """For text dates or amounts: PostgreSQL groups equal values, Python reads them."""
    day, amount = t.c[date_column], t.c[amount_column]
    if amount_as_text:
        query = select(day, amount, func.count()).select_from(t).group_by(day, amount)
    else:
        query = select(day, func.sum(amount), literal_column("1")).select_from(t).group_by(day)
    with engine.connect() as conn:
        rows = conn.execute(query).all()
    return text_values.period_sums(rows, period, date_column, amount_column)


def period_totals(engine, schema: dict, name: str, date_column: str, amount_column: str, period: str = "monthly"):
    """Return period-level aggregates only. PostgreSQL performs the bucketing and SUM."""
    if period not in PERIODS:
        raise ValueError("Period must be daily, weekly, monthly, quarterly or annual")
    t = _table(schema, name)
    if date_column not in t.c or amount_column not in t.c:
        raise ValueError("Unknown or restricted column")
    day = t.c[date_column]
    dialect = engine.dialect.name
    kinds = {c["name"]: c.get("type", "").upper() for c in schema[name]["columns"]}
    amount_as_text = _is_text(kinds[amount_column]) or "MONEY" in kinds[amount_column]
    if amount_as_text or _is_text(kinds[date_column]):
        history = _text_period_totals(engine, t, date_column, amount_column, period, amount_as_text)
        current = text_values.period_key(date.today(), period)
        return [(key, value) for key, value in history if key < current]
    if dialect == "sqlite":
        unit = {"daily": "%Y-%m-%d", "weekly": "%Y-%W", "monthly": "%Y-%m", "quarterly": "%Y", "annual": "%Y"}[period]
        bucket = func.strftime(unit, day)
        if period == "quarterly":
            bucket = func.printf("%s-Q%d", func.strftime("%Y", day), ((func.cast(func.strftime("%m", day), __import__('sqlalchemy').Integer) - 1) / 3) + 1)
    else:
        bucket = func.date_trunc(PERIODS[period], day)
    query = (select(bucket.label("period"), func.sum(t.c[amount_column]).label("total"))
             .where(day.is_not(None)).group_by(bucket).order_by(bucket))
    with engine.connect() as conn:
        rows = conn.execute(query).all()
    if not rows:
        history = []
    else:
        history = [(str(key.date() if hasattr(key, "date") else key), float(value or 0)) for key, value in rows]
        from datetime import datetime, timedelta
        if dialect == "sqlite" and period == "weekly":
            normalized=[]
            for key, value in history:
                y, w = map(int, key.split('-'))
                normalized.append((datetime.strptime(f"{y}-{w}-1", "%Y-%W-%w").strftime("%Y-%m-%d"), value))
            history=normalized
        elif period == "quarterly":
            if dialect == "sqlite":
                history=[(key, value) for key,value in history]
            else:
                history=[(f"{key[:4]}-Q{(int(key[5:7])-1)//3+1}", value) for key,value in history]
        elif period == "annual":
            history=[(key[:4], value) for key,value in history]
        elif period == "monthly":
            history=[(key[:7], value) for key,value in history]
        now = datetime.now()
        if period == "daily": current = now.strftime("%Y-%m-%d")
        elif period == "weekly": current = (now - timedelta(days=now.weekday())).strftime("%Y-%m-%d")
        elif period == "monthly": current = now.strftime("%Y-%m")
        elif period == "quarterly": current = f"{now.year}-Q{(now.month-1)//3+1}"
        else: current = str(now.year)
        history = [(key, value) for key, value in history if key < current]
    return history


def monthly_totals(engine, schema: dict, name: str, date_column: str, amount_column: str):
    return period_totals(engine, schema, name, date_column, amount_column, "monthly")


def validate_period_history(history, period: str):
    minimum = MIN_PERIODS[period]
    if len(history) < minimum:
        unit = {"daily": "days", "weekly": "weeks", "monthly": "months", "quarterly": "quarters", "annual": "years"}[period]
        raise ValueError(f"Not enough data for a {period} report: need at least {minimum} complete {unit}; found {len(history)}. Choose a longer reporting period or add more historical data.")


def forecast(history: list, periods: int = 3) -> list:
    if len(history) < MIN_MONTHS:
        raise ValueError(f"Need at least {MIN_MONTHS} complete months, found {len(history)}")
    values = [v for _, v in history]
    slope, start = np.polyfit(range(len(values)), values, 1)
    y, m = map(int, history[-1][0].split("-"))
    out = []
    for step in range(periods):
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
        estimate = start + slope * (len(values) + step)
        out.append((f"{y}-{m:02d}", round(max(float(estimate), 0.0), 2)))
    return out


_PERSONAL = ("name", "email", "phone", "mobile", "address", "password", "token", "note", "description",
             "comment", "salary", "dob", "birth", "gender", "account", "card", "aadhaar", "pan")
_GROUPS = ("product", "category", "region", "city", "state", "country", "branch", "store", "channel",
           "segment", "type", "status", "department")


def breakdowns(engine, schema: dict, name: str, amount_column: str, limit: int = 3, top: int = 5) -> list:
    """Totals by up to three category columns. Personal and free-text columns are left out."""
    kinds = {c["name"]: c.get("type", "").upper() for c in schema[name]["columns"]}
    if not any(k in kinds.get(amount_column, "") for k in ("INT", "NUMERIC", "DECIMAL", "FLOAT", "DOUBLE", "REAL")):
        return []
    t = _table(schema, name)
    found = []
    for col, kind in kinds.items():
        words = col.casefold().split("_")
        group_word = any(w in _GROUPS for w in words)
        # "product_name" is a category, "customer_name" is a person.
        personal = any(w in _PERSONAL for w in words) and not (group_word and words[-1] == "name")
        if not _is_text(kind) or personal:
            continue
        with engine.connect() as conn:
            distinct_values, filled = conn.execute(
                select(func.count(distinct(t.c[col])), func.count(t.c[col])).select_from(t)).one()
            # Mostly-unique columns identify records, so they are not categories.
            if not 2 <= distinct_values <= 50 or distinct_values * 2 > filled:
                continue
        summary = sales_summary(engine, schema, name, amount_column, col, top)
        total = summary["total_sales"]
        if total <= 0:
            continue
        rows = [(key if key != "None" else "(blank)", value, value / total) for key, value in summary["best"]]
        found.append((not group_word, {"column": col, "rows": rows}))
    return [part for _, part in sorted(found, key=lambda item: item[0])][:limit]


def excel_report(history: list, predicted: list, quality: dict, label: str = "the total", period: str = "monthly",
                 parts: list = None) -> bytes:
    from openpyxl.styles import Font, PatternFill, Alignment
    book = Workbook()
    summary = report_summary.summarize(history, predicted, quality, label, period, parts)
    ws = book.active; ws.title = "Summary"
    ws.append(["Executive Summary"])
    for line in summary["highlights"]: ws.append([line])
    ws.append([]); ws.append(["KPIs"]); ws.append(["Metric", "Value"])
    for key, value in summary["kpis"].items(): ws.append([key, value])
    for sheet_name, heading, values in (("Key Trends", "Trend", summary["trends"]), ("Observations", "Observation", summary["observations"]), ("Risks", "Risk", summary["risks"])):
        tab=book.create_sheet(sheet_name); tab.append([heading])
        for value in values: tab.append([value])
    rec=book.create_sheet("Recommendations"); rec.append(["Priority", "Recommendation"])
    for item in summary["recommendations"]: rec.append([item["priority"].capitalize(), item["text"]])
    data=book.create_sheet("Period Data"); data.append(["Period", "Actual", "Forecast"])
    for key, value in history: data.append([key, value, None])
    for key, value in predicted: data.append([key, None, value])
    chart=LineChart(); chart.title=f"{period.capitalize()} totals"; chart.y_axis.title=label; chart.x_axis.title=period.capitalize()
    if data.max_row > 1:
        chart.add_data(Reference(data, min_col=2, max_col=3, min_row=1, max_row=data.max_row), titles_from_data=True)
        chart.set_categories(Reference(data, min_col=1, min_row=2, max_row=data.max_row)); chart.height=9; chart.width=18
        data.add_chart(chart, "E2")
    if parts:
        tab=book.create_sheet("Breakdown"); tab.append(["Grouped by", "Value", "Total", "Share of all rows"])
        for part in parts:
            for key, value, share in part["rows"]:
                tab.append([part["column"], key, value, share])
                # Table values must never be read as spreadsheet formulas.
                tab.cell(tab.max_row, 2).data_type = "s"
                tab.cell(tab.max_row, 4).number_format = "0.0%"
    checks=book.create_sheet("Data Quality"); checks.append(["Check", "Column", "Count"])
    checks.append(["Total rows", "", quality.get("rows", 0)]); checks.append(["Duplicate rows", "", quality.get("duplicate_rows", 0)])
    for kind, key in (("Missing", "missing_values"), ("Negative", "negative_values")):
        for col, count in quality.get(key, {}).items(): checks.append([kind, col, count])
    for issue in quality.get("issues", []): checks.append([issue["problem"].capitalize(), issue["column"], issue["affected"]])
    for sheet in book.worksheets:
        sheet.freeze_panes = "A2"
        for cell in sheet[1]: cell.font=Font(bold=True, color="FFFFFF"); cell.fill=PatternFill("solid", fgColor="1F3A5F")
        for column_cells in sheet.columns:
            letter=column_cells[0].column_letter
            sheet.column_dimensions[letter].width=min(70, max(14, max(len(str(c.value or "")) for c in column_cells)+2))
        for row in sheet.iter_rows():
            for cell in row: cell.alignment=Alignment(vertical="top", wrap_text=True)
    book.active=0; out=BytesIO(); book.save(out); return out.getvalue()


def sales_summary(engine, schema: dict, name: str, amount_column: str, group_column: str, top: int = 10) -> dict:
    """Totals per product, region, salesperson etc., excluding incomplete groups."""
    t = _table(schema, name)
    if amount_column not in t.c or group_column not in t.c:
        raise ValueError("Unknown or restricted column")
    amount, group = t.c[amount_column], t.c[group_column]
    total_of = func.sum(amount)
    query = (select(group, total_of).select_from(t).group_by(group)
             .having(func.count(amount) == func.count()))
    with engine.connect() as conn:
        total_rows, count, total = conn.execute(
            select(func.count(), func.count(amount), total_of).select_from(t)
        ).one()
        best = conn.execute(query.order_by(total_of.desc()).limit(top)).all()
        worst = conn.execute(query.order_by(total_of.asc()).limit(top)).all()
    complete_total = float(total) if total_rows == count and total is not None else None
    return {
        "total_sales": complete_total,
        "sales_rows": int(count or 0),
        "source_rows": int(total_rows or 0),
        "incomplete_rows": int((total_rows or 0) - (count or 0)),
        "average_per_row": round(complete_total / count, 2) if complete_total is not None and count else None,
        "best": [(str(k), float(v)) for k, v in best if v is not None],
        "worst": [(str(k), float(v)) for k, v in worst if v is not None],
    }


def finance_summary(engine, schema: dict, name: str, revenue: str, cost: str = None,
                    expense: str = None, tax: str = None) -> dict:
    """Calculate profit only when each required measure is complete for all source rows.

    NULLs are not converted to zero. Net profit follows DataMind's documented
    formula: revenue - COGS - operating expenses. Tax remains a separate measure.
    """
    t = _table(schema, name)
    if is_outgoing(name):
        raise ValueError(f"{name} records money going out and cannot be used as revenue.")
    if cost:
        cost_tokens = set(re.findall(r"[a-z0-9]+", cost.casefold()))
        if "unit" in cost_tokens or {"per", "unit"}.issubset(cost_tokens):
            raise ValueError(f"{cost} appears to be a per-unit measure. Choose an extended/total cost column.")
    chosen = {"revenue": revenue, "cost_of_goods": cost, "operating_expenses": expense, "tax": tax}
    chosen = {key: col for key, col in chosen.items() if col}
    if any(col not in t.c for col in chosen.values()):
        raise ValueError("Unknown or restricted column")

    with engine.connect() as conn:
        total_rows = int(conn.scalar(select(func.count()).select_from(t)) or 0)
        result = {}
        missing_values = {}
        for key, col in chosen.items():
            row_count, non_null_count, total = conn.execute(
                select(func.count(), func.count(t.c[col]), func.sum(t.c[col])).select_from(t)
            ).one()
            row_count, non_null_count = int(row_count or 0), int(non_null_count or 0)
            if row_count == non_null_count and total is not None:
                result[key] = float(total)
            else:
                result[key] = None
                missing_values[key] = max(0, row_count - non_null_count)

    income = result.get("revenue")

    def margin(profit):
        return round(profit / income * 100, 2) if income not in (None, 0) else None

    not_calculated = []
    if cost and income is not None and result.get("cost_of_goods") is not None:
        result["gross_profit"] = income - result["cost_of_goods"]
        result["gross_margin_percent"] = margin(result["gross_profit"])
    else:
        not_calculated.append("gross profit: requires complete revenue and COGS values")
    if cost and expense and all(result.get(key) is not None for key in
                                ("revenue", "cost_of_goods", "operating_expenses")):
        result["net_profit"] = result["revenue"] - result["cost_of_goods"] - result["operating_expenses"]
        result["net_margin_percent"] = margin(result["net_profit"])
    else:
        not_calculated.append("net profit: requires complete revenue, COGS and operating-expense values")
    if missing_values:
        result["warnings"] = [
            f"{count:,} of {total_rows:,} source rows have missing {role.replace('_', ' ')} values; "
            "affected financial metrics are unavailable."
            for role, count in missing_values.items()
        ]
    result["missing_values"] = missing_values
    result["source_rows"] = total_rows
    result["not_calculated"] = not_calculated
    return result


def inactive_customers(engine, schema: dict, name: str, customer: str, date_column: str, days: int = 180):
    """Customers in this table with no dated row in the last `days` days."""
    t = _table(schema, name)
    last = func.max(t.c[date_column])
    cutoff = date.today() - timedelta(days=days)
    query = (select(t.c[customer], last).where(t.c[customer].is_not(None))
             .group_by(t.c[customer]).having(last < cutoff).order_by(last))
    with engine.connect() as conn:
        total = conn.scalar(select(func.count()).select_from(query.order_by(None).subquery()))
        rows = conn.execute(query.limit(20)).all()
    return total, [(str(k), str(v)[:10]) for k, v in rows]


def low_stock(engine, schema: dict, name: str, label: str, stock: str, reorder: str):
    t = _table(schema, name)
    query = select(t.c[label], t.c[stock], t.c[reorder]).where(t.c[stock] <= t.c[reorder]).order_by(t.c[stock])
    with engine.connect() as conn:
        total = conn.scalar(select(func.count()).select_from(query.order_by(None).subquery()))
        rows = conn.execute(query.limit(20)).all()
    return total, [(str(a), b, c) for a, b, c in rows]
