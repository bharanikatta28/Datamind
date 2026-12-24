"""Reads dates and numbers that were saved as text (common after a CSV import).

Pure Python: no database and no LLM. Nothing here changes stored data."""
import re
from datetime import date, datetime, timedelta
from decimal import Decimal

EMPTY = {"", "-", "--", "n/a", "na", "null", "none", "nil", "nan"}
_TIME = r"(?:[ T]\d{1,2}:\d{2}.*)?"
_YEAR_FIRST = re.compile(r"(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})" + _TIME)
_YEAR_LAST = re.compile(r"(\d{1,2})[-/.](\d{1,2})[-/.](\d{4}|\d{2})" + _TIME)
_DAY_NAME = re.compile(r"(\d{1,2})[- /]([A-Za-z]{3,9})\.?[- /,]+(\d{4}|\d{2})" + _TIME)
_NAME_DAY = re.compile(r"([A-Za-z]{3,9})\.?[- ](\d{1,2}),?[- ]+(\d{4})" + _TIME)
_MONTHS = {name: number for number, name in enumerate(
    "jan feb mar apr may jun jul aug sep oct nov dec".split(), 1)}
_FULL_MONTHS = ("january february march april may june july august "
                "september october november december sept").split()

_CURRENCY = re.compile(r"(?i)₹|\$|€|£|\brs\.?|\binr\b|\busd\b|/-$")
_NUMBER = re.compile(r"[+-]?(?:\d{1,3}(?:,\d{2,3})*,\d{3}|\d+)(?:\.\d+)?|[+-]?\.\d+")
_NOT_A_MEASURE = re.compile(
    r"(^|_)(phone|mobile|contact|zip|pin|pincode|postal|aadhaar|aadhar|code|no|number)($|_)", re.I)


def is_empty(value) -> bool:
    return value is None or str(value).strip().lower() in EMPTY


def _month(word):
    word = word.lower()
    if len(word) > 3 and word not in _FULL_MONTHS:
        return None
    return _MONTHS.get(word[:3])


def _build(year, month, day):
    year = int(year)
    if year < 100:
        year += 2000 if year < 70 else 1900
    try:
        return date(year, int(month), int(day))
    except (ValueError, TypeError):
        return None


def parse_date(value, day_first=True):
    """A date, or None when the value is not a real calendar date."""
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value).strip()
    if found := _YEAR_FIRST.fullmatch(text):
        return _build(*found.groups())
    if found := _YEAR_LAST.fullmatch(text):
        first, second, year = found.groups()
        day, month = (first, second) if day_first else (second, first)
        return _build(year, month, day)
    if found := _DAY_NAME.fullmatch(text):
        day, name, year = found.groups()
        return _build(year, _month(name), day)
    if found := _NAME_DAY.fullmatch(text):
        name, day, year = found.groups()
        return _build(year, _month(name), day)
    return None


def day_comes_first(values) -> bool:
    """13-04-2025 or 04-13-2025? Decided for the whole column; day first unless
    the column proves otherwise."""
    first_over_12 = second_over_12 = False
    for value in values:
        if isinstance(value, str) and (found := _YEAR_LAST.fullmatch(value.strip())):
            first_over_12 |= int(found[1]) > 12
            second_over_12 |= int(found[2]) > 12
    return first_over_12 or not second_over_12


def parse_number(value):
    """A float, or None. Accepts currency signs, thousands commas and (500) for -500."""
    if isinstance(value, (int, float, Decimal)) and not isinstance(value, bool):
        return float(value)
    text = str(value).strip()
    negative = text.startswith("(") and text.endswith(")")
    if negative:
        text = text[1:-1]
    text = re.sub(r"\s", "", _CURRENCY.sub("", text))
    if not _NUMBER.fullmatch(text):
        return None
    number = float(text.replace(",", ""))
    return -number if negative else number


def _has_leading_zero(value) -> bool:
    return bool(re.match(r"\D*0\d", str(value).strip()))


def column_kind(name: str, sample, share: float = 0.8):
    """'date', 'number' or None for a text column, judged from sample values."""
    filled = [v for v in sample if not is_empty(v)]
    if not filled:
        return None
    day_first = day_comes_first(filled)
    if sum(parse_date(v, day_first) is not None for v in filled) >= share * len(filled):
        return "date"
    if _NOT_A_MEASURE.search(name) or any(_has_leading_zero(v) for v in filled):
        return None
    if sum(parse_number(v) is not None for v in filled) >= share * len(filled):
        return "number"
    return None


def period_key(day: date, period: str) -> str:
    if period == "daily":
        return day.isoformat()
    if period == "weekly":
        return (day - timedelta(days=day.weekday())).isoformat()
    if period == "monthly":
        return f"{day.year}-{day.month:02d}"
    if period == "quarterly":
        return f"{day.year}-Q{(day.month - 1) // 3 + 1}"
    return str(day.year)


def period_sums(rows, period: str, date_name: str, amount_name: str):
    """rows are (date value, amount value, how many such rows). Returns sorted
    (period, total) pairs. A value that can't be read stops the report, so a
    total is never silently short."""
    rows = list(rows)
    day_first = day_comes_first(r[0] for r in rows)
    totals, bad_dates, bad_amounts = {}, 0, 0
    for raw_day, raw_amount, count in rows:
        if is_empty(raw_day):
            continue
        day = parse_date(raw_day, day_first)
        if day is None:
            bad_dates += count
            continue
        amount = 0.0 if is_empty(raw_amount) else parse_number(raw_amount)
        if amount is None:
            bad_amounts += count
            continue
        key = period_key(day, period)
        totals[key] = totals.get(key, 0.0) + amount * count
    if bad_dates:
        raise ValueError(f"{bad_dates} values in '{date_name}' are not dates like 2025-04-13, "
                         "13-04-2025 or 13 Apr 2025.")
    if bad_amounts:
        raise ValueError(f"{bad_amounts} values in '{amount_name}' are not numbers like 1200 or 1,200.50.")
    return sorted((key, round(total, 4)) for key, total in totals.items())
