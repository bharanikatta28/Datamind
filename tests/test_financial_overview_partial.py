from analytics_tools.semantic_finance import discover_financial_fields, plan_financial_query

def company_schema():
    return {
        "public.reporting_view": {"columns": [
            {"name": "line_total", "type": "NUMERIC"},
            {"name": "line_cost", "type": "NUMERIC"},
            {"name": "gross_profit", "type": "NUMERIC"},
            {"name": "order_date", "type": "DATE"},
        ]},
        "public.order_items": {"columns": [
            {"name": "line_total", "type": "NUMERIC"},
            {"name": "line_cost", "type": "NUMERIC"},
        ]},
        "public.expenses": {"columns": [
            {"name": "amount", "type": "NUMERIC"},
            {"name": "expense_date", "type": "DATE"},
        ]},
    }

def test_duplicate_reporting_and_line_item_sources_require_confirmation():
    fields = discover_financial_fields(company_schema())
    assert fields["revenue"]["selected"] is None
    assert fields["revenue"]["needs_confirmation"]
    assert fields["cogs"]["selected"] is None
    assert fields["cogs"]["needs_confirmation"]

def test_overview_returns_available_metrics_and_explicit_missing_fields():
    schema = company_schema()
    plan = plan_financial_query(
        "Analyze the overall business performance, including total revenue, expenses, gross profit and net profit.",
        schema,
        confirmed={"revenue": "public.reporting_view.line_total", "cogs": "public.reporting_view.line_cost",
                   "operating_expenses": "public.expenses.amount"},
    )
    assert "sql" in plan
    assert "total_revenue" in plan["sql"] and "total_operating_expenses" in plan["sql"]
    assert "total_expenses" in plan["sql"]
    assert "gross_profit" in plan["sql"] and "net_profit" in plan["sql"]
    assert not plan.get("financial_gaps")

def test_missing_operating_expenses_does_not_block_revenue_and_gross_profit():
    schema = company_schema()
    del schema["public.expenses"]
    plan = plan_financial_query(
        "Analyze the overall business performance, including total revenue, expenses, gross profit and net profit.",
        schema,
        confirmed={"revenue": "public.reporting_view.line_total", "cogs": "public.reporting_view.line_cost"},
    )
    assert "sql" in plan
    assert "total_revenue" in plan["sql"]
    assert "gross_profit" in plan["sql"]
    assert "net_profit" in plan["sql"]
    assert "operating_expenses" in plan["financial_gaps"]
    assert "NULL::numeric" in plan["sql"]


def test_conversation_memory_keeps_more_than_500_rows(tmp_path):
    from database.conversation_memory import SQLiteConversationMemory
    memory = SQLiteConversationMemory(tmp_path / "memory.sqlite3")
    memory.add_turn("thread", "show all records", "", database_backed=True)
    rows = [{"id": index} for index in range(750)]
    memory.save_result("thread", {"rows": rows, "columns": ["id"], "row_count": len(rows)})
    saved = memory.saved_results("thread")[0]
    assert len(saved["rows"]) == 750


def test_single_metric_financial_sql_does_not_turn_null_measures_into_zero():
    from analytics_tools.semantic_finance import build_financial_sql

    schema = company_schema()
    fields = discover_financial_fields(schema)
    measures = {
        "revenue": fields["revenue"]["selected"],
        "cogs": fields["cogs"]["selected"],
    }
    sql = build_financial_sql(schema, measures, "gross_profit")
    assert "COALESCE" not in sql.upper()
    assert "revenue.v - cogs.v AS gross_profit" in sql
