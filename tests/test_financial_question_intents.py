"""Regression coverage for natural-language finance questions on relational schemas."""
import pytest

from analytics_tools.semantic_finance import (
    discover_financial_fields,
    plan_financial_query,
    sql_violations,
)


def _columns(*items):
    return [{"name": name, "type": kind} for name, kind in items]


def _plan(question, schema):
    # The sample workbook validation establishes that line_total is already net
    # of discount_pct; emulate that persisted confirmation for schema-only tests.
    return plan_financial_query(question, schema, confirmed={"discount_treatment": "already included"})


@pytest.fixture
def relational_sales_schema():
    return {
        "public.customers": {
            "columns": _columns(("customer_id", "INTEGER"), ("customer_name", "TEXT")),
            "primary_keys": ["customer_id"],
        },
        "public.products": {
            "columns": _columns(("product_id", "INTEGER"), ("product_name", "TEXT")),
            "primary_keys": ["product_id"],
        },
        "public.departments": {
            "columns": _columns(("department_id", "INTEGER"), ("department_name", "TEXT")),
            "primary_keys": ["department_id"],
        },
        "public.employees": {
            "columns": _columns(("employee_id", "INTEGER"), ("first_name", "TEXT"),
                                 ("last_name", "TEXT"), ("department_id", "INTEGER")),
            "primary_keys": ["employee_id"],
            "foreign_keys": [{"columns": ["department_id"], "references": "public.departments",
                              "referred_columns": ["department_id"]}],
        },
        "public.orders": {
            "columns": _columns(("order_id", "INTEGER"), ("customer_id", "INTEGER"),
                                 ("employee_id", "INTEGER"), ("order_date", "DATE"), ("status", "TEXT")),
            "primary_keys": ["order_id"],
            "foreign_keys": [
                {"columns": ["customer_id"], "references": "public.customers", "referred_columns": ["customer_id"]},
                {"columns": ["employee_id"], "references": "public.employees", "referred_columns": ["employee_id"]},
            ],
        },
        "public.order_items": {
            "columns": _columns(("order_item_id", "INTEGER"), ("order_id", "INTEGER"),
                                 ("product_id", "INTEGER"), ("quantity", "INTEGER"),
                                 ("unit_price", "NUMERIC"), ("discount_pct", "NUMERIC"),
                                 ("line_total", "NUMERIC"), ("line_cost", "NUMERIC")),
            "primary_keys": ["order_item_id"],
            "foreign_keys": [
                {"columns": ["order_id"], "references": "public.orders", "referred_columns": ["order_id"]},
                {"columns": ["product_id"], "references": "public.products", "referred_columns": ["product_id"]},
            ],
        },
        "public.expenses": {
            "columns": _columns(("expense_id", "INTEGER"), ("department_id", "INTEGER"),
                                 ("amount", "NUMERIC"), ("approval_status", "TEXT"), ("expense_date", "DATE")),
            "primary_keys": ["expense_id"],
            "foreign_keys": [{"columns": ["department_id"], "references": "public.departments",
                              "referred_columns": ["department_id"]}],
        },
    }


def test_product_revenue_ranking_keeps_profit_as_display_metric(relational_sales_schema):
    question = (
        "Which are the top 5 best-selling products based on revenue, and which 5 products "
        "generate the lowest revenue? Include their quantities sold and profit."
    )
    plan = _plan(question, relational_sales_schema)
    assert "sql" in plan, plan
    sql = plan["sql"].lower()
    assert "'top' as ranking_group" in sql
    assert "'bottom' as ranking_group" in sql
    assert "quantity_sold" in sql
    assert "gross_profit" in sql
    assert "order_items" in sql


def test_employee_ranking_includes_department_orders_and_profit(relational_sales_schema):
    question = (
        "Who are the top 5 employees based on total sales revenue? Show their department, "
        "number of orders handled, total revenue, and profit generated."
    )
    plan = _plan(question, relational_sales_schema)
    assert "sql" in plan, plan
    sql = plan["sql"].lower()
    assert "orders_handled" in sql
    assert "department" in sql
    assert "employee_name" in sql
    assert "gross_profit" in sql
    assert "order_items" in sql


def test_monthly_financial_analysis_includes_growth_and_margin(relational_sales_schema):
    question = (
        "Analyze monthly sales performance. Show monthly revenue, profit, and profit margin. "
        "Identify the best-performing and worst-performing months, and calculate the revenue growth percentage."
    )
    plan = _plan(question, relational_sales_schema)
    assert "sql" in plan, plan
    sql = plan["sql"].lower()
    assert plan.get("financial_time_series") is True
    assert "date_trunc('month'" in sql
    assert "gross_profit" in sql
    assert "gross_margin_pct" in sql
    assert "revenue_growth_pct" in sql


def test_business_summary_has_department_expenses_and_net_profit(relational_sales_schema):
    question = (
        "Calculate the total sales revenue after discounts, total expenses, and net business profit. "
        "Break down expenses by department and identify which department has the highest expenses."
    )
    plan = _plan(question, relational_sales_schema)
    assert "sql" in plan, plan
    sql = plan["sql"].lower()
    assert "financial_overview" in plan
    assert "net_profit" in sql
    assert "department_expenses" in sql
    assert "result_type" in sql


def test_customer_purchase_orders_can_be_revenue_but_supplier_purchase_orders_cannot():
    customer_schema = {
        "public.customers": {"columns": _columns(("customer_id", "INTEGER")), "primary_keys": ["customer_id"]},
        "public.purchase_orders": {
            "columns": _columns(("purchase_order_id", "INTEGER"), ("customer_id", "INTEGER"),
                                 ("total_amount", "NUMERIC"), ("order_date", "DATE")),
            "primary_keys": ["purchase_order_id"],
            "foreign_keys": [{"columns": ["customer_id"], "references": "public.customers",
                              "referred_columns": ["customer_id"]}],
        },
    }
    fields = discover_financial_fields(customer_schema)
    assert fields["revenue"]["selected"]["table"] == "public.purchase_orders"
    # A referenced customers table may expose only a generic primary-key column.
    # The FK target table name itself is enough customer evidence.
    id_only_customer_schema = {
        "public.customers": {"columns": _columns(("id", "INTEGER")), "primary_keys": ["id"]},
        "public.purchases": {
            "columns": _columns(("id", "INTEGER"), ("customer_id", "INTEGER"),
                                 ("product_id", "INTEGER"), ("quantity", "INTEGER"),
                                 ("line_total", "NUMERIC")),
            "primary_keys": ["id"],
            "foreign_keys": [{"columns": ["customer_id"], "references": "public.customers",
                              "referred_columns": ["id"]}],
        },
    }
    assert discover_financial_fields(id_only_customer_schema)["revenue"]["selected"]["table"] == "public.purchases"
    sql = "SELECT SUM(total_amount) AS total_revenue FROM public.purchase_orders"
    assert not sql_violations(sql, "total revenue", schema=customer_schema)

    supplier_schema = {
        "public.suppliers": {"columns": _columns(("supplier_id", "INTEGER")), "primary_keys": ["supplier_id"]},
        "public.purchase_orders": {
            "columns": _columns(("purchase_order_id", "INTEGER"), ("supplier_id", "INTEGER"),
                                 ("total_amount", "NUMERIC"), ("order_date", "DATE")),
            "primary_keys": ["purchase_order_id"],
            "foreign_keys": [{"columns": ["supplier_id"], "references": "public.suppliers",
                              "referred_columns": ["supplier_id"]}],
        },
    }
    assert discover_financial_fields(supplier_schema)["revenue"]["candidates"] == []
    assert "going out" in sql_violations(sql, "total revenue", schema=supplier_schema)
