from agents.validation_agent import SQLValidationAgent
from analytics_tools import business_advice
from analytics_tools.semantic_finance import plan_financial_query


def _table(columns, links=()):
    return {"columns": [{"name": n, "type": t} for n, t in columns],
            "foreign_keys": [{"columns": [c], "references": r, "referred_columns": [c]} for c, r in links]}


SCHEMA = {
    "public.customers": _table([("customer_id", "INTEGER")]),
    "public.employees": _table([("employee_id", "INTEGER")]),
    "public.products": _table([("product_id", "INTEGER"), ("product_name", "TEXT"), ("cost_price", "NUMERIC")]),
    "public.orders": _table([("order_id", "INTEGER"), ("order_date", "DATE"), ("customer_id", "INTEGER"),
                             ("employee_id", "INTEGER")],
                            [("customer_id", "public.customers"), ("employee_id", "public.employees")]),
    "public.order_items": _table([("order_id", "INTEGER"), ("product_id", "INTEGER"), ("quantity", "INTEGER"),
                                  ("line_total", "NUMERIC")],
                                 [("order_id", "public.orders"), ("product_id", "public.products")]),
    "public.expenses": _table([("expense_date", "DATE"), ("amount", "NUMERIC")]),
}


def _sql(question):
    sql = plan_financial_query(question, SCHEMA)["sql"]
    SQLValidationAgent().run(sql, schema=SCHEMA)  # the app's own guard must accept it
    return sql


def test_business_questions_produce_valid_sql():
    assert "cost_price" in _sql("overall business performance: total revenue, expenses and net profit")
    assert "gross_margin_pct" in _sql("top 10 most profitable products with sales and margins")
    assert "operating_expenses" in _sql("Compare monthly revenue and expenses")
    assert "contributor_type" in _sql("Which customers and employees contribute the most to revenue?")


def test_recommendation_questions_are_recognised():
    assert business_advice.requested("Provide five recommendations to increase profitability")
    assert not business_advice.requested("show total revenue")
