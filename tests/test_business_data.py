"""Realistic business data. Every total is checked against figures worked out in Python.

The database tests need a disposable PostgreSQL: set DATAMIND_TEST_PG_URL
(SQLAlchemy URL) or DATAMIND_TEST_PSQL (psql connection arguments)."""
import json
import os
import shlex
import subprocess
import uuid
from datetime import date, timedelta
from decimal import Decimal

import pytest

import audit
from agents.analytics_agent import AnalyticsAgent
from agents.answer_agent import AnswerAgent
from agents.error_recovery_agent import ErrorRecoveryAgent, safe_feedback
from agents.result_verification_agent import ResultVerificationAgent
from analytics_tools import finance, quality_rules, report_summary
from auth_limiter import FailureLimiter
from database import limits
from database.relationships import expand_for_joins, schema_changes


def _runner():
    url, args = os.getenv("DATAMIND_TEST_PG_URL", ""), os.getenv("DATAMIND_TEST_PSQL", "")
    if url:
        sqlalchemy = pytest.importorskip("sqlalchemy")
        engine = sqlalchemy.create_engine(url)

        def run(sql):
            with engine.begin() as conn:
                result = conn.execute(sqlalchemy.text(sql))
                return [tuple(r) for r in result] if result.returns_rows else []
        return run
    if args:
        def run(sql):
            done = subprocess.run(
                ["psql", *shlex.split(args), "-X", "-q", "-A", "-t", "-F", "\x1f",
                 "-v", "ON_ERROR_STOP=1", "-c", sql.replace(r"\:", ":")],
                capture_output=True, text=True, check=True)
            return [tuple(line.split("\x1f")) for line in done.stdout.splitlines() if line]
        return run
    pytest.skip("needs DATAMIND_TEST_PG_URL or DATAMIND_TEST_PSQL")


@pytest.fixture
def db():
    run = _runner()
    schema = f"dm_test_{uuid.uuid4().hex[:8]}"
    run(f"CREATE SCHEMA {schema}")
    try:
        yield run, schema
    finally:
        run(f"DROP SCHEMA {schema} CASCADE")


# (revenue, cost) including a sale with no cost recorded and a refund
SALES = [("1200.50", "700.25"), ("800.00", None), ("-150.00", "-90.00"), ("99.99", "40.01")]


def _load_sales(run, schema):
    run(f"CREATE TABLE {schema}.sales (id serial PRIMARY KEY, revenue numeric(12,2), cost numeric(12,2))")
    values = ", ".join(f"({r}, {c if c is not None else 'NULL'})" for r, c in SALES)
    run(f"INSERT INTO {schema}.sales (revenue, cost) VALUES {values}")


def test_gross_profit_ignores_sales_with_no_cost(db):
    run, schema = db
    _load_sales(run, schema)
    columns = {"revenue": "revenue", "cost_of_goods": "cost"}
    result = finance.summarize(run(finance.summary_sql(f"{schema}.sales", columns))[0], columns)

    complete = [(Decimal(r), Decimal(c)) for r, c in SALES if c is not None]
    revenue, cost = sum(r for r, _ in complete), sum(c for _, c in complete)
    assert result["revenue"] == float(sum(Decimal(r) for r, _ in SALES))
    assert result["gross_profit"] == float(revenue - cost)
    assert result["gross_margin_percent"] == float(round((revenue - cost) * 100 / revenue, 2))
    assert result["incomplete_rows"] == 1 and "1 of 4 rows" in result["warnings"][0]
    assert "net_profit" not in result


def test_net_profit_and_empty_table(db):
    run, schema = db
    run(f"CREATE TABLE {schema}.ledger (r numeric, c numeric, e numeric, t numeric)")
    columns = {"revenue": "r", "cost_of_goods": "c", "operating_expenses": "e", "tax": "t"}
    sql = finance.summary_sql(f"{schema}.ledger", columns)
    assert finance.summarize(run(sql)[0], columns)["net_margin_percent"] is None
    run(f"INSERT INTO {schema}.ledger VALUES (1000, 400, 100, 50), (500, 200, 50, 25)")
    result = finance.summarize(run(sql)[0], columns)
    assert result["net_profit"] == 1500 - 600 - 150 - 75
    assert result["net_margin_percent"] == 45.0


@pytest.mark.parametrize(("table", "column", "expected"), [
    ("public.sales", "total_amount", True),
    ("public.sales_orders", "line_total", True),
    ("public.purchase_orders", "total_amount", False),
    ("public.expenses", "total_amount", False),
    ("public.patients", "total_amount", False),
    ("public.shop", "revenue", True),
    ("public.sales_returns", "sales_amount", False),
    ("public.sales", "quantity", False),
])
def test_which_columns_may_be_called_revenue(table, column, expected):
    assert finance.is_revenue_column(table, column) is expected


def test_pages_cover_every_row_once(db):
    run, schema = db
    run(f"CREATE TABLE {schema}.items (id int PRIMARY KEY, name text)")
    run(f"INSERT INTO {schema}.items SELECT g, 'item ' || g FROM generate_series(1, 2501) g")
    seen = []
    for page in (1, 2, 3, 4):
        seen += [int(r[0]) for r in run(limits.page_sql(f"{schema}.items", ["id"], ["id"], page, 1000))]
    assert seen == list(range(1, 2502))
    assert int(run(limits.count_sql(f"SELECT id FROM {schema}.items WHERE id > 10 ORDER BY id;"))[0][0]) == 2491
    assert limits.page_sql("t", ["a"], [], -5, 10**9).endswith("ORDER BY ctid LIMIT 1000 OFFSET 0")


def test_quality_checks_find_planted_problems(db):
    run, schema = db
    run(f"CREATE TABLE {schema}.orders (id serial PRIMARY KEY, amount numeric, order_date date, "
        "due_date date, note text, billed_on text)")
    rows = [f"({100 + i % 5}, DATE '2025-01-01' + {i}, CURRENT_DATE + 30, 'ok', '2025-02-{i + 1:02d}')"
            for i in range(20)]
    rows.append("(999999, CURRENT_DATE + 400, CURRENT_DATE + 30, '   ', '03/04/2025')")
    run(f"INSERT INTO {schema}.orders (amount, order_date, due_date, note, billed_on) VALUES {','.join(rows)}")
    columns = [{"name": n, "type": t} for n, t in (
        ("id", "INTEGER"), ("amount", "NUMERIC"), ("order_date", "DATE"), ("due_date", "DATE"),
        ("note", "TEXT"), ("billed_on", "TEXT"))]
    found = {(column, problem): int(run(sql)[0][0])
             for column, problem, _, sql in quality_rules.suspicious_checks(schema, "orders", columns, {"id"})}
    found = {key: count for key, count in found.items() if count}
    assert found == {
        ("amount", "unusually large or small values"): 1,
        ("order_date", "dates in the future"): 1,
        ("note", "blank text instead of a value"): 1,
        ("billed_on", "dates written in a different format from the rest"): 1,
    }


def test_months_with_no_sales_count_as_zero():
    history = [("2025-11", 100.0), ("2026-02", 50.0)]
    assert report_summary.fill_gaps(history, "monthly") == [
        ("2025-11", 100.0), ("2025-12", 0.0), ("2026-01", 0.0), ("2026-02", 50.0)]
    assert [k for k, _ in report_summary.fill_gaps([("2025-Q4", 1), ("2026-Q2", 1)], "quarterly")] == [
        "2025-Q4", "2026-Q1", "2026-Q2"]
    with pytest.raises(ValueError, match="too many periods"):
        report_summary.fill_gaps([("1900-01-01", 1), ("2026-01-01", 1)], "daily")


def test_anomaly_comparison_and_backtest():
    months = [f"2025-{m:02d}" for m in range(1, 13)] + ["2026-01"]
    history = [(m, 100.0 + i) for i, m in enumerate(months)]
    assert report_summary.anomalies(history) == []
    history[6] = (history[6][0], 900.0)
    assert [a[0] for a in report_summary.anomalies(history)] == ["2025-07"]
    latest, before, change = report_summary.year_over_year(history, "monthly")
    assert (latest, before, round(change, 2)) == ("2026-01", "2025-01", 12.0)
    assert report_summary.forecast_error(history[:5]) is None
    text = report_summary.summarize(history, [], {"rows": 13})
    assert any("Unusual month: 2025-07" in line for line in text["observations"])
    assert any("same month a year earlier" in line for line in text["observations"])


def _analyse(rows, metric):
    return AnalyticsAgent().run({"rows": rows}, metric, include_summary=True)


def test_analytics_agent_never_guesses_money_columns():
    assert _analyse([{"age": 30}, {"age": 40}], "revenue")["metrics"] == {}
    partial = _analyse([{"revenue": 100, "unit_cost": 4}], "profit_loss")
    assert partial["metrics"] == {"total_revenue": 100.0}
    assert "validated COGS" in partial["message"]


def test_analytics_agent_requires_separate_cogs_and_operating_expenses():
    ambiguous = _analyse([{"revenue": 100, "expenses": 60}], "profit_loss")
    assert ambiguous["metrics"] == {"total_revenue": 100.0}
    assert "validated COGS" in ambiguous["message"]

    gross = _analyse(
        [{"revenue": 100, "cogs": 60}, {"revenue": 500, "cogs": 200}],
        "profit_loss",
    )
    assert gross["metrics"]["gross_profit"] == 340.0
    assert "net_profit" not in gross["metrics"]
    assert "operating expenses" in gross["message"]

    net = _analyse(
        [{"revenue": 100, "cogs": 60, "operating_expenses": 10},
         {"revenue": 500, "cogs": 200, "operating_expenses": 20}],
        "profit_loss",
    )
    assert net["metrics"]["net_profit"] == 310.0

    incomplete = _analyse(
        [{"revenue": 100, "cogs": 60, "operating_expenses": 10},
         {"revenue": 500, "cogs": None, "operating_expenses": 20}],
        "profit_loss",
    )
    assert "gross_profit" not in incomplete["metrics"]
    assert "net_profit" not in incomplete["metrics"]


def test_analytics_agent_does_not_add_up_percentages_or_years():
    rows = [{"year": 2025, "profit_margin": 40.0}, {"year": 2026, "profit_margin": 60.0}]
    metrics = _analyse(rows, "total")["metrics"]
    assert metrics == {"rows_analyzed": 2, "profit_margin_average": 50.0}


def test_verification_and_answer_agents():
    result = {"rows": [{"amount": 1}], "columns": ["amount"], "row_count": 1}
    bad = ResultVerificationAgent().run(result, {"metrics": {"total": float("nan")}})
    assert not bad["verified"]
    assert ResultVerificationAgent().run(result, {"metrics": {"total": 1.0}})["verified"]
    assert AnswerAgent().run(2, [{}, {}]) == "Here are the 2 records I found."


def test_recovery_agent_retries_only_what_a_rewrite_can_fix():
    class Failure(Exception):
        sqlstate = "42703"
    feedback = safe_feedback(Failure("column secret_value does not exist"))
    assert "42703" in feedback and "secret_value" not in feedback
    assert ErrorRecoveryAgent().recover("relation does not exist", 1)["recoverable"]
    assert not ErrorRecoveryAgent().recover("permission denied", 1)["recoverable"]
    assert not ErrorRecoveryAgent().recover("invalid SQL syntax", 3)["recoverable"]


SHOP = {
    "public.customers": {"columns": [{"name": "id", "type": "INTEGER"}], "foreign_keys": []},
    "public.orders": {"columns": [{"name": "id", "type": "INTEGER"}],
                      "foreign_keys": [{"references": "public.customers"}]},
    "public.order_items": {"columns": [{"name": "id", "type": "INTEGER"}],
                           "foreign_keys": [{"references": "public.orders"}, {"references": "public.products"}]},
    "public.products": {"columns": [{"name": "id", "type": "INTEGER"}], "foreign_keys": []},
    "public.logs": {"columns": [{"name": "id", "type": "INTEGER"}], "foreign_keys": []},
}


def test_joins_include_bridge_tables():
    tables = expand_for_joins(["public.customers", "public.products"], SHOP)
    assert {"public.orders", "public.order_items"} <= set(tables) and "public.logs" not in tables
    assert expand_for_joins(["public.logs"], SHOP) == ["public.logs"]


def test_schema_changes_are_described():
    new = {k: v for k, v in SHOP.items() if k != "public.logs"}
    new["public.products"] = {"columns": [{"name": "id", "type": "BIGINT"}, {"name": "sku", "type": "TEXT"}],
                              "foreign_keys": []}
    assert schema_changes(SHOP, new) == [
        "Table removed: public.logs", "Column added: public.products.sku",
        "Type changed: public.products.id INTEGER -> BIGINT"]
    assert schema_changes(SHOP, SHOP) == []


def test_password_guessing_is_locked_and_recovers():
    now = [1000.0]
    limiter = FailureLimiter(max_failures=3, lock_seconds=30, clock=lambda: now[0])
    assert [limiter.fail("a"), limiter.fail("a"), limiter.fail("a")] == [0, 0, 30]
    assert limiter.wait("a") > 0 and limiter.wait("b") == 0
    now[0] += 31
    assert limiter.wait("a") == 0


def test_audit_log_keeps_only_safe_fields(tmp_path, monkeypatch):
    monkeypatch.setenv("DATAMIND_AUDIT_LOG", str(tmp_path / "a.log"))
    audit.record("delete", user="asha", table="sales", password="hunter2", sql="DELETE ...")
    entry = json.loads((tmp_path / "a.log").read_text().strip())
    assert entry["user"] == "asha" and set(entry) == {"time", "action", "user", "table"}


def test_large_results_are_cut_and_counted(monkeypatch):
    url = os.getenv("DATAMIND_TEST_PG_URL", "")
    if not url:
        pytest.skip("needs DATAMIND_TEST_PG_URL")
    sqlalchemy = pytest.importorskip("sqlalchemy")
    from database import executor

    monkeypatch.setattr(executor, "read_only_engine", sqlalchemy.create_engine(url))
    result = executor.execute_query("SELECT g FROM generate_series(1, 25) AS g", limit=10)
    assert len(result["rows"]) == 10 and result["row_count"] == 25 and result["truncated"]
