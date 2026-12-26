import pytest
from sqlalchemy import create_engine, text

from analytics_tools import insights

SCHEMA = {"sales": {"primary_keys": ["id"], "columns": [
    {"name": "id", "type": "INTEGER"}, {"name": "sold_on", "type": "DATE"},
    {"name": "amount", "type": "NUMERIC"}]}}


def test_quality_forecast_and_report():
    engine = create_engine("sqlite://")
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE sales (id INTEGER, sold_on DATE, amount NUMERIC)"))
        for i in range(1, 7):
            conn.execute(text(f"INSERT INTO sales VALUES ({i}, '2025-0{i}-01', {i * 100})"))
        conn.execute(text("INSERT INTO sales VALUES (7, '2025-06-01', 600), (8, NULL, -5)"))
    quality = insights.quality_report(engine, SCHEMA, "sales")
    assert quality["duplicate_rows"] == 1
    assert quality["missing_values"] == {"sold_on": 1}
    assert quality["negative_values"] == {"amount": 1}
    history = insights.monthly_totals(engine, SCHEMA, "sales", "sold_on", "amount")
    assert len(history) == 6 and history[-1] == ("2025-06", 1200.0)
    predicted = insights.forecast(history)
    assert predicted[0][0] == "2025-07"
    assert insights.excel_report(history, predicted, quality)[:2] == b"PK"


def test_rejects_unknown_table_and_thin_data():
    with pytest.raises(ValueError):
        insights.quality_report(None, SCHEMA, "secrets")
    with pytest.raises(ValueError):
        insights.forecast([("2025-01", 1.0)])


def test_sales_and_finance():
    engine = create_engine("sqlite://")
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE s (product TEXT, revenue NUMERIC, cost NUMERIC)"))
        conn.execute(text("INSERT INTO s VALUES ('pen', 100, 60), ('book', 300, 100), ('pen', 100, 40)"))
    schema = {"s": {"columns": [{"name": n, "type": "TEXT"} for n in ("product", "revenue", "cost")]}}
    sales = insights.sales_summary(engine, schema, "s", "revenue", "product")
    assert sales["total_sales"] == 500 and sales["best"][0] == ("book", 300.0)
    money = insights.finance_summary(engine, schema, "s", "revenue", "cost")
    assert money["gross_profit"] == 300 and money["gross_margin_percent"] == 60
    assert "net_profit" not in money


def test_chat_matching():
    from analytics_tools import chat
    schema = {"public.sales": {"columns": [{"name": "product", "type": "TEXT"},
              {"name": "total_amount", "type": "NUMERIC"}, {"name": "sold_on", "type": "DATE"}]}}
    assert chat.match("Show sales by product", schema)[0] == "sales"
    assert chat.match("Predict next month's revenue", schema)[0] == "forecast"
    assert chat.match("Check data quality of sales", schema)[0] == "quality"
    assert chat.match("Show sales by product last month", schema) is None
    assert chat.match("Delete sales by product", schema) is None


def test_inactive_and_low_stock():
    from analytics_tools import chat
    engine = create_engine("sqlite://")
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE orders (customer_id INTEGER, ordered_on DATE, total_amount NUMERIC)"))
        conn.execute(text("INSERT INTO orders VALUES (1, '2020-01-01', 5), (2, DATE('now'), 5)"))
        conn.execute(text("CREATE TABLE items (name TEXT, stock INTEGER, reorder_level INTEGER)"))
        conn.execute(text("INSERT INTO items VALUES ('pen', 2, 5), ('book', 9, 5)"))
    def cols(*pairs):
        return {"columns": [{"name": n, "type": t} for n, t in pairs]}
    schema = {"orders": cols(("customer_id", "INTEGER"), ("ordered_on", "DATE"), ("total_amount", "NUMERIC")),
              "items": cols(("name", "TEXT"), ("stock", "INTEGER"), ("reorder_level", "INTEGER"))}
    assert chat.answer(engine, schema, chat.match("Show inactive customers", schema)).startswith("1 customers")
    assert "pen: 2" in chat.answer(engine, schema, chat.match("Show low stock products", schema))


def test_excel_report_has_summary_sheet_named_after_the_column():
    import io
    from openpyxl import load_workbook
    history = [(f"2025-{m:02d}", 100.0 + m) for m in range(1, 13)]
    quality = {"rows": 10, "duplicate_rows": 0, "missing_values": {"a": 1}, "negative_values": {}, "issues": []}
    book = load_workbook(io.BytesIO(insights.excel_report(history, [("2026-01", 120.0)], quality, "sales.amount")))
    assert book.sheetnames[0] == "Summary"
    assert "sales.amount rose" in book["Summary"]["A2"].value


def test_finance_summary_does_not_turn_missing_values_into_zero_or_fake_profit():
    engine = create_engine("sqlite://")
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE ledger (revenue NUMERIC, cogs NUMERIC, operating_expenses NUMERIC)"))
        conn.execute(text("INSERT INTO ledger VALUES (100, 60, 10), (500, NULL, 20)"))
    schema = {"ledger": {"columns": [
        {"name": "revenue", "type": "NUMERIC"},
        {"name": "cogs", "type": "NUMERIC"},
        {"name": "operating_expenses", "type": "NUMERIC"},
    ]}}
    result = insights.finance_summary(
        engine, schema, "ledger", "revenue", "cogs", "operating_expenses"
    )
    assert result["revenue"] == 300.0
    assert result["cost_of_goods"] is None
    assert "gross_profit" not in result
    assert "net_profit" not in result
    assert result["missing_values"]["cost_of_goods"] == 1
    assert result["source_rows"] == 2


def test_finance_summary_net_profit_uses_revenue_minus_cogs_minus_opex():
    engine = create_engine("sqlite://")
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE ledger (revenue NUMERIC, cogs NUMERIC, operating_expenses NUMERIC)"))
        conn.execute(text("INSERT INTO ledger VALUES (1000, 400, 100), (500, 200, 50)"))
    schema = {"ledger": {"columns": [
        {"name": "revenue", "type": "NUMERIC"},
        {"name": "cogs", "type": "NUMERIC"},
        {"name": "operating_expenses", "type": "NUMERIC"},
    ]}}
    result = insights.finance_summary(
        engine, schema, "ledger", "revenue", "cogs", "operating_expenses"
    )
    assert result["gross_profit"] == 900.0
    assert result["net_profit"] == 750.0
