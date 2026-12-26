from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import re


_CURRENCY_FIELDS = {
    "currency", "currency_code", "currencycode", "iso_currency_code", "currency_type"
}
_CURRENCY_SYMBOLS = {
    "INR": "₹", "USD": "$", "EUR": "€", "GBP": "£", "JPY": "¥",
    "CAD": "CA$", "AUD": "A$", "AED": "د.إ ", "SGD": "S$",
}
_MONEY_WORDS = {
    "amount", "revenue", "sales", "profit", "loss", "expense", "expenses",
    "cost", "cogs", "price", "income", "turnover", "margin", "payment",
}


def _indian_grouping(value: Decimal) -> str:
    """Format a decimal with Indian lakh/crore comma placement."""
    rounded = value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    sign = "-" if rounded < 0 else ""
    whole, fraction = f"{abs(rounded):.2f}".split(".")
    if len(whole) > 3:
        last_three = whole[-3:]
        leading = whole[:-3]
        groups = []
        while leading:
            groups.insert(0, leading[-2:])
            leading = leading[:-2]
        whole = ",".join(groups + [last_three])
    return f"{sign}{whole}.{fraction}"


def _currency_from_rows(rows):
    found = set()
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        for key, value in row.items():
            normalized = re.sub(r"[^a-z0-9]+", "_", str(key).casefold()).strip("_")
            if normalized in _CURRENCY_FIELDS and value not in (None, ""):
                code = str(value).strip().upper()
                if code in _CURRENCY_SYMBOLS:
                    found.add(code)
    return next(iter(found)) if len(found) == 1 else None


class AnswerAgent:
    """Formats verified local results; it never sends records to an LLM."""

    _currency_from_rows = staticmethod(_currency_from_rows)

    @staticmethod
    def _format_value(name, value, currency_code=None):
        if isinstance(value, bool):
            return str(value)
        if not isinstance(value, (int, float, Decimal)):
            return str(value)
        try:
            number = Decimal(str(value))
        except (InvalidOperation, ValueError):
            return str(value)
        if not number.is_finite():
            return "unavailable"
        words = set(re.findall(r"[a-z0-9]+", str(name).casefold()))
        is_percentage = bool(words & {"pct", "percent", "percentage", "margin"})
        if is_percentage:
            return f"{number:,.2f}%"
        is_money = bool(words & _MONEY_WORDS)
        if is_money:
            symbol = _CURRENCY_SYMBOLS.get(currency_code or "", "")
            formatted = (_indian_grouping(number) if currency_code == "INR"
                         else f"{number:,.2f}")
            return f"{symbol}{formatted}"
        if number == number.to_integral_value():
            return f"{int(number):,}"
        return f"{number:,.2f}"

    @classmethod
    def _format_metrics(cls, metrics, currency_code=None):
        parts = []
        for name, value in metrics.items():
            label = str(name).replace("_", " ")
            parts.append(f"{label}: {cls._format_value(name, value, currency_code)}")
        return "; ".join(parts)

    def run(
        self,
        row_count,
        rows,
        metrics=None,
        analytics_message="",
        question="",
        aggregate_result=False,
    ):
        metrics = metrics or {}
        currency_code = _currency_from_rows(rows)
        if metrics:
            summary = self._format_metrics(metrics, currency_code)
            prefix = (
                "The query returned an aggregated result, not a single source record. "
                if aggregate_result else ""
            )
            if analytics_message:
                return f"{prefix}Here is what I calculated. {analytics_message} {summary}"
            return f"{prefix}Here is what I calculated. {summary}"

        if aggregate_result:
            message = "The query returned an aggregated result row. It represents a calculation, not a single source record."
            if analytics_message:
                message += " " + str(analytics_message)
            return message

        if not rows:
            return analytics_message or (
                "I looked through the connected data, but I couldn't find "
                "a matching record."
            )

        if row_count == 1 and len(rows) == 1:
            return "Here is the record I found."

        if row_count > len(rows):
            base = f"Here are the first {len(rows):,} of {row_count:,} records I found."
        else:
            base = f"Here are the {row_count:,} records I found."
        return f"{analytics_message} {base}".strip() if analytics_message else base
