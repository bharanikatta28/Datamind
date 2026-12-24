
import pandas as pd


class ResultVerificationAgent:
    def run(
        self,
        database_result,
        analytics_result=None,
        intent=None,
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

        if intent.get("wants_summary") and rows and not metrics:
            warnings.append("The requested summary did not produce a metric.")

        return {
            "verified": not errors,
            "status": "verified" if not errors else "failed",
            "errors": errors,
            "warnings": warnings,
            "row_count": row_count,
            "result_structure": {
                "columns": list(columns),
                "row_count": row_count,
            },
        }
