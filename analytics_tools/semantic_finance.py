"""Schema-semantic financial field discovery and PostgreSQL aggregation SQL.

This module deliberately returns schema metadata and SQL only. It never fetches
or forwards source rows to an LLM. Ambiguous mappings are surfaced for user
confirmation rather than guessed.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, asdict
from typing import Any

PERIODS = {"monthly": "month", "quarterly": "quarter", "yearly": "year"}

SIGNALS = {
    "revenue": ("revenue", "sales", "sale_amount", "turnover", "gross_sales",
                "net_sales", "order_total", "invoice_total", "line_total",
                "total_amount", "selling_price"),
    "cogs": ("cogs", "cost_of_goods", "cost_of_sales", "product_cost",
             "unit_cost", "purchase_cost", "cost_price", "direct_cost"),
    "operating_expenses": ("operating_expense", "operating_cost", "opex",
                           "overhead", "admin_expense", "rent", "payroll_cost"),
    "tax": ("tax", "tax_amount", "vat", "gst", "sales_tax"),
    "receivables": ("accounts_receivable", "receivable", "ar_balance",
                    "amount_due", "outstanding_customer"),
    "payables": ("accounts_payable", "payable", "ap_balance",
                 "supplier_due", "outstanding_vendor"),
    "cash_in": ("cash_in", "cash_received", "cash_receipt", "inflow"),
    "cash_out": ("cash_out", "cash_paid", "cash_payment", "outflow"),
    "date": ("date", "created_at", "order_date", "invoice_date",
             "transaction_date", "sale_date", "period_date"),
    "quantity": ("quantity", "qty", "units", "units_sold"),
    "unit_price": ("unit_price", "selling_price", "sale_price", "price"),
    "unit_cost": ("unit_cost", "cost_price", "purchase_price"),
}
NUMERIC = re.compile(r"(int|numeric|decimal|float|double|real|money)", re.I)
DATE = re.compile(r"(date|timestamp)", re.I)


@dataclass(frozen=True)
class Candidate:
    table: str
    column: str
    meaning: str
    confidence: float
    reason: str


def _norm(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", value.casefold()).strip("_")


def discover_financial_fields(schema: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """Find candidate mappings. A mapping is automatic only when unambiguous."""
    candidates: dict[str, list[Candidate]] = {k: [] for k in SIGNALS}
    for table, metadata in schema.items():
        table_words = set(re.findall(r"[a-z0-9]+", table.casefold()))
        for col in metadata.get("columns", []):
            name, sql_type = col.get("name", ""), col.get("type", "")
            normalized = _norm(name)
            for meaning, aliases in SIGNALS.items():
                is_date = meaning == "date" and bool(DATE.search(sql_type))
                is_numeric = bool(NUMERIC.search(sql_type))
                if meaning == "date" and not is_date:
                    continue
                if meaning != "date" and not is_numeric:
                    continue
                score = 0.0
                reason = []
                if normalized in aliases:
                    score += 0.85
                    reason.append("exact semantic synonym")
                elif any(alias in normalized for alias in aliases):
                    score += 0.65
                    reason.append("semantic synonym")
                if is_date:
                    score = max(score, 0.85)
                    reason.append("date-compatible type")
                if meaning in ("revenue", "cogs") and (
                    {"sales", "sale", "orders", "order", "invoice", "invoices"} & table_words
                ):
                    score += 0.10
                    reason.append("supporting table context")
                if meaning == "operating_expenses" and (
                    {"expense", "expenses", "overhead", "payroll"} & table_words
                ):
                    score += 0.10
                    reason.append("supporting table context")
                if score:
                    candidates[meaning].append(Candidate(
                        table, name, meaning, min(score, 0.99), "; ".join(reason)
                    ))
    result = {}
    for meaning, items in candidates.items():
        items.sort(key=lambda c: (-c.confidence, c.table, c.column))
        top = items[0] if items else None
        clear = bool(top and top.confidence >= 0.80 and
                     (len(items) == 1 or top.confidence - items[1].confidence >= 0.15))
        result[meaning] = {
            "selected": asdict(top) if clear else None,
            "needs_confirmation": bool(items) and not clear,
            "candidates": [asdict(x) for x in items],
        }
    return result


def financial_metric_gaps(fields: dict[str, Any]) -> dict[str, list[str]]:
    """Return explicit prerequisites for each requested financial metric."""
    have = {k for k, v in fields.items() if v.get("selected")}
    return {
        "revenue": [] if "revenue" in have else ["revenue amount or unit price × quantity"],
        "cogs": [] if "cogs" in have else ["cost-of-goods amount or unit cost × quantity"],
        "gross_profit": [x for x in ("revenue", "cogs") if x not in have],
        "gross_margin": [x for x in ("revenue", "cogs") if x not in have],
        "operating_expenses": [] if "operating_expenses" in have else ["operating-expense amount"],
        "net_profit": [x for x in ("revenue", "cogs", "operating_expenses") if x not in have],
        "net_margin": [x for x in ("revenue", "cogs", "operating_expenses") if x not in have],
        "tax": [] if "tax" in have else ["tax amount"],
        "receivables": [] if "receivables" in have else ["accounts-receivable balance or transactions"],
        "payables": [] if "payables" in have else ["accounts-payable balance or transactions"],
        "cash_flow": [x for x in ("cash_in", "cash_out") if x not in have],
    }


def _quote(identifier: str) -> str:
    if not isinstance(identifier, str) or not identifier or "\x00" in identifier:
        raise ValueError("Invalid SQL identifier")
    return '"' + identifier.replace('"', '""') + '"'


def build_period_financial_sql(
    *, schema_name: str, table_name: str, date_column: str,
    revenue_expression: str, cogs_expression: str,
    operating_expense_expression: str, period: str = "monthly",
) -> str:
    """Build a single PostgreSQL aggregate query; expressions must be trusted
    compiler output, never raw user text. Identifiers are quoted here.
    """
    if period not in PERIODS:
        raise ValueError(f"period must be one of {', '.join(PERIODS)}")
    table = f"{_quote(schema_name)}.{_quote(table_name)}"
    day = f"{_quote(date_column)}"
    bucket = f"date_trunc('{PERIODS[period]}', {day})"
    revenue = f"SUM({revenue_expression})"
    cogs = f"SUM({cogs_expression})"
    opex = f"SUM({operating_expense_expression})"
    return f"""
SELECT {bucket} AS period_start,
       {revenue} AS revenue,
       {cogs} AS cogs,
       ({revenue}) - ({cogs}) AS gross_profit,
       100.0 * (({revenue}) - ({cogs})) / NULLIF(({revenue}), 0) AS gross_margin_pct,
       {opex} AS operating_expenses,
       (({revenue}) - ({cogs}) - ({opex})) AS net_profit,
       100.0 * (({revenue}) - ({cogs}) - ({opex})) / NULLIF(({revenue}), 0) AS net_margin_pct
FROM {table}
WHERE {day} IS NOT NULL
GROUP BY 1
ORDER BY 1
""".strip()
