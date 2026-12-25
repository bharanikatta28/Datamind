import re

import pandas as pd


class AnalyticsAgent:

    MAX_AUTOMATIC_MEASURES = 2

    IDENTIFIER_NAMES = {
        "id",
        "index",
        "key",
        "code",
        "sku",
        "ean",
    }

    ADDITIVE_MEASURE_NAMES = {
        "amount",
        "cost",
        "expense",
        "expenses",
        "income",
        "profit",
        "quantity",
        "qty",
        "revenue",
        "sale",
        "sales",
        "total",
        "units",
    }

    MEASURE_PRIORITIES = {
        "revenue": 5,
        "sales": 5,
        "sale": 5,
        "profit": 5,
        "expense": 5,
        "expenses": 5,
        "amount": 4,
        "total": 4,
        "quantity": 3,
        "qty": 3,
        "units": 3,
        "price": 2,
        "cost": 2,
        "stock": 2,
        "score": 1,
        "rate": 1,
        "margin": 1,
        "percent": 1,
        "percentage": 1,
    }

    @staticmethod
    def _with_line_cost(df):
        """Unit prices are never totals: multiply by quantity, then drop them."""
        lower = {str(c).casefold(): c for c in df.columns}
        unit = next((lower[n] for n in ("unit_cost", "cost_price", "purchase_price") if n in lower), None)
        if unit is None:
            return df
        quantity = next((lower[n] for n in ("quantity", "qty", "units", "units_sold") if n in lower), None)
        if quantity is not None and "total_cost" not in lower:
            df = df.assign(total_cost=pd.to_numeric(df[unit], errors="coerce")
                           * pd.to_numeric(df[quantity], errors="coerce"))
            return df.drop(columns=[unit, quantity])
        return df.drop(columns=[unit])

    @staticmethod
    def _metric_column(df, aliases, allow_single_numeric=True):
        matching = {
            str(column).strip().lower(): column
            for column in df.columns
        }
        for alias in aliases:
            if alias in matching:
                column = matching[alias]
                values = pd.to_numeric(
                    df[column],
                    errors="coerce"
                )
                if values.notna().any():
                    return column

        numeric_columns = [
            column
            for column in df.columns
            if pd.to_numeric(df[column], errors="coerce").notna().any()
        ]
        if allow_single_numeric and len(numeric_columns) == 1:
            return numeric_columns[0]

        return None

    @classmethod
    def _select_automatic_measures(cls, df, metric):
        requested_terms = {
            term
            for term in re.findall(r"[a-z0-9]+", str(metric or "").casefold())
            if term not in {"average", "avg", "total", "sum", "count", "maximum", "minimum"}
        }
        candidates = []

        for position, column in enumerate(df.columns):
            normalized = re.sub(
                r"[^a-z0-9]+",
                "_",
                str(column).casefold(),
            ).strip("_")
            tokens = set(normalized.split("_"))
            if (
                normalized in cls.IDENTIFIER_NAMES
                or any(
                    normalized.endswith(f"_{name}")
                    for name in cls.IDENTIFIER_NAMES
                )
                or pd.api.types.is_bool_dtype(df[column])
                or pd.api.types.is_datetime64_any_dtype(df[column])
                or pd.api.types.is_timedelta64_dtype(df[column])
            ):
                continue

            values = pd.to_numeric(df[column], errors="coerce").dropna()
            if values.empty:
                continue

            requested_score = len(tokens & requested_terms) * 10
            semantic_score = max(
                (
                    priority
                    for name, priority in cls.MEASURE_PRIORITIES.items()
                    if name in tokens
                ),
                default=0,
            )
            candidates.append(
                (
                    requested_score,
                    semantic_score,
                    position,
                    column,
                    normalized,
                    values,
                    tokens,
                )
            )

        if not candidates:
            return []

        matching_requested_measure = any(
            candidate[0] > 0
            for candidate in candidates
        )
        if matching_requested_measure:
            candidates = [
                candidate
                for candidate in candidates
                if candidate[0] > 0
            ]
        candidates.sort(
            key=lambda candidate: (
                -(candidate[0] + candidate[1]),
                candidate[2],
            )
        )
        limit = 1 if len(df) == 1 else cls.MAX_AUTOMATIC_MEASURES
        return candidates[:limit]

    @staticmethod
    def _requested_aggregation(metric):
        words = set(re.findall(r"[a-z0-9]+", str(metric or "").casefold()))
        for aliases, aggregation in (
            ({"average", "avg", "mean"}, "average"),
            ({"sum", "total"}, "total"),
            ({"count", "number"}, "count"),
            ({"minimum", "min", "lowest"}, "minimum"),
            ({"maximum", "max", "highest"}, "maximum"),
        ):
            if words & aliases:
                return aggregation
        return None

    def run(self, database_result, metric, include_summary=False):

        df = pd.DataFrame(
            database_result["rows"]
        )

        if df.empty:
            return {
                "message": "No records found",
                "metrics": {},
                "data": df
            }

        if not include_summary:
            return {
                "message": "",
                "metrics": {},
                "data": df,
            }

        if metric not in {"revenue", "profit_loss", "expenses"}:
            metrics = {"rows_analyzed": len(df)}
            summarized_columns = []
            requested_aggregation = self._requested_aggregation(metric)

            for _, _, _, column, normalized, values, tokens in (
                self._select_automatic_measures(df, metric)
            ):
                summarized_columns.append(str(column))
                if len(df) == 1:
                    metrics[str(column)] = float(values.iloc[0])
                else:
                    aggregation = requested_aggregation
                    if aggregation is None:
                        aggregation = (
                            "total"
                            if tokens & self.ADDITIVE_MEASURE_NAMES
                            else "average"
                        )
                    aggregate_values = {
                        "average": lambda: float(values.mean()),
                        "total": lambda: float(values.sum()),
                        "count": lambda: int(values.count()),
                        "minimum": lambda: float(values.min()),
                        "maximum": lambda: float(values.max()),
                    }
                    metrics[f"{normalized}_{aggregation}"] = (
                        aggregate_values[aggregation]()
                    )

            if summarized_columns:
                if len(df) == 1:
                    message = (
                        "Showing the returned numeric values without "
                        "distribution statistics."
                    )
                else:
                    message = (
                        "Key measures from the returned results: "
                        f"{', '.join(summarized_columns)}."
                    )
            else:
                message = (
                    "No numeric columns were included in the returned "
                    "results, so totals and averages could not be calculated."
                )

            return {
                "message": message,
                "metrics": metrics,
                "data": df,
            }

        metrics = {}
        message = "No summary metric was available for this request."

        if metric == "revenue":
            revenue_column = self._metric_column(
                df,
                (
                    "revenue",
                    "total_revenue",
                    "sales",
                    "total_sales",
                    "net_sales",
                    "sales_total",
                    "sales_amount",
                    "sale_amount",
                    "revenue_amount",
                ),
            )
            if revenue_column is not None:
                values = pd.to_numeric(df[revenue_column], errors="coerce").dropna()
                if not values.empty:
                    metrics["total_revenue"] = float(values.sum())
                    message = "Revenue summary calculated."
                else:
                    message = "Revenue summary is unavailable because the revenue column has no numeric values."
            else:
                message = "Revenue summary is unavailable because the result has no clear revenue column."

        elif metric == "profit_loss":
            df = self._with_line_cost(df)
            revenue_column = self._metric_column(
                df,
                (
                    "revenue",
                    "total_revenue",
                    "sales",
                    "total_sales",
                    "net_sales",
                    "sales_total",
                    "sales_amount",
                    "sale_amount",
                    "revenue_amount",
                ),
                allow_single_numeric=False
            )
            expense_column = self._metric_column(
                df,
                (
                    "expenses",
                    "total_expenses",
                    "expense",
                    "cost",
                    "costs",
                    "total_cost",
                    "cost_amount",
                ),
                allow_single_numeric=False
            )

            if revenue_column is not None and expense_column is not None:
                revenue_values = pd.to_numeric(df[revenue_column], errors="coerce").dropna()
                expense_values = pd.to_numeric(df[expense_column], errors="coerce").dropna()
                revenue = float(revenue_values.sum()) if not revenue_values.empty else 0.0
                expenses = float(expense_values.sum()) if not expense_values.empty else 0.0
                profit = revenue - expenses
                margin = (profit / revenue) * 100 if revenue else 0
                metrics = {
                    "revenue": revenue,
                    "expenses": expenses,
                    "profit": profit,
                    "profit_margin": margin
                }
                message = "Profit and loss summary calculated."
            else:
                message = "Profit and loss summary needs identifiable revenue and expense columns."

        elif metric == "expenses":
            df = self._with_line_cost(df)
            expense_column = self._metric_column(
                df,
                (
                    "expenses",
                    "total_expenses",
                    "expense",
                    "cost",
                    "costs",
                    "total_cost",
                    "cost_amount",
                ),
            )
            if expense_column is not None:
                values = pd.to_numeric(df[expense_column], errors="coerce").dropna()
                if not values.empty:
                    metrics["total_expenses"] = float(values.sum())
                    message = "Expense summary calculated."
                else:
                    message = "Expense summary is unavailable because the expense column has no numeric values."
            else:
                message = "Expense summary is unavailable because the result has no clear expense column."

        return {
            "message": message,
            "metrics": metrics,
            "data": df
        }