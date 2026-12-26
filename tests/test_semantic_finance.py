import pytest
from analytics_tools.semantic_finance import (
    discover_financial_fields, financial_metric_gaps, build_period_financial_sql,
    build_financial_sql, build_financial_overview_sql,
)

def schema_a():
    return {
        "public.order_lines": {"columns": [
            {"name":"line_total","type":"NUMERIC"},
            {"name":"unit_cost","type":"NUMERIC"},
            {"name":"units_sold","type":"INTEGER"},
            {"name":"ordered_on","type":"TIMESTAMP"},
        ]},
        "public.overheads": {"columns":[
            {"name":"monthly_overhead","type":"NUMERIC"},
        ]},
    }

def schema_b():
    return {
        "public.invoices": {"columns":[
            {"name":"gross_sales","type":"DECIMAL"},
            {"name":"direct_cost","type":"DECIMAL"},
            {"name":"invoice_date","type":"DATE"},
            {"name":"vat","type":"NUMERIC"},
            {"name":"accounts_receivable","type":"NUMERIC"},
        ]},
        "public.admin_costs": {"columns":[
            {"name":"opex","type":"NUMERIC"},
        ]},
    }

@pytest.mark.parametrize("schema, revenue, cogs, date", [
    (schema_a(), "line_total", "unit_cost", "ordered_on"),
    (schema_b(), "gross_sales", "direct_cost", "invoice_date"),
])
def test_different_schema_semantics(schema, revenue, cogs, date):
    fields = discover_financial_fields(schema)
    assert fields["revenue"]["selected"]["column"] == revenue
    assert fields["cogs"]["selected"]["column"] == cogs
    assert fields["date"]["selected"]["column"] == date

def test_ambiguous_schema_requires_confirmation():
    schema = {"public.sales": {"columns":[
        {"name":"gross_sales","type":"NUMERIC"},
        {"name":"net_sales","type":"NUMERIC"},
    ]}}
    fields = discover_financial_fields(schema)
    assert fields["revenue"]["needs_confirmation"]
    assert fields["revenue"]["selected"] is None

def test_missing_metric_inputs_are_explicit():
    gaps = financial_metric_gaps(discover_financial_fields({"public.x":{"columns":[]}}))
    assert gaps["gross_profit"] == ["revenue", "cogs"]
    assert gaps["net_profit"] == ["revenue", "cogs", "operating_expenses"]

@pytest.mark.parametrize("period, trunc", [
    ("monthly", "month"), ("quarterly", "quarter"), ("yearly", "year")
])
def test_period_sql_aggregates_and_separates_profit(period, trunc):
    sql = build_period_financial_sql(
        schema_name="public", table_name="orders", date_column="ordered on",
        revenue_expression='"amount"', cogs_expression='"cost"',
        operating_expense_expression='"overhead"', period=period,
    )
    assert f"date_trunc('{trunc}'" in sql
    assert "gross_profit" in sql and "net_profit" in sql
    assert "gross_margin_pct" in sql and "net_margin_pct" in sql
    assert "GROUP BY 1" in sql and "SUM(" in sql
    assert "COUNT(*) FILTER (WHERE (\"amount\") IS NULL)" in sql
    assert "ELSE NULL::numeric END" in sql
    assert '"ordered on"' in sql

def test_invalid_period_rejected():
    with pytest.raises(ValueError):
        build_period_financial_sql(
            schema_name="public", table_name="x", date_column="d",
            revenue_expression="1", cogs_expression="1",
            operating_expense_expression="1", period="weekly",
        )


def test_financial_sql_groups_by_currency_and_rejects_mixed_currency_coverage():
    schema = {
        "public.sales": {"columns": [
            {"name": "revenue", "type": "NUMERIC"},
            {"name": "cogs", "type": "NUMERIC"},
            {"name": "currency_code", "type": "VARCHAR(3)"},
        ]}
    }
    measures = {
        "revenue": {"table": "public.sales", "column": "revenue"},
        "cogs": {"table": "public.sales", "column": "cogs"},
    }
    sql = build_financial_sql(schema, measures, "gross_profit")
    assert "currency_code" in sql
    assert "GROUP BY 1" in sql
    assert "CASE WHEN COUNT(*) FILTER (WHERE" in sql
    assert "ELSE NULL::numeric END AS v" in sql

    incomplete_schema = {
        "public.sales": {"columns": [
            {"name": "revenue", "type": "NUMERIC"},
            {"name": "currency_code", "type": "VARCHAR(3)"},
        ]},
        "public.expenses": {"columns": [
            {"name": "amount", "type": "NUMERIC"},
        ]},
    }
    incomplete_measures = {
        "revenue": {"table": "public.sales", "column": "revenue"},
        "operating_expenses": {"table": "public.expenses", "column": "amount"},
    }
    with pytest.raises(ValueError, match="cannot safely combine"):
        build_financial_overview_sql(incomplete_schema, incomplete_measures)
