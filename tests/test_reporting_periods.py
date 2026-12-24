from datetime import date, timedelta
from sqlalchemy import create_engine, text
import pytest
from analytics_tools import insights

SCHEMA = {"sales": {"columns": [
    {"name": "id", "type": "INTEGER", "nullable": False},
    {"name": "sold_on", "type": "DATE", "nullable": True},
    {"name": "amount", "type": "NUMERIC", "nullable": True}], "primary_keys": ["id"]}}


def _engine(rows):
    engine=create_engine("sqlite://")
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE sales (id INTEGER PRIMARY KEY, sold_on DATE, amount NUMERIC)"))
        conn.execute(text("INSERT INTO sales (sold_on, amount) VALUES (:d, :a)"), rows)
    return engine


def test_monthly_period_bucketing_aggregates_in_database():
    today=date.today(); first=today.replace(day=1)
    rows=[{"d": first-timedelta(days=2), "a": 10}, {"d": first-timedelta(days=1), "a": 15}]
    engine=_engine(rows)
    result=insights.period_totals(engine, SCHEMA, "sales", "sold_on", "amount", "monthly")
    assert result and result[-1][1] == 25.0
    engine.dispose()


def test_insufficient_period_data_has_clear_message():
    with pytest.raises(ValueError, match="Not enough data.*weekly.*6 complete weeks"):
        insights.validate_period_history([("2026-01-01", 10)], "weekly")


def test_all_supported_period_names_have_thresholds():
    assert set(insights.MIN_PERIODS) == {"daily", "weekly", "monthly", "quarterly", "annual"}
    assert insights.MIN_PERIODS["daily"] == 7
    assert insights.MIN_PERIODS["annual"] == 2

@pytest.mark.parametrize(("period", "dates", "expected_label"), [
    ("daily", [date(2024, 1, 2), date(2024, 1, 2)], "2024-01-02"),
    ("weekly", [date(2024, 1, 2), date(2024, 1, 4)], "2024-01-01"),
    ("monthly", [date(2024, 1, 2), date(2024, 1, 20)], "2024-01"),
    ("quarterly", [date(2024, 1, 2), date(2024, 3, 20)], "2024-Q1"),
    ("annual", [date(2024, 1, 2), date(2024, 11, 20)], "2024"),
])
def test_period_bucket_labels_and_sum(period, dates, expected_label):
    engine=_engine([{"d": day, "a": 5} for day in dates])
    result=insights.period_totals(engine, SCHEMA, "sales", "sold_on", "amount", period)
    assert result == [(expected_label, 10.0)]
    engine.dispose()
