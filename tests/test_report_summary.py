import os


os.environ.setdefault("DATABASE_URL", "postgresql+psycopg://test:test@localhost/test")
os.environ.setdefault("GEMINI_API_KEY", "test-key")

from analytics_tools import pdf_report, report_summary

CLEAN = {"rows": 100, "duplicate_rows": 0, "missing_values": {}, "negative_values": {}, "issues": []}


def months(values, start_year=2025):
    return [(f"{start_year + i // 12}-{i % 12 + 1:02d}", float(v)) for i, v in enumerate(values)]


def texts(result, priority=None):
    return [r["text"] for r in result["recommendations"] if priority in (None, r["priority"])]


def test_highlights_describe_the_numbers():
    history = months([100, 100, 100, 100, 100, 110])
    result = report_summary.summarize(history, [("2025-07", 115.0)], CLEAN, "sales.amount")
    joined = " ".join(result["highlights"])
    assert "2025-06: sales.amount rose 10.0%" in joined
    assert "Best month: 2025-06 (110.00)" in joined
    assert "Estimate for 2025-07: 115.00" in joined


def test_falling_trend_is_high_priority():
    history = months([200, 200, 200, 100, 100, 100])
    result = report_summary.summarize(history, [("2025-07", 90.0)], CLEAN)
    assert any("dropped about 50%" in t for t in texts(result, "high"))


def test_rising_trend_is_low_priority_not_an_alarm():
    history = months([100, 100, 100, 150, 150, 150])
    result = report_summary.summarize(history, [], CLEAN)
    assert any("up about 50%" in t for t in texts(result, "low"))
    assert not texts(result, "high")


def test_quality_findings_become_recommendations_sorted_by_priority():
    quality = {"rows": 100, "duplicate_rows": 10, "missing_values": {"region": 2},
               "negative_values": {"amount": 1},
               "issues": [{"column": "email", "problem": "invalid email address", "affected": 6,
                           "suggestion": "Check these addresses."}]}
    result = report_summary.summarize(months([100] * 12), [], quality)
    levels = [r["priority"] for r in result["recommendations"]]
    assert levels == sorted(levels, key=report_summary.PRIORITY_ORDER.get)
    high = texts(result, "high")
    assert any("10 rows repeat" in t for t in high)
    assert any("'email': 6 with invalid email address" in t for t in high)
    assert any("'region'" in t for t in texts(result, "medium"))
    assert any("negative values in 'amount'" in t for t in texts(result, "medium"))


def test_clean_data_says_checks_are_limited():
    result = report_summary.summarize(months([100, 101] * 6), [], CLEAN)
    assert any("not a full audit" in t for t in texts(result))


def test_short_history_and_volatility_are_flagged():
    result = report_summary.summarize(months([10, 500, 20, 400, 30, 600]), [], CLEAN)
    assert any("swing a lot" in t for t in texts(result, "medium"))
    assert any("Only 6 complete months" in t for t in texts(result, "low"))


def test_zero_values_and_zero_rows_do_not_crash():
    zero = {**CLEAN, "rows": 0, "duplicate_rows": 2}
    result = report_summary.summarize(months([0, 0, 0, 0, 0, 0]), [], zero)
    assert any("2 rows repeat" in t for t in texts(result))
    assert report_summary.summarize([], [], CLEAN)["highlights"] == []


def test_pdf_with_summary_and_awkward_text():
    history = months(range(100, 112))
    quality = {**CLEAN, "missing_values": {"a<b & c": 3}}
    assert pdf_report.build("sales & <co>.amount", history, [("2026-01", 120.0)], quality).startswith(b"%PDF")

