"""One regression test per bug fixed in this round."""
import os
import re
import subprocess
import time
from pathlib import Path

import pytest

os.environ.setdefault("GEMINI_API_KEY", "test-key")

import auth
from agents.analytics_agent import AnalyticsAgent
from analytics_tools import chat, insights
from analytics_tools.semantic_finance import (discover_financial_fields, plan_financial_query,
                                              sql_violations)

ROOT = Path(__file__).resolve().parents[1]


def cols(*pairs):
    return [{"name": n, "type": t} for n, t in pairs]


PURCHASES = {"public.purchase_orders": {"columns": cols(("total_amount", "NUMERIC"), ("order_date", "DATE"))}}
SHOP = {
    "public.products": {"columns": cols(("id", "INTEGER"), ("unit_cost", "NUMERIC"))},
    "public.sales": {"columns": cols(("product_id", "INTEGER"), ("quantity", "INTEGER"),
                                     ("line_total", "NUMERIC"), ("sale_date", "DATE")),
                     "foreign_keys": [{"columns": ["product_id"], "references": "public.products",
                                       "referred_columns": ["id"]}]},
    **PURCHASES,
}


def test_purchases_are_never_revenue():
    assert discover_financial_fields(PURCHASES)["revenue"]["candidates"] == []
    assert "unsupported" in plan_financial_query("total revenue", PURCHASES)
    assert chat.match("sales by total_amount", PURCHASES) is None
    bad = "SELECT SUM(total_amount) AS total_revenue FROM public.purchase_orders"
    assert "going out" in sql_violations(bad, "total revenue")
    with pytest.raises(ValueError):
        insights.finance_summary(None, PURCHASES, "public.purchase_orders", "total_amount")


def test_unit_costs_are_never_summed():
    assert sql_violations("SELECT SUM(unit_cost) FROM public.products", "what are my costs")
    assert not sql_violations("SELECT SUM(unit_cost * quantity) FROM t", "what are my costs")
    result = AnalyticsAgent().run({"rows": [{"unit_cost": 2, "quantity": 10}, {"unit_cost": 3, "quantity": 1}]},
                                  metric="expenses", include_summary=True)
    assert result["metrics"]["total_expenses"] == 23.0


def test_ambiguous_mapping_asks_first():
    schema = {"public.sales": {"columns": cols(("gross_sales", "NUMERIC"), ("net_sales", "NUMERIC"))}}
    plan = plan_financial_query("total revenue", schema)
    assert plan["options"] == ["public.sales.gross_sales", "public.sales.net_sales"]
    done = plan_financial_query("total revenue", schema, {"revenue": "public.sales.net_sales"})
    assert '"net_sales"' in done["sql"]


def test_cogs_sql_is_correct_on_postgres(pg):
    from sqlalchemy import text
    with pg.connect() as conn:
        def run(question):
            return conn.execute(text(plan_financial_query(question, SHOP)["sql"])).mappings().all()
        assert float(run("total cogs")[0]["cogs"]) == 40.0          # 2*5 + 3*10
        assert float(run("gross profit")[0]["gross_profit"]) == 60.0
        assert [float(r["revenue"]) for r in run("revenue by month")] == [30.0, 70.0]


@pytest.fixture
def pg():
    import os
    from sqlalchemy import create_engine
    url = os.getenv("DATAMIND_TEST_PG_URL")
    if not url:
        pytest.skip("DATAMIND_TEST_PG_URL is not set")
    engine = create_engine(url)
    with engine.begin() as conn:
        for sql in ("DROP TABLE IF EXISTS public.sales, public.products",
                    "CREATE TABLE public.products(id int primary key, unit_cost numeric)",
                    "CREATE TABLE public.sales(product_id int, quantity int, line_total numeric, sale_date date)",
                    "INSERT INTO public.products VALUES (1,5),(2,10)",
                    "INSERT INTO public.sales VALUES (1,2,30,'2026-01-05'),(2,3,70,'2026-02-05')"):
            conn.exec_driver_sql(sql)
    yield engine
    with engine.begin() as conn:
        conn.exec_driver_sql("DROP TABLE public.sales, public.products")


def test_workflow_uses_semantic_finance_and_resumes_after_confirmation(monkeypatch):
    from langgraph.checkpoint.memory import MemorySaver
    from orchestration import workflow as w
    from agents.query_agent import QueryIntent

    schema = {"public.sales": {"columns": cols(("gross_sales", "NUMERIC"), ("net_sales", "NUMERIC"))}}
    assert not hasattr(w, "financial_data_gap")
    monkeypatch.setattr(w, "_visible_schema_or_empty", lambda: schema)
    monkeypatch.setattr(w, "discover_schema", lambda *a, **k: schema)
    monkeypatch.setattr(w.permission_service, "filter_schema", lambda s: s)
    monkeypatch.setattr(w.permission_service, "validate_read", lambda *a, **k: {"allowed": True, "tables": []})
    monkeypatch.setattr(w.schema_agent, "run", lambda **k: schema)
    monkeypatch.setattr(w.query_agent, "run", lambda *a: QueryIntent.model_construct(
        action="read", clarification_needed=False, clarification_question=""))
    monkeypatch.setattr(w.query_agent.__class__, "run", lambda self, *a: QueryIntent.model_construct(
        action="read", clarification_needed=False, clarification_question=""))
    graph = w.build_workflow()
    if not getattr(graph, "checkpointer", None):
        graph.checkpointer = MemorySaver()
    config = {"configurable": {"thread_id": "finance-test"}}
    first = graph.invoke({"question": "total revenue"}, config)
    assert "public.sales.net_sales" in first["clarification"]
    second = graph.invoke({"question": "public.sales.net_sales"}, config)
    preview = second["__interrupt__"][0].value
    assert 'SUM("public"."sales"."net_sales")' in preview["sql"]


def test_large_results_are_capped_and_not_totalled(pg, monkeypatch):
    from database import executor
    monkeypatch.setattr(executor, "read_only_engine", pg)
    monkeypatch.setenv("DATAMIND_MAX_RESULT_ROWS", "3")
    result = executor.execute_query("SELECT g FROM generate_series(1, 100) g")
    assert result["row_count"] == 3 and result["truncated"]
    from orchestration.workflow import analytics_node
    assert analytics_node({"database_result": result, "intent": {}})["analytics_result"]["metrics"] == {}


def test_sessions_and_limits(monkeypatch):
    auth._sessions.clear()
    auth._sessions["old"] = ("a", "h", time.time() + 100, time.time() - 7200)
    auth._prune()
    assert "old" not in auth._sessions
    for _ in range(auth.MAX_NAME_FAILURES):
        auth._record_failure("10.0.0.9", "victim")
    assert auth._name_blocked("victim") and auth._client_wait("10.0.0.9") >= 0
    monkeypatch.setenv("DATAMIND_RATE_LIMIT_PER_MINUTE", "2")
    assert [auth._rate_limited("limit-test-user", "/ask") > 0 for _ in range(3)] == [False, False, True]
    for table in (auth._failures, auth._name_failures, auth._locked, auth._requests):
        table.clear()


def test_basic_auth_guesses_are_locked_out(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    monkeypatch.setenv("DATAMIND_USERS", "asha:correct-password:viewer")
    app = FastAPI()
    app.middleware("http")(auth.require_login)
    client = TestClient(app)
    codes = [client.get("/x", auth=("asha", "wrong")).status_code for _ in range(auth.MAX_NAME_FAILURES + 1)]
    assert codes[-1] == 429
    for table in (auth._failures, auth._name_failures, auth._header_failures, auth._locked):
        table.clear()


def test_config_files_and_ai_sharing_default():
    lines = (ROOT / "requirements.txt").read_text().split()
    assert all(re.fullmatch(r"[\w.\[\]-]+==[\w.+]+", line) for line in lines)
    ignore = (ROOT / ".gitignore").read_bytes()
    assert b"\r" not in ignore and ignore.endswith(b"\n") and b"\n.env\n" in ignore
    source = (ROOT / "orchestration" / "workflow.py").read_text()
    assert '"DATAMIND_ALLOW_AI_ANALYSIS", "false"' in source
    assert "ai-sharing-note" in (ROOT / "templates" / "index.html").read_text()
