"""Revenue, cost and profit totals. Builds the SQL; the caller runs it.

No third-party imports, so every number can be checked against a real database."""
import re
from decimal import Decimal, ROUND_HALF_UP

# Names that say "money from selling" on their own.
EXPLICIT_REVENUE = ("sales_amount", "revenue", "total_sales", "total_revenue", "net_sales")
# Names that only mean revenue when the table itself is about selling:
# purchase_orders.total_amount is money going out.
GENERIC_TOTALS = ("total_amount", "order_total", "line_total")
_SALES_WORDS = {"sale", "sales", "order", "orders", "invoice", "invoices"}
_OUTGOING_WORDS = {"purchase", "purchases", "expense", "expenses", "cost", "costs", "supplier",
                   "suppliers", "vendor", "vendors", "payroll", "refund", "refunds", "return",
                   "returns", "budget", "budgets", "quote", "quotes", "quotation", "quotations"}


def is_revenue_column(table: str, column: str) -> bool:
    words = set(re.findall(r"[a-z0-9]+", table.rsplit(".", 1)[-1].lower()))
    if words & _OUTGOING_WORDS:
        return False
    column = column.lower()
    return column in EXPLICIT_REVENUE or (column in GENERIC_TOTALS and bool(words & _SALES_WORDS))


def _quote(name: str) -> str:
    # A colon inside a quoted name must not be read as a query parameter.
    return '"' + str(name).replace('"', '""').replace(":", r"\:") + '"'


def summary_sql(table: str, columns: dict) -> str:
    """One row: total rows, rows usable for every chosen column, then for each column
    its total over all rows and over the usable rows only."""
    complete = " AND ".join(f"{_quote(c)} IS NOT NULL" for c in columns.values())
    parts = ["COUNT(*)", f"COUNT(*) FILTER (WHERE {complete})"]
    for column in columns.values():
        parts.append(f"COALESCE(SUM({_quote(column)}), 0)")
        parts.append(f"COALESCE(SUM({_quote(column)}) FILTER (WHERE {complete}), 0)")
    target = ".".join(_quote(p) for p in table.split(".", 1))
    return f"SELECT {', '.join(parts)} FROM {target}"


def _money(value) -> Decimal:
    number = Decimal(str(value))
    if not number.is_finite():
        raise ValueError("A total is not a finite number. Check for NaN or infinite values.")
    return number


def _percent(part: Decimal, whole: Decimal):
    if not whole:
        return None
    return float((part * 100 / whole).quantize(Decimal("0.01"), ROUND_HALF_UP))


def summarize(row, columns: dict) -> dict:
    """columns maps revenue / cost_of_goods / operating_expenses / tax to column names.

    Each total covers every row. A profit only uses rows that have every amount it
    needs, so a sale with no recorded cost is never counted as pure profit."""
    total_rows, complete_rows = int(row[0]), int(row[1])
    totals, matched = {}, {}
    for index, key in enumerate(columns):
        totals[key] = _money(row[2 + index * 2])
        matched[key] = _money(row[3 + index * 2])
    result = {key: float(value) for key, value in totals.items()}
    missing, warnings = [], []
    skipped = total_rows - complete_rows

    if "cost_of_goods" in columns:
        gross = matched["revenue"] - matched["cost_of_goods"]
        result["gross_profit"] = float(gross)
        result["gross_margin_percent"] = _percent(gross, matched["revenue"])
    else:
        missing.append("cost of goods (needed for gross profit)")
    if all(k in columns for k in ("cost_of_goods", "operating_expenses", "tax")):
        net = gross - matched["operating_expenses"] - matched["tax"]
        result["net_profit"] = float(net)
        result["net_margin_percent"] = _percent(net, matched["revenue"])
    else:
        missing.append("cost, expense and tax columns (all needed for net profit)")

    if skipped and len(columns) > 1:
        warnings.append(f"{skipped:,} of {total_rows:,} rows are missing one of "
                        f"{', '.join(columns.values())}; profit leaves them out.")
    result["not_calculated"] = missing
    result["incomplete_rows"] = skipped if len(columns) > 1 else 0
    result["warnings"] = warnings
    return result
