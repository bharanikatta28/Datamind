"""Which data-quality checks apply to which columns. Pure Python, no database."""
import re

EMAIL_PATTERN = r"^[^@\s]+@[^@\s]+\.[^@\s]+$"
PHONE_DIGITS = (7, 15)

_TEXT = ("CHAR", "TEXT", "STRING")
_EMAIL_NAME = re.compile(r"(^|_)e?_?mail(_|$)|email", re.I)
_PHONE_NAME = re.compile(r"phone|mobile|(^|_)(tel|contact_?(no|number|num))(_|$)", re.I)
_LABEL_NAME = re.compile(
    r"(^|_)(city|state|region|country|department|category|status|type|gender|segment|brand)(_|$)", re.I)

SUGGESTIONS = {
    "email": "Check these addresses for typos or missing parts and correct or remove them.",
    "phone": "Check these numbers; keep 7 to 15 digits, optionally with a country code.",
    "whitespace": "Trim leading and trailing spaces so the same value is not stored two ways.",
    "case": "Pick one spelling or capitalisation per value and standardise the rest.",
}
PROBLEMS = {
    "email": "invalid email address",
    "phone": "invalid phone number",
    "whitespace": "leading or trailing spaces",
    "case": "inconsistent capitalisation or spacing",
}


def is_text(sql_type: str) -> bool:
    return any(k in sql_type.upper() for k in _TEXT)


def rules_for(columns, primary_keys=()):
    """columns: [{"name", "type"}]. Returns [(column, rule)] for text columns only."""
    found = []
    for col in columns:
        name = col["name"]
        if not is_text(col["type"]) or name in primary_keys:
            continue
        if _EMAIL_NAME.search(name):
            found.append((name, "email"))
        elif _PHONE_NAME.search(name):
            found.append((name, "phone"))
        else:
            found.append((name, "whitespace"))
            if _LABEL_NAME.search(name):
                found.append((name, "case"))
    return found


def _quote_ident(value):
    if not isinstance(value, str) or not value or "\x00" in value:
        raise ValueError("Invalid SQL identifier")
    return '"' + value.replace('"', '""') + '"'


def invalid_date_count_sql(schema, table, column, future_days=3650):
    """For text date columns: count invalid ISO dates and implausibly future dates.

    Uses PostgreSQL's pg_input_is_valid (available in modern PostgreSQL).
    """
    qtable = f"{_quote_ident(schema)}.{_quote_ident(table)}"
    qcol = _quote_ident(column)
    return f"""SELECT COUNT(*) AS affected_count
FROM {qtable}
WHERE NULLIF(BTRIM({qcol}::text), '') IS NOT NULL
  AND (
    NOT pg_input_is_valid(BTRIM({qcol}::text), 'date')
    OR CASE WHEN pg_input_is_valid(BTRIM({qcol}::text), 'date')
      THEN BTRIM({qcol}::text)::date > CURRENT_DATE + INTERVAL '{int(future_days)} days'
      ELSE FALSE END
  )"""


def orphan_foreign_key_count_sql(schema, table, column, parent_schema,
                                 parent_table, parent_column):
    child = f"{_quote_ident(schema)}.{_quote_ident(table)}"
    parent = f"{_quote_ident(parent_schema)}.{_quote_ident(parent_table)}"
    c, p = _quote_ident(column), _quote_ident(parent_column)
    return f"""SELECT COUNT(*) AS affected_count
FROM {child} AS child
WHERE child.{c} IS NOT NULL
  AND NOT EXISTS (
    SELECT 1 FROM {parent} AS parent
    WHERE parent.{p} = child.{c}
  )"""


def numeric_outlier_count_sql(schema, table, column):
    """IQR fence count computed in PostgreSQL; output includes the method."""
    qtable = f"{_quote_ident(schema)}.{_quote_ident(table)}"
    qcol = _quote_ident(column)
    return f"""WITH bounds AS (
  SELECT percentile_cont(0.25) WITHIN GROUP (ORDER BY {qcol}) AS q1,
         percentile_cont(0.75) WITHIN GROUP (ORDER BY {qcol}) AS q3
  FROM {qtable} WHERE {qcol} IS NOT NULL
), fence AS (
  SELECT q1 - 1.5 * (q3 - q1) AS lower_bound,
         q3 + 1.5 * (q3 - q1) AS upper_bound FROM bounds
)
SELECT COUNT(*) AS affected_count, 'IQR (1.5 × IQR)' AS method
FROM {qtable}, fence
WHERE {qcol} IS NOT NULL
  AND ({qcol} < lower_bound OR {qcol} > upper_bound)"""
