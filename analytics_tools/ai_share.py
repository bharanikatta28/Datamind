"""Privacy-first local table analysis.

This module intentionally does not send database rows, samples, categorical
values, or query results to an external LLM.  The existing analysis opt-in
switch still controls whether a table is read for this additional local
analysis, but all calculations and wording are produced inside DataMind.
"""
from __future__ import annotations

import re
from collections import Counter
from datetime import date, datetime
from decimal import Decimal, InvalidOperation

from analytics_tools.text_values import day_comes_first, is_empty, parse_date, parse_number

MAX_COLUMNS = 30

_PERSONAL = re.compile(
    r"(^|_)(e_?mail|phone|mobile|contact|address|aadhaar|aadhar|pan|passport|ssn|password|passwd|"
    r"pwd|token|secret|otp|cvv|card|account|acct|iban|ifsc|upi|dob|birth|salary|"
    r"compensation|wage|payroll|diagnosis|medical|gender|religion|race|"
    r"(customer|client|employee|staff|patient|person|first|last|full|middle|user)_?(name|id))"
    r"(s|_?(no|num|number|id))?($|_)")
_ID_COLUMN = re.compile(r"(^|_)(id|code|no|number|pin|zip|year)($|_)")


def _words(name: str) -> str:
    """customerEmail, Customer Email and customer-email -> customer_email."""
    spaced = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", str(name))
    return re.sub(r"[^a-z0-9]+", "_", spaced.lower()).strip("_")


def looks_personal(name: str) -> bool:
    return bool(_PERSONAL.search(_words(name)))


def _matches(entries, table: str, column: str) -> bool:
    column = column.casefold()
    table = table.casefold()
    for entry in entries:
        owner, _, name = str(entry).casefold().rpartition(".")
        if name == column and (
            not owner or not table or owner.rsplit(".", 1)[-1] == table.rsplit(".", 1)[-1]
        ):
            return True
    return False


def _summarise(name: str, values, row_count: int) -> dict:
    """Return aggregates only; never retain or expose individual values."""
    filled = [value for value in values if not is_empty(value)]
    summary = {
        "filled": len(filled),
        "missing": max(0, row_count - len(filled)),
    }
    if not filled:
        return summary

    numbers = [parse_number(value) for value in filled]
    if all(number is not None for number in numbers) and not _ID_COLUMN.search(_words(name)):
        decimal_values = [Decimal(str(number)) for number in numbers]
        summary.update(
            total=str(sum(decimal_values, Decimal("0"))),
            minimum=str(min(decimal_values)),
            maximum=str(max(decimal_values)),
            average=str(sum(decimal_values, Decimal("0")) / Decimal(len(decimal_values))),
        )
        return summary

    day_first = day_comes_first(filled)
    days = [parse_date(value, day_first) for value in filled]
    if all(days):
        summary.update(
            earliest=min(days).isoformat(),
            latest=max(days).isoformat(),
        )
        return summary

    normalized = [str(value).strip() for value in filled]
    counts = Counter(normalized)
    summary["distinct"] = len(counts)
    summary["repeated_rows"] = sum(count for count in counts.values() if count > 1)
    # Deliberately do not include category labels or sample values.
    return summary


def _safe_number(value) -> str:
    try:
        number = Decimal(str(value))
        if not number.is_finite():
            return "unavailable"
        return format(number.normalize(), "f")
    except (InvalidOperation, ValueError, TypeError):
        return str(value)


def _summary_line(column: str, summary: dict) -> str:
    parts = []
    for key in ("filled", "missing", "total", "minimum", "maximum", "average",
                "earliest", "latest", "distinct", "repeated_rows"):
        if key in summary:
            value = summary[key]
            parts.append(f"{key}={_safe_number(value) if key not in ('earliest', 'latest') else value}")
    return f"{column}: " + "; ".join(parts)


def prepare(tables, denied_tables=(), denied_columns=(), allowed_tables=(), allowed_columns=()):
    """Build a metadata-and-aggregates-only report from locally read rows.

    The returned payload has no row/sample values and no categorical labels.
    It is safe for local display and deterministic local analysis, not for
    forwarding complete query results to an LLM.
    """
    payload, withheld, shown = [], [], []
    rows_summarised = 0
    columns_left = MAX_COLUMNS
    denied_tables = {str(x).casefold() for x in denied_tables}
    allowed_tables = {str(x).casefold() for x in allowed_tables}
    for table in tables:
        name = str(table.get("name") or "")
        short = name.casefold().rsplit(".", 1)[-1]
        if name and (name.casefold() in denied_tables or short in denied_tables):
            continue
        if name and allowed_tables and name.casefold() not in allowed_tables and short not in allowed_tables:
            continue

        rows = [row for row in (table.get("rows") or []) if isinstance(row, dict)]
        if not rows:
            continue
        allowed = []
        for column in map(str, table.get("columns") or []):
            if (looks_personal(column)
                    or _matches(denied_columns, name, column)
                    or (allowed_columns and not _matches(allowed_columns, name, column))):
                withheld.append(column)
            elif columns_left > 0:
                allowed.append(column)
                columns_left -= 1
            else:
                withheld.append(column)
        if not allowed:
            continue

        summaries = {
            column: _summarise(column, [row.get(column) for row in rows], len(rows))
            for column in allowed
        }
        payload.append({
            "table": name or "query result",
            "row_count": len(rows),
            "columns": allowed,
            "summaries": summaries,
        })
        shown.extend(allowed)
        rows_summarised += len(rows)

    if not payload:
        raise ValueError(
            "Nothing in this result can be analysed. Its columns are restricted, "
            "personal, or it contains no rows."
        )
    return payload, {
        "rows_sampled": 0,
        "rows_summarised": rows_summarised,
        "columns": shown,
        "withheld": sorted(set(withheld)),
        "external_data_sent": False,
    }


def encode(payload) -> str:
    """Render only aggregate metadata; no raw, sampled, or grouped values."""
    lines = []
    for table in payload:
        lines.append(f"TABLE {table['table']} ({table['row_count']} rows inspected)")
        lines.append("columns: " + ", ".join(table.get("columns", [])))
        for column, summary in table.get("summaries", {}).items():
            lines.append(_summary_line(column, summary))
    return "\n".join(lines)


def analyse(question: str, payload, model=None, withheld=()) -> str:
    """Create a transparent local summary. ``model`` is ignored for API compatibility."""
    if not payload:
        return "No rows were available for local analysis."

    question_words = set(re.findall(r"[a-z0-9]+", str(question).casefold()))
    metric_words = {
        "revenue", "sales", "amount", "price", "cost", "cogs", "expense",
        "profit", "quantity", "qty", "stock", "rating", "score", "count",
    }
    requested = question_words & metric_words
    results = []
    for table in payload:
        results.append(f"{table['table']}: {table['row_count']:,} rows inspected locally.")
        summaries = table.get("summaries", {})
        matched = [
            (column, summary) for column, summary in summaries.items()
            if requested and requested.intersection(set(re.findall(r"[a-z0-9]+", column.casefold())))
        ]
        selected = matched or list(summaries.items())
        for column, summary in selected[:8]:
            label = column.replace("_", " ")
            if "total" in summary:
                results.append(
                    f"{label}: total {_safe_number(summary['total'])}; "
                    f"average {_safe_number(summary['average'])}; "
                    f"minimum {_safe_number(summary['minimum'])}; "
                    f"maximum {_safe_number(summary['maximum'])}."
                )
            elif "earliest" in summary:
                results.append(
                    f"{label}: dates range from {summary['earliest']} to {summary['latest']}."
                )
            else:
                results.append(
                    f"{label}: {summary.get('distinct', 0):,} distinct values."
                )
            if summary.get("missing", 0):
                results.append(f"{label}: {summary['missing']:,} values are missing.")

    selection_question = bool(question_words & {"top", "highest", "lowest", "best", "worst", "which"})
    if selection_question:
        results.append(
            "This privacy-preserving summary does not expose category labels or individual records, "
            "so it cannot name a top or bottom product/customer. Ask a grouped database question "
            "such as 'show the top 5 products by revenue' to calculate that locally in PostgreSQL."
        )
    if withheld:
        results.append("Restricted or personal columns were excluded: " + ", ".join(sorted(set(withheld))) + ".")
    results.append("All calculations were performed locally. No database rows or query results were sent to an external AI model.")
    return "\n".join(results)
