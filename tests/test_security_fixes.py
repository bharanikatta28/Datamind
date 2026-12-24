import base64
import os
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text

import web
from agents.validation_agent import SQLValidationAgent
from database import user_store
from database.conversation_memory import SQLiteConversationMemory
from orchestration import workflow as wf

SCHEMA = {"employees": {"columns": [{"name": "id"}, {"name": "name"}]}}


@pytest.mark.parametrize("sql", [
    "select to_jsonb(e.*) from employees e",
    "select to_jsonb(e) from employees e, (select 1 as a) z",
    "with c as (select 1 as a) select row_to_json(e) from employees e, c",
    "select to_jsonb(public.employees) from public.employees",
    "select c from employees e(a, b, c), (select 1 as a) z",
    "select c from (employees cross join (select 1) z) j(a, b, c, d)",
    "select e.id from employees e natural join employees f",
    "select e.id from employees e join employees f using (salary)",
])
def test_restricted_columns_cannot_be_reached(sql):
    schema = {"public.employees": SCHEMA["employees"]} if "public." in sql else SCHEMA
    with pytest.raises(ValueError):
        SQLValidationAgent().run(sql, schema)


@pytest.mark.parametrize("sql", [
    "select count(*) from employees",
    "select e.id, e.name from employees e",
    "select x.name from (select name from employees) x",
    "select e.id from employees e join employees f using (id)",
    "with t as (select id as n from employees) select n from t",
])
def test_normal_queries_still_work(sql):
    assert SQLValidationAgent().run(sql, SCHEMA)["valid"]


def _login(name):
    return {"Authorization": "Basic " + base64.b64encode(f"{name}:pw".encode()).decode()}


def test_chats_are_private(tmp_path, monkeypatch, memory_users):
    monkeypatch.setattr(web, "conversation_memory", SQLiteConversationMemory(tmp_path / "m.db"))
    monkeypatch.setattr(web.workflow, "invoke", lambda *a, **k: {"response": "hi", "intent": {}})
    for name in ("asha", "ravi"):
        memory_users.add(name, user_store.hash_password("pw"), "viewer")
    client, asha, ravi = TestClient(web.app), _login("asha"), _login("ravi")
    thread = str(uuid4())
    body = {"question": "hello", "thread_id": thread}
    assert client.post("/chat", json=body, headers=asha).status_code == 200

    assert client.get("/chat/threads", headers=ravi).json()["threads"] == []
    assert client.get(f"/chat/history/{thread}", headers=ravi).status_code == 404
    assert client.post("/chat", json=body, headers=ravi).status_code == 404
    assert client.patch(f"/chat/threads/{thread}", json={"title": "x"}, headers=ravi).status_code == 404
    assert client.delete(f"/chat/memory/{thread}", headers=ravi).status_code == 404
    assert client.delete(f"/chat/memory/{thread}/from/1", headers=ravi).status_code == 404
    answer = {"thread_id": thread, "approved": False}
    assert client.post("/chat/cancel", json=answer, headers=ravi).status_code == 404
    client.delete("/chat/threads", headers=ravi)
    assert len(client.get(f"/chat/history/{thread}", headers=asha).json()["history"]) == 1


PG = os.getenv("DATAMIND_TEST_PG_URL")


@pytest.fixture
def wipe_db(monkeypatch):
    if not PG:
        pytest.skip("needs DATAMIND_TEST_PG_URL")
    engine = create_engine(PG)
    with engine.begin() as c:
        c.execute(text("DROP SCHEMA IF EXISTS wipefix CASCADE; CREATE SCHEMA wipefix"))
        c.execute(text("CREATE TABLE wipefix.parent (id int PRIMARY KEY)"))
        c.execute(text("INSERT INTO wipefix.parent VALUES (1)"))
    monkeypatch.setattr(wf, "discover_schema", lambda: {"wipefix.parent": {"columns": [{"name": "id"}]}})
    monkeypatch.setattr(wf, "interrupt", lambda payload: {"approved": True})
    monkeypatch.setattr(wf, "refresh_schema_state", lambda: False)
    monkeypatch.setattr(wf, "write_engine", engine)
    yield engine
    with engine.begin() as c:
        c.execute(text("DROP SCHEMA wipefix CASCADE"))


@pytest.mark.parametrize("question", ["delete all data", "drop all tables"])
def test_wipe_never_reaches_unlisted_tables(wipe_db, monkeypatch, question):
    monkeypatch.setenv("DATABASE_URL", PG)
    with wipe_db.begin() as c:
        c.execute(text("CREATE TABLE wipefix.hidden (pid int REFERENCES wipefix.parent)"))
        c.execute(text("INSERT INTO wipefix.hidden VALUES (1)"))
    reply = wf.all_tables_wipe_node({"question": question})["response"]
    with wipe_db.connect() as c:
        assert c.execute(text("SELECT count(*) FROM wipefix.hidden")).scalar() == 1
        assert c.execute(text(
            "SELECT count(*) FROM pg_constraint WHERE conrelid = 'wipefix.hidden'::regclass"
        )).scalar() == 1
    assert "depends on" in reply


def test_wipe_uses_the_write_connection(wipe_db, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://no:no@127.0.0.1:1/none")
    assert wf.all_tables_wipe_node({"question": "delete all data"})["response"].startswith("Done")


@pytest.mark.parametrize("role, action, expected", [
    ("manager", "drop_table", 403),
    ("admin", "drop_table", 200),
    ("manager", "delete", 200),
    ("analyst", "delete", 403),
])
def test_only_admins_approve_table_drops(tmp_path, monkeypatch, memory_users, role, action, expected):
    from types import SimpleNamespace

    pending = SimpleNamespace(value={"type": "write_approval", "action": action})
    snapshot = SimpleNamespace(tasks=[SimpleNamespace(interrupts=[pending])])
    ran = []
    monkeypatch.setattr(web, "conversation_memory", SQLiteConversationMemory(tmp_path / "m.db"))
    monkeypatch.setattr(web.workflow, "get_state", lambda config: snapshot)
    monkeypatch.setattr(web.workflow, "invoke", lambda *a, **k: ran.append(1) or {"response": "ok"})
    monkeypatch.setattr(web, "refresh_schema", lambda: {})
    memory_users.add("u", user_store.hash_password("pw"), role)
    reply = TestClient(web.app).post(
        "/chat/confirm", json={"thread_id": str(uuid4()), "approved": True}, headers=_login("u")
    )
    assert reply.status_code == expected
    assert bool(ran) == (expected == 200)


@pytest.mark.parametrize("question", [
    "delete all data from sales", "delete all sales records",
    "delete all records for customer c1", "remove all rows with amount 0",
    "how do I delete all data?", "don't delete all data", "do not drop table sales",
])
def test_narrow_or_negated_requests_never_wipe(question):
    assert wf.all_tables_wipe_intent(question) is None
    assert wf.table_drop_request(question) is None


@pytest.mark.parametrize("question", [
    "delete all data", "please clear all the tables", "delete all data from all tables",
    "can you wipe the entire database data",
])
def test_plain_wipe_commands_still_work(question):
    assert wf.all_tables_wipe_intent(question) == "data"


def test_report_problems_do_not_crash(monkeypatch):
    if not PG:
        pytest.skip("needs DATAMIND_TEST_PG_URL")
    from analytics_tools import insights, routes

    engine = create_engine(PG)
    with engine.begin() as c:
        c.execute(text("DROP TABLE IF EXISTS public.fix_report"))
        c.execute(text("CREATE TABLE public.fix_report (id int, note json, amount int)"))
        c.execute(text("""INSERT INTO public.fix_report VALUES (1,'{}',-5),(2,'{}',-5),(3,NULL,1)"""))
    schema = {"public.fix_report": {"primary_keys": ["id"], "columns": [
        {"name": "id", "type": "INTEGER"}, {"name": "note", "type": "JSON"},
        {"name": "amount", "type": "INTEGER"}]}}
    try:
        report = insights.quality_report(engine, schema, "public.fix_report")
        assert report["duplicate_rows"] == 1
        assert report["missing_values"] == {"note": 1}
        assert report["negative_values"] == {"amount": 2}
        monkeypatch.setattr(routes, "_schema", lambda: schema)
        reply = TestClient(web.app).get(
            "/insights/summary?table=public.fix_report&date_column=id&amount_column=amount")
        assert reply.status_code == 422
    finally:
        with engine.begin() as c:
            c.execute(text("DROP TABLE public.fix_report"))


@pytest.mark.parametrize("fmt", ["YYYY-MM-DD", "DD-MM-YYYY", "DD/MM/YYYY"])
def test_reports_read_dates_stored_as_text(monkeypatch, fmt):
    if not PG:
        pytest.skip("needs DATAMIND_TEST_PG_URL")
    from analytics_tools import routes

    engine = create_engine(PG)
    with engine.begin() as c:
        c.execute(text("DROP TABLE IF EXISTS public.fix_dates"))
        c.execute(text('CREATE TABLE public.fix_dates ("date" text, line_total float, note text)'))
        c.execute(text(
            "INSERT INTO public.fix_dates SELECT to_char(date '2025-01-13' + "
            f"make_interval(months => g), '{fmt}'), 10, 'x' FROM generate_series(0, 7) g"))
    schema = {"public.fix_dates": {"columns": [
        {"name": "date", "type": "TEXT", "nullable": True},
        {"name": "line_total", "type": "DOUBLE PRECISION", "nullable": True},
        {"name": "note", "type": "TEXT", "nullable": True}]}}
    monkeypatch.setattr(web, "discover_schema", lambda **k: dict(schema))
    monkeypatch.setattr(web, "read_only_engine", engine)
    monkeypatch.setattr(routes, "read_only_engine", engine)
    monkeypatch.setattr(routes, "_schema", lambda: schema)
    client = TestClient(web.app, client=("127.0.0.1", 1))
    url = "/insights/summary?table=public.fix_dates&date_column=date&amount_column=line_total"
    try:
        columns = client.get("/tables").json()["tables"][0]["columns"]
        assert [c["type"] for c in columns] == ["DATE (TEXT)", "DOUBLE PRECISION", "TEXT"]
        assert client.get(url).status_code == 200
        with engine.begin() as c:
            c.execute(text("INSERT INTO public.fix_dates VALUES ('soon', 1, 'x')"))
        bad = client.get(url)
        assert bad.status_code == 422 and "not dates" in bad.json()["detail"]
    finally:
        with engine.begin() as c:
            c.execute(text("DROP TABLE public.fix_dates"))
