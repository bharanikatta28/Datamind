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

    NON_ADDITIVE_MEASURE_NAMES = {
        "margin", "rate", "pct", "percent", "percentage", "ratio",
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
    def _with_derived_cogs(df):
        """Derive extended COGS from a per-unit cost only when quantity exists."""
        columns = list(df.columns)
        token_map = {
            column: set(re.findall(r"[a-z0-9]+", str(column).casefold()))
            for column in columns
        }
        cost_units = [column for column, tokens in token_map.items()
                      if "cost" in tokens and ("unit" in tokens or {"per", "unit"}.issubset(tokens))]
        quantities = [column for column, tokens in token_map.items()
                      if tokens & {"quantity", "qty", "units"}]
        existing_cogs = [column for column, tokens in token_map.items()
                         if tokens & {"cogs", "cost"} and not ("unit" in tokens or "per" in tokens)]
        if len(cost_units) == 1 and len(quantities) == 1 and not existing_cogs:
            result = df.copy()
            result["derived_cost_of_goods"] = (
                pd.to_numeric(result[cost_units[0]], errors="coerce")
                * pd.to_numeric(result[quantities[0]], errors="coerce")
            )
            return result.drop(columns=[cost_units[0], quantities[0]])
        return df

    @staticmethod
    def _metric_column(df, role, allow_single_numeric=True):
        return AnalyticsAgent._financial_column(df, role, allow_single_numeric)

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
                or bool(tokens & {"year", "month", "day"})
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

    @staticmethod
    def _currency_issue(df):
        columns = [
            column for column in df.columns
            if "currency" in re.findall(r"[a-z0-9]+", str(column).casefold())
            and not pd.api.types.is_numeric_dtype(df[column])
        ]
        if not columns:
            return ""
        if len(columns) > 1:
            return "The result contains multiple currency fields; select one validated currency mapping."
        values = df[columns[0]].astype("string")
        if values.isna().any() or values.str.strip().eq("").any():
            return "The result contains rows without a currency code; a combined financial total is unavailable."
        if values.str.strip().str.upper().nunique() != 1:
            return "The result contains multiple currencies; group by currency instead of adding them together."
        return ""

    @staticmethod
    def _complete_numeric(df, column):
        if column is None or column not in df.columns or df.empty:
            return None
        values = pd.to_numeric(df[column], errors="coerce")
        if values.isna().any() or len(values) != len(df):
            return None
        if not values.map(lambda value: pd.notna(value) and abs(float(value)) != float("inf")).all():
            return None
        return values.astype(float)

    @classmethod
    def _financial_column(cls, df, role, allow_single_numeric=False):
        """Find a financial measure by semantic token evidence, not physical names."""
        concepts = {
            "revenue": {"revenue", "sales", "sale", "income", "turnover", "earnings", "billing"},
            "cogs": {"cogs", "cost", "goods", "direct", "product", "inventory", "line"},
            "operating_expenses": {"expense", "expenses", "spend", "spending", "overhead", "opex", "payroll", "rent"},
        }
        candidates = []
        for position, column in enumerate(df.columns):
            tokens = set(re.findall(r"[a-z0-9]+", str(column).casefold()))
            if not tokens or pd.api.types.is_bool_dtype(df[column]):
                continue
            values = pd.to_numeric(df[column], errors="coerce")
            if not values.notna().any():
                continue
            # Per-unit values cannot be treated as extended totals.
            if role == "cogs" and ("unit" in tokens or "per" in tokens):
                continue
            score = len(tokens & concepts.get(role, set())) * 10
            if role == "revenue" and tokens & {"amount", "total", "value"}:
                score += 2
            if role == "cogs" and tokens & {"amount", "total", "value"}:
                score += 2
            if role == "operating_expenses" and tokens & {"amount", "total", "value"}:
                score += 2
            if score:
                candidates.append((score, position, column))
        if not candidates:
            numeric = [column for column in df.columns
                       if pd.to_numeric(df[column], errors="coerce").notna().any()]
            return numeric[0] if allow_single_numeric and len(numeric) == 1 else None
        best_score = max(score for score, _, _ in candidates)
        best = [column for score, _, column in candidates if score == best_score]
        return best[0] if len(best) == 1 else None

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
                    if tokens & self.NON_ADDITIVE_MEASURE_NAMES:
                        aggregation = "average"
                    elif requested_aggregation is not None:
                        aggregation = requested_aggregation
                    else:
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
            currency_issue = self._currency_issue(df)
            if currency_issue:
                message = currency_issue
            else:
                revenue_column = self._metric_column(df, "revenue", allow_single_numeric=False)
                values = self._complete_numeric(df, revenue_column)
                if values is not None:
                    metrics["total_revenue"] = float(values.sum())
                    message = "Revenue summary calculated from complete values."
                else:
                    message = "Revenue summary is unavailable because the revenue column is missing, ambiguous or contains NULL/non-numeric values."

        elif metric == "profit_loss":
            df = self._with_derived_cogs(df)
            currency_issue = self._currency_issue(df)
            if currency_issue:
                message = currency_issue
            else:
                revenue_column = self._financial_column(df, "revenue")
                cogs_column = self._financial_column(df, "cogs")
                opex_column = self._financial_column(df, "operating_expenses")
                revenue_values = self._complete_numeric(df, revenue_column)
                cogs_values = self._complete_numeric(df, cogs_column)
                opex_values = self._complete_numeric(df, opex_column) if opex_column else None

                if revenue_values is None:
                    message = "Profit analysis is unavailable because complete revenue values were not identified."
                else:
                    total_revenue = float(revenue_values.sum())
                    metrics["total_revenue"] = total_revenue
                    if cogs_values is None:
                        message = "Total revenue is available. Gross and net profit were not calculated because a complete, validated COGS measure is missing."
                    else:
                        total_cogs = float(cogs_values.sum())
                        gross_profit = float((revenue_values - cogs_values).sum())
                        metrics.update({
                            "total_cogs": total_cogs,
                            "gross_profit": gross_profit,
                        })
                        if total_revenue != 0:
                            metrics["gross_margin_pct"] = round(gross_profit / total_revenue * 100, 2)
                        message = "Gross profit calculated from complete revenue and COGS values."
                        if opex_column:
                            if opex_values is None:
                                message += " Net profit was not calculated because operating expenses contain missing or non-numeric values."
                            else:
                                total_opex = float(opex_values.sum())
                                net_profit = float((revenue_values - cogs_values - opex_values).sum())
                                metrics["total_operating_expenses"] = total_opex
                                metrics["net_profit"] = net_profit
                                if total_revenue != 0:
                                    metrics["net_margin_pct"] = round(net_profit / total_revenue * 100, 2)
                                message = "Gross and net profit calculated from complete revenue, COGS and operating-expense values."
                        else:
                            message += " Net profit is unavailable because operating expenses were not identified; COGS is not treated as operating expenses."

        elif metric == "expenses":
            currency_issue = self._currency_issue(df)
            if currency_issue:
                message = currency_issue
            else:
                expense_column = self._financial_column(df, "operating_expenses")
                values = self._complete_numeric(df, expense_column)
                if values is not None:
                    metrics["total_expenses"] = float(values.sum())
                    message = "Expense summary calculated from complete values."
                else:
                    message = "Expense summary is unavailable because no complete expense measure was identified."

        return {
            "message": message,
            "metrics": metrics,
            "data": df
        }