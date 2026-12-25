"""Local findings about an aggregated result: change, best/worst, unusual values.

Everything is computed from the rows that PostgreSQL returned. Nothing is sent
to an LLM, and nothing is said that the numbers do not show."""
import re
from datetime import date
from decimal import Decimal
from statistics import median

_PERIOD_NAME = re.compile(r"(^|_)(period|period_start|month|quarter|year|week|day|date)($|_)", re.I)
_NOT_MEASURE = re.compile(r"(^|_)(id|code|year|month|quarter|week|day|period|rank)$", re.I)
_UNUSUAL_SCORE = 3.5
MIN_POINTS_FOR_UNUSUAL = 6


def _is_number(value):
    return isinstance(value, (int, float, Decimal)) and not isinstance(value, bool)


def _label(value):
    if isinstance(value, date):
        return value.isoformat()[:10]
    return str(value)


def _fmt(value):
    return f"{value:,.0f}" if float(value).is_integer() else f"{value:,.2f}"


def time_column(columns, rows):
    for name in columns:
        values = [r.get(name) for r in rows if r.get(name) is not None]
        if values and (all(isinstance(v, date) for v in values) or _PERIOD_NAME.search(str(name))):
            return name
    return None


def measure_columns(columns, rows):
    found = []
    for name in columns:
        values = [r.get(name) for r in rows if r.get(name) is not None]
        if values and all(map(_is_number, values)) and not _NOT_MEASURE.search(str(name)):
            found.append(name)
    return found


def _main_measure(measures):
    for wanted in ("net_profit", "gross_profit", "net_revenue", "revenue", "sales", "total", "amount"):
        for name in measures:
            if wanted in str(name).lower():
                return name
    return measures[0]


def observe(columns, rows) -> str:
    """A few sentences about the rows, or "" when there is nothing safe to say."""
    if len(rows) < 2:
        return ""
    measures = measure_columns(columns, rows)
    if not measures:
        return ""
    measure = _main_measure(measures)
    period = time_column(columns, rows)
    if period:
        keys = [r.get(period) for r in rows]
        others = [c for c in columns if c != period and c not in measures]
        # Several rows per period (e.g. per department) cannot be compared as one series.
        if others or None in keys or len(set(keys)) != len(keys):
            return ""
        label_column = period
    else:
        texts = [c for c in columns if c not in measures
                 and all(isinstance(r.get(c), str) for r in rows)]
        if len(texts) != 1 or len({r[texts[0]] for r in rows}) != len(rows):
            return ""
        label_column = texts[0]

    points = [(r[label_column], float(r[measure])) for r in rows if r.get(measure) is not None]
    if len(points) < 2:
        return ""
    if period:
        points.sort(key=lambda p: p[0])
    name = str(measure).replace("_", " ")
    high, low = max(points, key=lambda p: p[1]), min(points, key=lambda p: p[1])
    lines = []
    if period:
        (before_key, before), (last_key, last) = points[-2], points[-1]
        change = last - before
        percent = f" ({change / abs(before):+.1%})" if before else ""
        lines.append(f"{name}: {_label(last_key)} was {_fmt(last)}, {'up' if change >= 0 else 'down'} "
                     f"{_fmt(abs(change))}{percent} from {_label(before_key)}. "
                     "The latest period may not be complete.")
    lines.append(f"Highest {name}: {_label(high[0])} ({_fmt(high[1])}); "
                 f"lowest: {_label(low[0])} ({_fmt(low[1])}).")
    if len(points) >= MIN_POINTS_FOR_UNUSUAL:
        values = [v for _, v in points]
        middle = median(values)
        spread = median(abs(v - middle) for v in values)
        if spread:
            unusual = [f"{_label(k)} ({_fmt(v)})" for k, v in points
                       if 0.6745 * abs(v - middle) / spread > _UNUSUAL_SCORE]
            if unusual:
                lines.append(f"Unusual compared with the typical {_fmt(middle)}: {', '.join(unusual[:5])}. "
                             "This is a statistical flag, not proof of a problem.")
    return "\n".join(lines)
