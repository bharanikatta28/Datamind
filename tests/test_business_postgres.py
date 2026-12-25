"""Business questions through the whole LangGraph workflow and HTTP API, on real PostgreSQL.

Gemini/Groq are replaced by scripted stand-ins, so these tests check everything
around the model, not the model's own SQL writing. They run only when
DATAMIND_TEST_PG_URL is set, and create and drop the schema dm_biz_test."""
import io
import os
from datetime import date
from pathlib import Path

import pytest

URL = os.getenv("DATAMIND_TEST_PG_URL", "")
pytestmark = pytest.mark.skipif(not URL, reason="DATAMIND_TEST_PG_URL is not set")

os.environ.setdefault("DATABASE_URL", URL or "postgresql+psycopg://test:test@localhost/test")
os.environ.setdefault("GEMINI_API_KEY", "test-key")

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect

import web
from agents.query_agent import QueryIntent
from agents.sql_agent import SQLResponse
from database import audit, executor, schema_discovery
from orchestration import workflow as w

S = "dm_biz_test"
TABLES = ["departments", "products", "orders", "order_items", "refunds", "expenses"]


@pytest.fixture(scope="module")
def engine():
    engine = create_engine(URL)
    if inspect(engine).has_schema(S):
        pytest.fail(f"{S} already exists. Use a disposable test database.")
    raw = engine.raw_connection()
    try:
        raw.cursor().execute((Path(__file__).with_name("business_seed.sql")).read_text())
        raw.commit()
    finally:
        raw.close()
    yield engine
    with engine.begin() as conn:
        conn.exec_driver_sql(f"DROP SCHEMA {S} CASCADE")
    engine.dispose()


class Script:
    """A fake structured model: returns the queued answers and keeps the prompts."""

    def __init__(self, *answers):
        self.answers, self.prompts = list(answers), []

    def invoke(self, prompt):
        self.prompts.append(str(prompt))
        return self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]


def intent(**extra):
    return QueryIntent(intent="data", action="read", operation="read", **extra)


@pytest.fixture
def app(engine, monkeypatch):
    for module, name in ((executor, "read_only_engine"), (w, "read_only_engine"), (schema_discovery, "engine")):
        monkeypatch.setattr(module, name, engine)
    monkeypatch.setenv("DATAMIND_ALLOWED_TABLES", ",".join(f"{S}.{t}" for t in TABLES))
    monkeypatch.setenv("DATAMIND_CONFIRM_READS", "false")
    monkeypatch.delenv("DATAMIND_ALLOW_AI_ANALYSIS", raising=False)
    monkeypatch.setattr(w.query_agent, "model", Script(intent()))
    monkeypatch.setattr(w.sql_agent, "model", Script(SQLResponse(sql="", explanation="")))
    monkeypatch.setattr(w.schema_agent, "run", lambda **kwargs: dict(schema_discovery.discover_schema()))
    schema_discovery.invalidate_schema_cache()
    web.workflow = w.build_workflow()
    yield TestClient(web.app)
    schema_discovery.invalidate_schema_cache()


def ask(client, question, thread=None, **extra):
    response = client.post("/chat", json={"question": question, "thread_id": thread, **extra})
    assert response.status_code == 200, response.text
    return response.json()


def use_sql(monkeypatch, *queries):
    script = Script(*[SQLResponse(sql=q, explanation="test") for q in queries])
    monkeypatch.setattr(w.sql_agent, "model", script)
    return script


def numbers(row):
    return {k: float(v) for k, v in row.items() if k != "period_start"}


def test_schema_discovery_finds_keys_types_and_enum_values(app):
    schema = schema_discovery.discover_schema()
    items = schema[f"{S}.order_items"]
    assert items["primary_keys"] == ["order_item_id"]
    assert {fk["references"] for fk in items["foreign_keys"]} == {f"{S}.orders", f"{S}.products"}
    status = next(c for c in schema[f"{S}.orders"]["columns"] if c["name"] == "status")
    assert status["enum_values"] == ["completed", "cancelled"]
    cost = next(c for c in schema[f"{S}.products"]["columns"] if c["name"] == "unit_cost")
    assert cost["comment"] == "Current purchase cost per unit"


def test_bridge_table_is_added_for_joins(app):
    full = schema_discovery.discover_schema()
    picked = {n: full[n] for n in (f"{S}.orders", f"{S}.departments")}
    joined = schema_discovery.connect_tables(picked, full)
    assert {f"{S}.order_items", f"{S}.products"} <= set(joined)


@pytest.mark.parametrize("question,expected", [
    ("total revenue", {"revenue": 4100, "refunds": 100, "net_revenue": 4000}),
    ("gross profit", {"revenue": 4100, "refunds": 100, "net_revenue": 4000, "cogs": 2300,
                      "gross_profit": 1700}),
    ("net margin", {"revenue": 4100, "refunds": 100, "net_revenue": 4000, "cogs": 2300,
                    "operating_expenses": 600, "net_profit": 1100, "net_margin_pct": 27.5}),
    ("total expenses", {"operating_expenses": 600}),
])
def test_money_figures_match_the_data(app, question, expected):
    result = ask(app, question)
    assert numbers(result["rows"][0]) == expected
    assert result["sql"] and "How this was calculated" in result["answer"]
    assert w.sql_agent.model.prompts == []  # no AI needed for these


def test_money_questions_work_without_the_ai_service(app, monkeypatch):
    class Down:
        def invoke(self, prompt):
            raise RuntimeError("quota exceeded")

    monkeypatch.setattr(w.query_agent, "model", Down())
    monkeypatch.setattr(w.sql_agent, "model", Down())
    assert float(ask(app, "net profit")["rows"][0]["net_profit"]) == 1100


def test_asking_for_names_does_not_dump_the_table(app, monkeypatch):
    use_sql(monkeypatch, f"SELECT product_name FROM {S}.products ORDER BY product_id")
    assert ask(app, "list product names")["columns"] == ["product_name"]


def test_quarterly_profit_compares_periods(app):
    result = ask(app, "gross profit by quarter")
    assert [float(r["gross_profit"]) for r in result["rows"]] == [1300, 400]
    assert "down 900" in result["answer"]


def test_follow_up_can_explain_the_query(app):
    first = ask(app, "total revenue")
    second = ask(app, "explain that query", thread=first["thread_id"])
    assert "plain English" in second["response"] and "order_items" in second["response"]


def test_follow_up_sends_previous_query_but_no_rows(app, monkeypatch):
    script = use_sql(monkeypatch, f"SELECT product_name FROM {S}.products ORDER BY product_id")
    first = ask(app, "list product names")
    ask(app, "no, I meant only the furniture ones", thread=first["thread_id"])
    assert "Query used for the previous answer" in script.prompts[-1]
    assert not any(value in p for p in script.prompts for value in ("Laptop", "Chair"))


def test_bad_sql_is_corrected_and_verified(app, monkeypatch):
    script = use_sql(monkeypatch, f"SELECT missing FROM {S}.products",
                     f"SELECT attributes ->> 'brand' AS brand FROM {S}.products ORDER BY product_id")
    result = ask(app, "brands of products")
    assert [r["brand"] for r in result["rows"]] == ["Acme", "Oak", None]
    assert len(script.prompts) == 2


def test_no_success_is_claimed_when_sql_never_works(app, monkeypatch):
    use_sql(monkeypatch, f"SELECT missing FROM {S}.products")
    result = ask(app, "brands of products")
    assert not result["rows"] and "couldn't build a working query" in result["answer"]


def test_write_statements_from_the_model_never_run(app, monkeypatch):
    use_sql(monkeypatch, f"DELETE FROM {S}.products")
    ask(app, "list product names")
    assert executor.execute_query(f"SELECT count(*) AS n FROM {S}.products")["rows"] == [{"n": 3}]


def test_monthly_chart_uses_dates_on_the_x_axis(app, monkeypatch):
    monkeypatch.setattr(w.query_agent, "model", Script(intent(wants_visualization=True)))
    use_sql(monkeypatch, f"SELECT date_trunc('month', order_date) AS month, count(*) AS orders "
                         f"FROM {S}.orders GROUP BY 1 ORDER BY 1")
    seen = {}
    monkeypatch.setattr(w.visualization_agent, "run", lambda **kw: seen.update(kw) or "")
    ask(app, "chart of orders per month")
    assert (seen["x"], seen["y"], seen["chart_type"]) == ("month", "orders", "line")
    assert list(seen["data"]["month"]) == ["2026-01-01", "2026-02-01", "2026-04-01"]


def test_forecast_needs_enough_history(app):
    assert "No forecast" in ask(app, "forecast revenue")["answer"]


def test_ai_data_sharing_needs_both_switches(app, monkeypatch):
    monkeypatch.setattr(w.ai_share, "analyse", lambda *a: pytest.fail("rows reached the AI"))
    assert "turned off" in ask(app, "analyse the products table")["response"]
    monkeypatch.setenv("DATAMIND_ALLOW_AI_ANALYSIS", "true")
    assert "No rows were sent" in ask(app, "analyse the products table")["response"]
    monkeypatch.setattr(w.ai_share, "analyse", lambda *a: "looks fine")
    assert "looks fine" in ask(app, "analyse the products table", allow_ai_data=True)["response"]
    assert any(e["event"] == "ai_data_shared" for e in audit.recent())


def test_long_results_can_be_paged(app, monkeypatch):
    monkeypatch.setenv("DATAMIND_MAX_RESULT_ROWS", "3")
    use_sql(monkeypatch, f"SELECT order_item_id FROM {S}.order_items ORDER BY order_item_id")
    first = ask(app, "list order item ids")
    assert first["truncated"] and len(first["rows"]) == 3
    page = app.post("/chat/page", json={"thread_id": first["thread_id"], "page": 2}).json()
    assert page["rows"] == [{"order_item_id": 4}] and page["has_more"] is False


@pytest.mark.parametrize("kind", ["csv", "xlsx", "pdf"])
def test_results_can_be_exported(app, kind):
    response = app.post("/insights/export-result", json={
        "format": kind, "columns": ["name", "total"], "rows": [{"name": "=1+1", "total": 5}]})
    assert response.status_code == 200
    if kind == "csv":
        assert "'=1+1,5" in response.content.decode("utf-8-sig")
    elif kind == "xlsx":
        from openpyxl import load_workbook

        assert load_workbook(io.BytesIO(response.content)).active["B2"].value == 5
    else:
        assert response.content.startswith(b"%PDF")


def test_queries_are_audited_without_values(app):
    ask(app, "total revenue")
    entry = next(e for e in audit.recent() if e["event"] == "query")
    assert entry["sql_sha256"] and "4100" not in str(entry)
    assert app.get("/admin/audit").json()["entries"]


def test_nan_and_binary_values_do_not_break_the_reply(app):
    rows = executor.execute_query("SELECT 'NaN'::numeric AS a, '\\x01ff'::bytea AS b")["rows"]
    assert rows == [{"a": "NaN", "b": "\\x01ff"}]


def test_findings_flag_only_real_outliers():
    from analytics_tools.observations import observe

    rows = [{"month": date(2026, m, 1), "sales": v} for m, v in enumerate([100, 103, 98, 101, 99, 900], 1)]
    text = observe(["month", "sales"], rows)
    assert "Unusual" in text and "2026-06-01 (900)" in text
    assert "Unusual" not in observe(["month", "sales"], rows[:5])


def test_percentages_are_never_added_up():
    result = w.analytics_agent.run(
        {"rows": [{"year": 2025, "sales_growth_pct": 10}, {"year": 2026, "sales_growth_pct": 20}]},
        "sales", True)
    assert result["metrics"] == {"rows_analyzed": 2}


def product_count():
    return executor.execute_query(f"SELECT count(*) AS n FROM {S}.products")["rows"][0]["n"]


def test_reads_wait_for_approval(app, monkeypatch):
    monkeypatch.setenv("DATAMIND_CONFIRM_READS", "true")
    use_sql(monkeypatch, f"SELECT product_name FROM {S}.products ORDER BY product_id")
    pending = ask(app, "list product names")
    assert pending["pending_approval"]["type"] == "read_approval" and "rows" not in pending
    done = app.post("/chat/confirm", json={"thread_id": pending["thread_id"], "approved": True}).json()
    assert done["row_count"] == 3
    assert {"approved", "query"} <= {e["event"] for e in audit.recent()}


@pytest.mark.parametrize("approved", [False, True])
def test_changes_need_approval_and_are_checked_in_postgresql(app, engine, monkeypatch, approved):
    from database.write_operations import WritePlan

    monkeypatch.setattr(w, "write_engine", engine)
    monkeypatch.setattr(w.query_agent, "model", Script(QueryIntent(
        intent="data", action="insert", operation="insert")))
    monkeypatch.setattr(w.write_agent, "model", Script(WritePlan(
        action="insert", table=f"{S}.departments",
        values={"department_id": 3, "department_name": "Toys"})))
    count = lambda: executor.execute_query(f"SELECT count(*) AS n FROM {S}.departments")["rows"][0]["n"]
    pending = ask(app, "add a Toys department")
    assert pending["pending_approval"]["type"] == "write_approval" and count() == 2
    response = app.post("/chat/confirm", json={"thread_id": pending["thread_id"], "approved": approved})
    assert response.status_code == 200, response.text
    assert count() == (3 if approved else 2)
    assert any(e["event"] == ("approved" if approved else "cancelled") for e in audit.recent())
    if approved:
        with engine.begin() as conn:
            conn.exec_driver_sql(f"DELETE FROM {S}.departments WHERE department_id = 3")
