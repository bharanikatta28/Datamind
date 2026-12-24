from datetime import date

import pytest

from analytics_tools import text_values as tv


@pytest.mark.parametrize("value", [
    "2025-04-13", "2025/04/13", "13-04-2025", "13/4/2025", "13.04.25", "13 Apr 2025",
    "13-April-2025", "April 13, 2025", "2025-04-13 10:30:00", "2025-04-13T10:30:00Z"])
def test_date_formats(value):
    assert tv.parse_date(value) == date(2025, 4, 13)


@pytest.mark.parametrize("value", ["31-02-2025", "soon", "2025-13-01", "12345", "13 Apple 2025"])
def test_not_dates(value):
    assert tv.parse_date(value) is None


def test_day_or_month_first_is_decided_per_column():
    assert tv.day_comes_first(["01-02-2025", "03-04-2025"])
    assert not tv.day_comes_first(["01-02-2025", "04-13-2025"])


@pytest.mark.parametrize(("value", "expected"), [
    ("1200", 1200), ("1,200.50", 1200.5), ("1,25,000", 125000), ("₹ 500", 500),
    ("Rs. 75/-", 75), ("$1,000.00", 1000), ("(500)", -500), ("-3.5", -3.5)])
def test_numbers(value, expected):
    assert tv.parse_number(value) == expected


@pytest.mark.parametrize("value", ["1,2,3", "12%", "abc", "1.2.3", "12 kg"])
def test_not_numbers(value):
    assert tv.parse_number(value) is None


def test_column_kind():
    assert tv.column_kind("sold_on", ["13-04-2025", "N/A", "14-04-2025", "15-04-2025", "16-04-2025"]) == "date"
    assert tv.column_kind("amount", ["₹1,200", "300", "-"]) == "number"
    assert tv.column_kind("phone", ["9876543210"]) is None
    assert tv.column_kind("item", ["007", "010"]) is None
    assert tv.column_kind("city", ["Pune", "Delhi"]) is None


def test_period_sums():
    rows = [("13-01-2025", "1,000", 2), ("20-01-2025", 50.0, 1), ("01-02-2025", "-", 1), (None, "9", 1)]
    assert tv.period_sums(rows, "monthly", "d", "a") == [("2025-01", 2050.0), ("2025-02", 0.0)]
    assert tv.period_sums(rows, "quarterly", "d", "a") == [("2025-Q1", 2050.0)]


def test_unreadable_values_stop_the_report():
    with pytest.raises(ValueError, match="2 values in 'd' are not dates"):
        tv.period_sums([("soon", "1", 2)], "monthly", "d", "a")
    with pytest.raises(ValueError, match="1 values in 'a' are not numbers"):
        tv.period_sums([("2025-01-01", "abc", 1)], "monthly", "d", "a")
