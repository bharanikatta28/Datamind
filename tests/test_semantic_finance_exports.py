"""Regression tests for the public API imported by orchestration.workflow."""

from analytics_tools.semantic_finance import plan_financial_query, sql_violations


def test_workflow_financial_helpers_are_exported():
    assert callable(plan_financial_query)
    assert callable(sql_violations)


def test_financial_planner_still_requests_confirmation_for_ambiguous_revenue():
    schema = {
        "public.sales": {
            "columns": [
                {"name": "gross_sales", "type": "NUMERIC"},
                {"name": "net_sales", "type": "NUMERIC"},
            ]
        }
    }
    plan = plan_financial_query("total revenue", schema)
    assert plan["options"] == [
        "public.sales.gross_sales",
        "public.sales.net_sales",
    ]
