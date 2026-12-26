from decimal import Decimal, InvalidOperation

import pandas as pd


def _decimal(value):
    if value is None or value == "":
        return None
    try:
        number = Decimal(str(value))
        return number if number.is_finite() else None
    except (InvalidOperation, TypeError, ValueError):
        return None


def _first_number(row, *names):
    for name in names:
        if name in row:
            return _decimal(row.get(name))
    return None


def verify_financial_calculations(rows, financial_plan):
    """Independently recompute reported financial formulas in Python.

    PostgreSQL supplies the aggregate source measures; Python recomputes gross
    profit, net profit and margins from those returned measures. It does not
    re-use the SQL expression that generated the derived figure.
    """
    errors, checks = [], 0
    if not financial_plan or not rows:
        return {"verified": True, "checks": 0, "errors": []}

    # Only run when this response came from the built-in semantic finance path.
    financial_sources = financial_plan.get("financial_sources") or {}
    is_financial = bool(financial_sources or financial_plan.get("financial_overview"))
    if not is_financial:
        return {"verified": True, "checks": 0, "errors": []}

    for index, row in enumerate(rows, start=1):
        revenue = _first_number(row, "revenue", "total_revenue")
        cogs = _first_number(row, "cogs", "total_cogs")
        opex = _first_number(row, "operating_expenses", "total_operating_expenses")
        gross = _first_number(row, "gross_profit")
        net = _first_number(row, "net_profit")
        gross_margin = _first_number(row, "gross_margin_pct", "gross_margin_percent")
        net_margin = _first_number(row, "net_margin_pct", "net_margin_percent")

        if gross is not None:
            if revenue is None or cogs is None:
                errors.append(f"Row {index}: gross profit was returned without both revenue and COGS.")
            else:
                expected = revenue - cogs
                checks += 1
                if abs(gross - expected) > Decimal("0.015"):
                    errors.append(f"Row {index}: gross profit does not equal revenue minus COGS.")
        if gross_margin is not None:
            if gross is None or revenue in (None, Decimal(0)):
                errors.append(f"Row {index}: gross margin was returned without a valid gross profit and revenue.")
            else:
                expected = gross * Decimal(100) / revenue
                checks += 1
                if abs(gross_margin - expected) > Decimal("0.02"):
                    errors.append(f"Row {index}: gross margin does not match gross profit divided by revenue.")
        if net is not None:
            if revenue is None or cogs is None or opex is None:
                errors.append(f"Row {index}: net profit was returned without revenue, COGS and operating expenses.")
            else:
                expected = revenue - cogs - opex
                checks += 1
                if abs(net - expected) > Decimal("0.015"):
                    errors.append(f"Row {index}: net profit does not equal revenue minus COGS and operating expenses.")
        if net_margin is not None:
            if net is None or revenue in (None, Decimal(0)):
                errors.append(f"Row {index}: net margin was returned without valid net profit and revenue.")
            else:
                expected = net * Decimal(100) / revenue
                checks += 1
                if abs(net_margin - expected) > Decimal("0.02"):
                    errors.append(f"Row {index}: net margin does not match net profit divided by revenue.")

        total_expenses = _first_number(row, "total_expenses")
        if total_expenses is not None:
            direct_costs = _first_number(row, "cogs", "total_cogs")
            operating_expenses = _first_number(row, "operating_expenses", "total_operating_expenses")
            if direct_costs is None or operating_expenses is None:
                errors.append(f"Row {index}: total expenses were returned without both COGS and operating expenses.")
            else:
                checks += 1
                if abs(total_expenses - (direct_costs + operating_expenses)) > Decimal("0.015"):
                    errors.append(f"Row {index}: total expenses do not equal COGS plus operating expenses.")

        # A range is meaningful only when all three aggregate statistics exist.
        for role in ("revenue", "cogs", "operating_expenses"):
            average = _first_number(row, f"average_{role}")
            minimum = _first_number(row, f"minimum_{role}")
            maximum = _first_number(row, f"maximum_{role}")
            if average is not None and minimum is not None and maximum is not None:
                checks += 1
                if minimum > average or average > maximum:
                    errors.append(f"Row {index}: {role} average is outside its minimum/maximum range.")

    return {"verified": not errors, "checks": checks, "errors": errors}


class ResultVerificationAgent:
    def run(
        self,
        database_result,
        analytics_result=None,
        intent=None,
        financial_plan=None,
    ):
        errors = []
        warnings = []
        intent = intent or {}
        rows = database_result.get("rows", [])
        row_count = database_result.get("row_count", len(rows))
        columns = database_result.get("columns", [])

        if not isinstance(rows, list):
            errors.append("Database rows are not in a list structure.")
        if not isinstance(columns, list):
            errors.append("Database columns are not in a list structure.")
        if row_count != len(rows):
            warnings.append("Reported row count differs from the returned row count.")
        if rows and not columns:
            warnings.append("Rows were returned but no column names were supplied.")

        try:
            frame = pd.DataFrame(rows)
        except Exception as exc:
            frame = pd.DataFrame()
            errors.append(f"Results could not be converted to a tabular structure: {exc}")

        for column in frame.columns:
            numeric = pd.to_numeric(frame[column], errors="coerce")
            if numeric.notna().any() and numeric.replace([float("inf"), float("-inf")], pd.NA).isna().any():
                warnings.append(f"Column '{column}' contains invalid numeric values.")

        analytics_result = analytics_result or {}
        metrics = analytics_result.get("metrics", {})
        if not isinstance(metrics, dict):
            errors.append("Analytics metrics are not in a structured mapping.")
        for name, value in metrics.items():
            if isinstance(value, float) and (
                pd.isna(value)
                or value == float("inf")
                or value == float("-inf")
            ):
                errors.append(f"Metric '{name}' contains a NaN or infinite value.")

        financial_check = verify_financial_calculations(rows, financial_plan or {})
        if not financial_check["verified"]:
            errors.extend(financial_check["errors"])
        elif financial_check["checks"]:
            warnings.append(
                f"Financial formulas independently checked in Python ({financial_check['checks']} checks)."
            )
        if intent.get("wants_summary") and rows and not metrics:
            warnings.append("The requested summary did not produce a metric.")

        return {
            "verified": not errors,
            "status": "verified" if not errors else "failed",
            "errors": errors,
            "warnings": warnings,
            "financial_checks": financial_check["checks"],
            "row_count": row_count,
            "result_structure": {
                "columns": list(columns),
                "row_count": row_count,
            },
        }
