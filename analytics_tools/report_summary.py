"""Plain-language summary and recommendations for a report.

Pure Python, no database and no LLM. It only reads numbers the report already holds
(monthly totals, the forecast and the quality counts), so no records are involved and
nothing leaves the app. The wording is rule-based and hedged: it describes what the
numbers show and what to check, never why something happened."""
from datetime import date, timedelta
import math
from statistics import linear_regression, mean, pstdev

PRIORITY_ORDER = {"high": 0, "medium": 1, "low": 2}
BIG_SHARE = 0.05
TREND_CHANGE = 10.0
VOLATILE = 0.5
PERIOD_NOUN = {"daily": "day", "weekly": "week", "monthly": "month", "quarterly": "quarter", "annual": "year"}


def _change(now: float, before: float):
    """Percent change, or None when the earlier value is zero."""
    return None if not before else (now - before) / abs(before) * 100


def _share_priority(affected: int, rows: int) -> str:
    return "high" if rows and affected / rows >= BIG_SHARE else "medium"


def _facts(history, predicted, label, period="monthly"):
    facts = []
    values = [v for _, v in history]
    if len(history) >= 2:
        change = _change(values[-1], values[-2])
        if change is not None:
            facts.append(f"{history[-1][0]}: {label} {'rose' if change >= 0 else 'fell'} "
                         f"{abs(change):.1f}% from the {PERIOD_NOUN.get(period, period)} before.")
    if len(history) >= 6:
        recent, earlier = mean(values[-3:]), mean(values[-6:-3])
        change = _change(recent, earlier)
        if change is not None and abs(change) >= TREND_CHANGE:
            facts.append(f"The last 3 {PERIOD_NOUN.get(period, period)}s averaged {abs(change):.1f}% "
                         f"{'above' if change > 0 else 'below'} the 3 {PERIOD_NOUN.get(period, period)}s before.")
    if history:
        best, worst = max(history, key=lambda r: r[1]), min(history, key=lambda r: r[1])
        facts.append(f"Best {PERIOD_NOUN.get(period, period)}: {best[0]} ({best[1]:,.2f}). Lowest {PERIOD_NOUN.get(period, period)}: {worst[0]} ({worst[1]:,.2f}).")
    if predicted:
        nxt = predicted[0]
        facts.append(f"Estimate for {nxt[0]}: {nxt[1]:,.2f} (straight-line trend, not a guarantee).")
    return facts


def _recommendations(history, predicted, quality, label, period="monthly"):
    found = []
    values = [v for _, v in history]
    rows = int(quality.get("rows") or 0)

    if len(history) >= 6:
        change = _change(mean(values[-3:]), mean(values[-6:-3]))
        if change is not None and change <= -TREND_CHANGE:
            found.append(("high", f"{label} has dropped about {abs(change):.0f}% over the last 3 {PERIOD_NOUN.get(period, period)}s. "
                                  "Break it down by product, region or customer to see where it is coming from."))
        elif change is not None and change >= TREND_CHANGE:
            found.append(("low", f"{label} is up about {change:.0f}% over the last 3 {PERIOD_NOUN.get(period, period)}s. "
                                 "Check that stock, staff and cash can support continued growth."))
    if len(values) >= 3 and mean(values):
        spread = pstdev(values) / abs(mean(values))
        if spread > VOLATILE:
            found.append(("medium", f"{period.capitalize()} totals swing a lot, so period-to-period changes may be unstable. "
                                    "Validate the pattern against comparable prior periods before planning around it."))
    if len(history) < 12:
        found.append(("low", f"Only {len(history)} complete {PERIOD_NOUN.get(period, period)}s of history. Longer-term patterns cannot be "
                             "assessed reliably yet."))

    duplicates = int(quality.get("duplicate_rows") or 0)
    if duplicates:
        found.append((_share_priority(duplicates, rows),
                      f"{duplicates:,} rows repeat another row exactly (apart from the ID). "
                      "Confirm they are not double entries, since they may inflate the totals."))
    for column, count in (quality.get("missing_values") or {}).items():
        found.append((_share_priority(count, rows),
                      f"{count:,} rows have no value in '{column}'. Fill them in or decide how reports "
                      "should treat them."))
    for column, count in (quality.get("negative_values") or {}).items():
        found.append(("medium", f"{count:,} negative values in '{column}'. They may be refunds or returns; "
                                "if not, they are likely entry errors."))
    for issue in quality.get("issues") or []:
        found.append((_share_priority(issue["affected"], rows),
                      f"'{issue['column']}': {issue['affected']:,} with {issue['problem']}. {issue['suggestion']}"))

    if not any(p != "low" for p, _ in found) and not (quality.get("issues") or duplicates):
        found.append(("low", "No data problems were found by the automatic checks. "
                             "They cover only a fixed set of rules, so they are not a full audit."))
    return sorted(found, key=lambda item: PRIORITY_ORDER[item[0]])


def next_periods(history: list, period: str = "monthly", count: int = 3) -> list:
    """Straight-line estimates for the next periods, labelled like the history."""
    if len(history) < 3:
        return []
    values = [float(v) for _, v in history]
    slope, start = linear_regression(range(len(values)), values)
    key, out = str(history[-1][0]), []
    for step in range(count):
        if period in ("daily", "weekly"):
            key = str(date.fromisoformat(key) + timedelta(days=1 if period == "daily" else 7))
        elif period == "monthly":
            year, month = map(int, key.split("-"))
            key = f"{year + month // 12}-{month % 12 + 1:02d}"
        elif period == "quarterly":
            year, quarter = map(int, key.split("-Q"))
            key = f"{year + quarter // 4}-Q{quarter % 4 + 1}"
        else:
            key = str(int(key) + 1)
        estimate = start + slope * (len(values) + step)
        if min(values) >= 0:
            estimate = max(estimate, 0.0)
        out.append((key, round(estimate, 2)))
    return out


def summarize(history: list, predicted: list, quality: dict, label: str = "the total", period: str = "monthly",
              breakdowns: list = None) -> dict:
    """Summarize already-aggregated totals; never receives source records.

    Each fact appears in one section only."""
    noun = PERIOD_NOUN.get(period, period)
    values = [float(v) for _, v in history]
    total = sum(values)
    average = total / len(values) if values else 0.0
    change = _change(values[-1], values[-2]) if len(values) >= 2 else None

    highlights, trends, observations, risks = [], [], [], []
    highlights.extend(_facts(history, predicted, label, period))
    if history:
        highlights.append(f"Total {label}: {total:,.2f} over {len(history)} complete {noun}s "
                          f"({history[0][0]} to {history[-1][0]}), averaging {average:,.2f} per {noun}.")
    for part in breakdowns or []:
        name, value, share = part["rows"][0]
        highlights.append(f"Largest {part['column']}: {name}, with {value:,.2f} ({share:.1%} of all rows).")

    if len(values) >= 2:
        steps = [b - a for a, b in zip(values, values[1:])]
        trends.append(f"Out of {len(steps)} {noun}-to-{noun} changes, {sum(d > 0 for d in steps)} were rises "
                      f"and {sum(d < 0 for d in steps)} were falls.")
        overall = _change(values[-1], values[0])
        if overall is not None:
            trends.append(f"{history[-1][0]} is {abs(overall):.1f}% {'above' if overall >= 0 else 'below'} "
                          f"{history[0][0]}, the first {noun} in the report.")

    rows = int(quality.get("rows") or 0)
    observations.append(f"The source table has {rows:,} records.")
    observations.append(f"The current, unfinished {noun} is left out of the period totals.")

    if quality.get("duplicate_rows"):
        risks.append(f"{quality['duplicate_rows']:,} duplicate rows may inflate reported totals.")
    for col, count in (quality.get("missing_values") or {}).items():
        risks.append(f"{count:,} records have missing values in {col}.")
    for col, count in (quality.get("negative_values") or {}).items():
        risks.append(f"{count:,} negative values were found in {col}; verify refunds or adjustments.")
    for issue in quality.get("issues") or []:
        risks.append(f"{issue['affected']:,} records have {issue['problem']} in {issue['column']}.")
    if not risks:
        risks.append("No issues were detected by the configured data-quality checks; this is not a full audit.")

    recommendations = _recommendations(history, predicted, quality, label, period)
    for part in breakdowns or []:
        name, _, share = part["rows"][0]
        if share >= max(0.4, 2 / len(part["rows"])):
            recommendations.append(("medium", f"{name} is {share:.0%} of {label} by {part['column']}. "
                                              "Plan for the risk of depending on it."))
    if change is not None and change < -10:
        recommendations.append(("high", f"The latest {noun} fell {abs(change):.0f}%. Compare it with the {noun} "
                                        "before, by product, region or customer."))
    elif change is not None and change > 10:
        recommendations.append(("medium", f"The latest {noun} rose {change:.0f}%. Check stock, staffing and "
                                          "cash flow can cover that level."))
    yoy_latest, yoy_before, yoy_change = year_over_year(history, period)
    if yoy_change is not None:
        observations.append(
            f"{yoy_latest} is {abs(yoy_change):.1f}% "
            f"{'above' if yoy_change >= 0 else 'below'} {yoy_before}, "
            f"the same {noun} a year earlier."
        )
    for key, actual, expected in anomalies(history, period):
        observations.append(
            f"Unusual {noun}: {key}; observed {actual:,.2f} against a straight-line "
            f"trend estimate of {expected:,.2f}. Verify the source records."
        )

    recommendations = sorted(recommendations, key=lambda item: PRIORITY_ORDER[item[0]])
    return {"highlights": highlights, "trends": trends, "observations": observations, "risks": risks,
            "kpis": {"Total": round(total, 2), "Average per period": round(average, 2),
                     "Latest period": history[-1][0] if history else "N/A",
                     "Latest period value": round(values[-1], 2) if values else 0,
                     "Source rows": rows},
            "recommendations": [{"priority": p, "text": t} for p, t in recommendations]}


_MAX_GAP_PERIODS = 10_000


def _advance_period(key: str, period: str) -> str:
    if period == "daily":
        return str(date.fromisoformat(key) + timedelta(days=1))
    if period == "weekly":
        return str(date.fromisoformat(key) + timedelta(days=7))
    if period == "monthly":
        year, month = map(int, key.split("-"))
        return f"{year + month // 12}-{month % 12 + 1:02d}"
    if period == "quarterly":
        year, quarter = map(int, key.split("-Q"))
        if quarter not in (1, 2, 3, 4):
            raise ValueError("Quarter labels must be Q1 through Q4.")
        return f"{year + quarter // 4}-Q{quarter % 4 + 1}"
    if period in ("annual", "yearly"):
        return str(int(key) + 1)
    raise ValueError("period must be daily, weekly, monthly, quarterly, or annual")


def fill_gaps(history: list, period: str = "monthly", max_periods: int = _MAX_GAP_PERIODS) -> list:
    """Fill missing, already-aggregated periods with zero; reject excessive ranges."""
    if not history:
        return []
    if max_periods <= 0:
        raise ValueError("max_periods must be positive")
    period = "annual" if period == "yearly" else period
    if period not in {"daily", "weekly", "monthly", "quarterly", "annual"}:
        raise ValueError("period must be daily, weekly, monthly, quarterly, or annual")

    ordered = sorted((str(key), float(value)) for key, value in history)
    values = {key: value for key, value in ordered}
    current, end = ordered[0][0], ordered[-1][0]
    result = []
    while True:
        if len(result) >= max_periods:
            raise ValueError(f"too many periods (limit {max_periods:,})")
        result.append((current, values.get(current, 0.0)))
        if current == end:
            break
        next_key = _advance_period(current, period)
        if next_key <= current or next_key > end:
            raise ValueError("history contains period labels that are not aligned or ordered")
        current = next_key
    return result


def anomalies(history: list, period: str = "monthly") -> list:
    """Flag large deviations from a straight-line trend using a robust residual threshold."""
    if len(history) < 6:
        return []
    values = [float(value) for _, value in history]
    if any(not math.isfinite(value) for value in values):
        return []
    slope, intercept = linear_regression(range(len(values)), values)
    residuals = [value - (intercept + slope * index) for index, value in enumerate(values)]
    residual_center = sorted(residuals)[len(residuals) // 2] if len(residuals) % 2 else (
        sorted(residuals)[len(residuals) // 2 - 1] + sorted(residuals)[len(residuals) // 2]
    ) / 2
    deviations = sorted(abs(value - residual_center) for value in residuals)
    mad = deviations[len(deviations) // 2] if len(deviations) % 2 else (
        deviations[len(deviations) // 2 - 1] + deviations[len(deviations) // 2]
    ) / 2
    value_median = sorted(values)[len(values) // 2] if len(values) % 2 else (
        sorted(values)[len(values) // 2 - 1] + sorted(values)[len(values) // 2]
    ) / 2
    threshold = max(3 * 1.4826 * mad, abs(value_median) * 0.05, 1e-9)
    found = []
    for index, ((key, actual), residual) in enumerate(zip(history, residuals)):
        if abs(residual - residual_center) > threshold:
            found.append((str(key), float(actual), float(intercept + slope * index)))
    return found


def year_over_year(history: list, period: str = "monthly"):
    """Compare the latest period with the same period one year earlier.

    The history must be consecutive and ordered. Use ``fill_gaps`` first when
    the source period series contains missing intervals.
    """
    lag = {"daily": 365, "weekly": 52, "monthly": 12,
           "quarterly": 4, "annual": 1, "yearly": 1}.get(period)
    if not lag or len(history) <= lag:
        return (str(history[-1][0]), None, None) if history else ("N/A", None, None)
    latest_key, latest_value = history[-1]
    before_key, before_value = history[-1 - lag]
    change = _change(float(latest_value), float(before_value))
    return str(latest_key), str(before_key), change


def forecast_error(history: list):
    """Return rolling one-step mean absolute percentage error when enough history exists."""
    if len(history) < 6:
        return None
    errors = []
    values = [float(value) for _, value in history]
    for index in range(3, len(values)):
        slope, intercept = linear_regression(range(index), values[:index])
        prediction = intercept + slope * index
        actual = values[index]
        if actual:
            errors.append(abs(actual - prediction) / abs(actual) * 100)
    return round(sum(errors) / len(errors), 2) if errors else None
