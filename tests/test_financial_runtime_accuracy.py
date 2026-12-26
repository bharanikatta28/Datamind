"""Regression tests for value-aware financial discovery and run-time verification."""
from datetime import date
from decimal import Decimal

import pytest

pytest.importorskip("sqlglot")
from sqlalchemy import create_engine, text

from analytics_tools.semantic_finance import (
    build_financial_sql,
    discover_financial_fields,
    profile_financial_values,
    verify_financial_source_totals,
)


def test_unit_prices_are_not_summed_and_are_extended_by_quantity():
    schema = {
        "public.order_lines": {"columns": [
            {"name": "unit_price", "type": "NUMERIC"},
            {"name": "unit_cost", "type": "NUMERIC"},
            {"name": "quantity", "type": "INTEGER"},
            {"name": "ordered_on", "type": "DATE"},
        ]}
    }
    fields = discover_financial_fields(schema)
    assert fields["revenue"]["selected"]["multiply"] == ("public.order_lines", "quantity")
    assert fields["cogs"]["selected"]["multiply"] == ("public.order_lines", "quantity")
    assert fields["revenue"]["selected"]["column"] == "unit_price"
    assert fields["cogs"]["selected"]["column"] == "unit_cost"


def test_value_profile_detects_discount_already_included_and_avoids_double_deduction():
    engine = create_engine("sqlite+pysqlite:///:memory:")
    with engine.begin() as connection:
        connection.execute(text("""
            CREATE TABLE transactions (
                extended_total NUMERIC, unit_price NUMERIC, unit_cost NUMERIC,
                quantity INTEGER, discount_pct NUMERIC, recorded_at DATE
            )
        """))
        connection.execute(text("""
            INSERT INTO transactions VALUES
            (90, 100, 40, 1, 10, '2025-01-10'),
            (360, 200, 80, 2, 10, '2025-01-11'),
            (150, 150, 50, 1, 0, '2025-01-12')
        """))
    schema = {"main.transactions": {"columns": [
        {"name": "extended_total", "type": "NUMERIC"},
        {"name": "unit_price", "type": "NUMERIC"},
        {"name": "unit_cost", "type": "NUMERIC"},
        {"name": "quantity", "type": "INTEGER"},
        {"name": "discount_pct", "type": "NUMERIC"},
        {"name": "recorded_at", "type": "DATE"},
    ]}}
    profiles = profile_financial_values(schema, engine, force_refresh=True)
    fields = discover_financial_fields(schema, value_profiles=profiles)
    revenue = fields["revenue"]["selected"]
    assert revenue["discount_treatment"] == "already_included"
    assert revenue["discount_column"] == "main.transactions.discount_pct"
    sql = build_financial_sql(schema, {"revenue": revenue}, "revenue")
    assert "discount_pct" not in sql
    engine.dispose()


def test_value_profile_detects_gross_amount_that_requires_discount_deduction():
    engine = create_engine("sqlite+pysqlite:///:memory:")
    with engine.begin() as connection:
        connection.execute(text("""
            CREATE TABLE transactions (
                gross_total NUMERIC, unit_price NUMERIC,
                quantity INTEGER, discount_pct NUMERIC
            )
        """))
        connection.execute(text("""
            INSERT INTO transactions VALUES
            (100, 100, 1, 10), (400, 200, 2, 10), (150, 150, 1, 0)
        """))
    schema = {"main.transactions": {"columns": [
        {"name": "gross_total", "type": "NUMERIC"},
        {"name": "unit_price", "type": "NUMERIC"},
        {"name": "quantity", "type": "INTEGER"},
        {"name": "discount_pct", "type": "NUMERIC"},
    ]}}
    profiles = profile_financial_values(schema, engine, force_refresh=True)
    fields = discover_financial_fields(schema, value_profiles=profiles)
    revenue = fields["revenue"]["selected"]
    assert revenue["discount_treatment"] == "deduct"
    assert revenue["discount_adjustment"] == {
        "table": "main.transactions", "column": "discount_pct", "kind": "rate", "divisor": 100,
    }
    sql = build_financial_sql(schema, {"revenue": revenue}, "revenue")
    assert "discount_pct" in sql and "100.0" in sql
    engine.dispose()


def test_no_special_sales_data_table_preference():
    schema = {
        "public.sales_data": {"columns": [{"name": "total_amount", "type": "NUMERIC"}]},
        "public.order_items": {"columns": [{"name": "total_amount", "type": "NUMERIC"}]},
    }
    fields = discover_financial_fields(schema)
    assert fields["revenue"]["needs_confirmation"] is True
    assert fields["revenue"]["selected"] is None


def test_independent_python_verification_matches_database_values_and_detects_mismatch():
    engine = create_engine("sqlite+pysqlite:///:memory:")
    with engine.begin() as connection:
        connection.execute(text("""
            CREATE TABLE transactions (
                net_amount NUMERIC, direct_cost NUMERIC,
                direct_expense NUMERIC, recorded_at DATE
            )
        """))
        connection.execute(text("""
            INSERT INTO transactions VALUES
            (90, 40, 10, '2025-01-10'),
            (180, 70, 20, '2025-02-10')
        """))
    schema = {"main.transactions": {"columns": [
        {"name": "net_amount", "type": "NUMERIC"},
        {"name": "direct_cost", "type": "NUMERIC"},
        {"name": "direct_expense", "type": "NUMERIC"},
        {"name": "recorded_at", "type": "DATE"},
    ]}}
    measures = {
        "revenue": {"table": "main.transactions", "column": "net_amount", "discount_treatment": "already_included"},
        "cogs": {"table": "main.transactions", "column": "direct_cost"},
        "operating_expenses": {"table": "main.transactions", "column": "direct_expense"},
    }
    row = {
        "total_revenue": Decimal("270"), "average_revenue": Decimal("135"),
        "minimum_revenue": Decimal("90"), "maximum_revenue": Decimal("180"),
        "revenue_source_rows": 2,
        "total_cogs": Decimal("110"), "average_cogs": Decimal("55"),
        "minimum_cogs": Decimal("40"), "maximum_cogs": Decimal("70"),
        "cogs_source_rows": 2,
        "total_operating_expenses": Decimal("30"), "average_operating_expenses": Decimal("15"),
        "minimum_operating_expenses": Decimal("10"), "maximum_operating_expenses": Decimal("20"),
        "operating_expenses_source_rows": 2,
        "gross_profit": Decimal("160"), "net_profit": Decimal("130"),
    }
    result = verify_financial_source_totals(engine, schema, measures, [row])
    assert result["status"] == "verified"
    incorrect = dict(row, total_revenue=Decimal("271"))
    result = verify_financial_source_totals(engine, schema, measures, [incorrect])
    assert result["status"] == "failed"
    engine.dispose()


def test_date_filter_is_applied_during_independent_verification():
    engine = create_engine("sqlite+pysqlite:///:memory:")
    with engine.begin() as connection:
        connection.execute(text("CREATE TABLE transactions (net_amount NUMERIC, recorded_at DATE)"))
        connection.execute(text("INSERT INTO transactions VALUES (90, '2025-01-10'), (180, '2025-02-10')"))
    schema = {"main.transactions": {"columns": [
        {"name": "net_amount", "type": "NUMERIC"},
        {"name": "recorded_at", "type": "DATE"},
    ]}}
    measures = {"revenue": {"table": "main.transactions", "column": "net_amount"}}
    result = verify_financial_source_totals(
        engine, schema, measures,
        [{"total_revenue": Decimal("90"), "average_revenue": Decimal("90"),
          "minimum_revenue": Decimal("90"), "maximum_revenue": Decimal("90"),
          "revenue_source_rows": 1}],
        date_range={"start": "2025-01-01", "end": "2025-02-01"},
    )
    assert result["status"] == "verified"
    assert result["source_rows_scanned"] == 1
    engine.dispose()


def test_rank_by_gross_profit_and_return_top_bottom_statistics():
    schema = {
        "public.order_items": {"columns": [
            {"name": "product_id", "type": "INTEGER"},
            {"name": "line_total", "type": "NUMERIC"},
            {"name": "line_cost", "type": "NUMERIC"},
        ], "foreign_keys": [
            {"columns": ["product_id"], "references": "public.products", "referred_columns": ["product_id"]}
        ]},
        "public.products": {"columns": [
            {"name": "product_id", "type": "INTEGER"},
            {"name": "product_name", "type": "TEXT"},
        ]},
    }
    plan = __import__("analytics_tools.semantic_finance", fromlist=["plan_financial_query"]).plan_financial_query(
        "top 10 products by gross profit", schema
    )
    assert plan["financial_ranking"] is True
    assert "ORDER BY \"gross_profit\" DESC" in plan["sql"]
    assert all(name in plan["sql"] for name in ("average_revenue", "minimum_revenue", "maximum_revenue", "average_cogs", "minimum_cogs", "maximum_cogs"))


def test_growth_verification_recomputes_period_percentages():
    from datetime import datetime
    engine = create_engine("sqlite+pysqlite:///:memory:")
    with engine.begin() as connection:
        connection.execute(text("CREATE TABLE transactions (net_amount NUMERIC, recorded_at DATE)"))
        connection.execute(text("INSERT INTO transactions VALUES (100, '2025-01-10'), (150, '2025-02-10')"))
    schema = {"main.transactions": {"columns": [
        {"name": "net_amount", "type": "NUMERIC"},
        {"name": "recorded_at", "type": "DATE"},
    ]}}
    result = verify_financial_source_totals(
        engine, schema, {"revenue": {"table": "main.transactions", "column": "net_amount"}},
        [
            {"period_start": datetime(2025, 1, 1), "revenue": Decimal("100"),
             "average_revenue": Decimal("100"), "minimum_revenue": Decimal("100"),
             "maximum_revenue": Decimal("100"), "revenue_source_rows": 1,
             "revenue_growth_pct": None},
            {"period_start": datetime(2025, 2, 1), "revenue": Decimal("150"),
             "average_revenue": Decimal("150"), "minimum_revenue": Decimal("150"),
             "maximum_revenue": Decimal("150"), "revenue_source_rows": 1,
             "revenue_growth_pct": Decimal("50")},
        ],
        period="monthly",
    )
    assert result["status"] == "verified", result
    engine.dispose()


def test_total_expenses_requests_both_cogs_and_operating_expenses():
    from analytics_tools.semantic_finance import plan_financial_query
    schema = {
        "public.order_items": {"columns": [
            {"name": "line_total", "type": "NUMERIC"},
            {"name": "line_cost", "type": "NUMERIC"},
            {"name": "recorded_at", "type": "DATE"},
        ]},
        "public.expense_records": {"columns": [
            {"name": "expense_amount", "type": "NUMERIC"},
            {"name": "expense_date", "type": "DATE"},
        ]},
    }
    plan = plan_financial_query("What are the total expenses?", schema)
    assert "sql" in plan
    assert set(plan["financial_measures"]) == {"cogs", "operating_expenses"}
    assert plan["financial_metric"] == "total_expenses"
    assert "AS total_expenses" in plan["sql"]


def test_observed_completed_status_filter_is_used_by_sql_and_python_verifier():
    from analytics_tools.semantic_finance import plan_financial_query
    engine = create_engine("sqlite+pysqlite:///:memory:")
    with engine.begin() as connection:
        connection.execute(text("CREATE TABLE orders (order_id INTEGER, status TEXT)"))
        connection.execute(text("""
            CREATE TABLE order_items (
                order_id INTEGER, line_total NUMERIC, line_cost NUMERIC, recorded_at DATE
            )
        """))
        connection.execute(text("INSERT INTO orders VALUES (1, 'Completed'), (2, 'Processing')"))
        connection.execute(text("""
            INSERT INTO order_items VALUES
            (1, 100, 60, '2025-01-01'),
            (1, 200, 120, '2025-01-02'),
            (2, 500, 250, '2025-01-03')
        """))
    schema = {
        "main.orders": {"columns": [
            {"name": "order_id", "type": "INTEGER"},
            {"name": "status", "type": "TEXT"},
        ], "foreign_keys": []},
        "main.order_items": {"columns": [
            {"name": "order_id", "type": "INTEGER"},
            {"name": "line_total", "type": "NUMERIC"},
            {"name": "line_cost", "type": "NUMERIC"},
            {"name": "recorded_at", "type": "DATE"},
        ], "foreign_keys": [
            {"columns": ["order_id"], "references": "main.orders", "referred_columns": ["order_id"]}
        ]},
    }
    profiles = profile_financial_values(schema, engine, force_refresh=True)
    plan = plan_financial_query("gross profit", schema, value_profiles=profiles)
    measures = plan["financial_measures"]
    assert measures["revenue"]["row_filters"][0]["values"] == ["Completed"]
    assert measures["revenue"]["row_filters"][0]["table"] == "main.orders"
    sql = plan["sql"].replace("NULL::numeric", "NULL")
    with engine.connect() as connection:
        row = dict(connection.execute(text(sql)).mappings().one())
    assert row["revenue"] == Decimal("300")
    assert row["cogs"] == Decimal("180")
    assert row["gross_profit"] == Decimal("120")
    verified = verify_financial_source_totals(engine, schema, measures, [row])
    assert verified["status"] == "verified"
    engine.dispose()


def test_approved_expense_status_is_discovered_from_observed_values():
    engine = create_engine("sqlite+pysqlite:///:memory:")
    with engine.begin() as connection:
        connection.execute(text("CREATE TABLE expense_records (amount NUMERIC, approval_status TEXT)"))
        connection.execute(text("""
            INSERT INTO expense_records VALUES
            (100, 'Approved'), (200, 'Pending'), (300, 'Rejected')
        """))
    schema = {"main.expense_records": {"columns": [
        {"name": "amount", "type": "NUMERIC"},
        {"name": "approval_status", "type": "TEXT"},
    ], "foreign_keys": []}}
    profiles = profile_financial_values(schema, engine, force_refresh=True)
    fields = discover_financial_fields(schema, value_profiles=profiles)
    measure = fields["operating_expenses"]["selected"]
    assert measure["row_filters"][0]["column"] == "approval_status"
    assert measure["row_filters"][0]["values"] == ["Approved"]
    sql = build_financial_sql(schema, {"operating_expenses": measure}, "operating_expenses")
    assert "approval_status" in sql and "Approved" in sql
    engine.dispose()


def test_built_in_financial_question_receives_persisted_date_range():
    from analytics_tools.semantic_finance import plan_financial_query
    schema = {"public.transactions": {"columns": [
        {"name": "net_revenue", "type": "NUMERIC"},
        {"name": "direct_cost", "type": "NUMERIC"},
        {"name": "recorded_at", "type": "DATE"},
    ], "foreign_keys": []}}
    confirmed = {
        "revenue": "public.transactions.net_revenue",
        "cogs": "public.transactions.direct_cost",
    }
    plan = plan_financial_query(
        "gross profit", schema, confirmed=confirmed,
        date_range={"start": "2025-01-01", "end": "2026-01-01"},
    )
    assert "sql" in plan
    assert "2025-01-01" in plan["sql"] and "2026-01-01" in plan["sql"]


def test_financial_date_and_status_filters_follow_verified_order_relationship():
    """A line-item measure must inherit date/status filters from its Orders parent."""
    engine = create_engine("sqlite+pysqlite:///:memory:")
    with engine.begin() as connection:
        connection.execute(text("CREATE TABLE orders (order_id INTEGER, order_date DATE, status TEXT)"))
        connection.execute(text("CREATE TABLE order_items (order_id INTEGER, line_total NUMERIC, line_cost NUMERIC, discount_pct NUMERIC)"))
        connection.execute(text("""
            INSERT INTO orders VALUES
            (1, '2025-01-10', 'Completed'),
            (2, '2025-02-10', 'Processing'),
            (3, '2026-01-10', 'Completed')
        """))
        connection.execute(text("""
            INSERT INTO order_items VALUES
            (1, 90, 40, 10), (2, 200, 100, 0), (3, 300, 150, 0)
        """))
    schema = {
        "main.orders": {"columns": [
            {"name": "order_id", "type": "INTEGER"},
            {"name": "order_date", "type": "DATE"},
            {"name": "status", "type": "TEXT"},
        ]},
        "main.order_items": {"columns": [
            {"name": "order_id", "type": "INTEGER"},
            {"name": "line_total", "type": "NUMERIC"},
            {"name": "line_cost", "type": "NUMERIC"},
            {"name": "discount_pct", "type": "NUMERIC"},
        ], "foreign_keys": [{
            "columns": ["order_id"], "references": "main.orders", "referred_columns": ["order_id"]
        }]},
    }
    profiles = profile_financial_values(schema, engine, force_refresh=True)
    plan = __import__("analytics_tools.semantic_finance", fromlist=["plan_financial_query"]).plan_financial_query(
        "gross profit", schema,
        confirmed={"revenue": "main.order_items.line_total", "cogs": "main.order_items.line_cost",
                   "discount_treatment": "already included"},
        value_profiles=profiles,
        date_range={"start": "2025-01-01", "end": "2026-01-01"},
    )
    assert "sql" in plan
    assert '"main"."orders"."order_date"' in plan["sql"]
    assert "'Completed'" in plan["sql"]
    sqlite_sql = plan["sql"].replace("NULL::numeric", "NULL")
    with engine.connect() as connection:
        result = connection.execute(text(sqlite_sql)).mappings().one()
    assert float(result["revenue"]) == 90.0
    assert float(result["cogs"]) == 40.0
    assert float(result["gross_profit"]) == 50.0
    verified = verify_financial_source_totals(
        engine, schema, plan["financial_measures"], [result],
        date_range={"start": "2025-01-01", "end": "2026-01-01"},
    )
    assert verified["status"] == "verified"
    engine.dispose()


def test_rare_completed_status_is_discovered_beyond_numeric_sample():
    engine = create_engine("sqlite+pysqlite:///:memory:")
    with engine.begin() as connection:
        connection.execute(text("CREATE TABLE orders (status TEXT)"))
        connection.execute(text("CREATE TABLE order_items (line_total NUMERIC, line_cost NUMERIC)"))
        connection.execute(text("INSERT INTO orders(status) VALUES " + ",".join("('Processing')" for _ in range(30)) + ",('Completed')"))
    schema = {
        "main.orders": {"columns": [{"name": "status", "type": "TEXT"}]},
        "main.order_items": {"columns": [
            {"name": "line_total", "type": "NUMERIC"},
            {"name": "line_cost", "type": "NUMERIC"},
        ], "foreign_keys": [{
            "columns": ["order_id"], "references": "main.orders", "referred_columns": ["order_id"]
        }]},
    }
    profiles = profile_financial_values(schema, engine, sample_size=25, force_refresh=True)
    assert "Completed" in profiles["main.orders"]["status"]["distinct_values"]
    assert profiles["main.orders"]["status"]["distinct_values_complete"] is True
    engine.dispose()
