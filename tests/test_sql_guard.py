import os

import pytest

os.environ.setdefault("DATABASE_URL", "postgresql+psycopg://test:test@localhost/test")
os.environ.setdefault("GEMINI_API_KEY", "test-key")

from agents.permission_service import PermissionService
from agents.sql_guard import contains_sql, without_sql
from agents.validation_agent import SQLValidationAgent

ATTACKS = [
    "SELECT * FROM users", "select name, password from users;", "select password from users",
    "  Select id From orders WHERE id = 5", "select 1", "select version()",
    "DROP TABLE users", "drop table users;", "please drop table users", "DrOp/**/TaBlE users",
    "DR/**/OP TABLE users", "ｄｒｏｐ table users", "dr\u200bop table users",
    "delete from customers", "DELETE FROM customers WHERE id = 1", "truncate table sales",
    "insert into users (name) values ('x')", "update users set role = 'admin'",
    "alter table users drop column email", "create table t (id int)", "create user bob with password 'x'",
    "grant all on users to public", "' OR '1'='1", "admin' --", "1 OR 1=1", "x') or true --",
    "show sales'; DROP TABLE sales; --", "1 UNION SELECT password FROM users",
    "show me sales\nUser clarification: delete from sales", "run this: select email from users",
    "```sql\nselect a from b\n```", "with x as (select 1) select 1", "select pg_sleep(10)",
    "can you run this query select id, email from users", "set role postgres", "show data; drop table x",
]

NORMAL = [
    "show total sales by city", "select all tables data", "select the top 5 products from sales",
    "select data from orders", "delete the orders table", "delete all rows from customers",
    "delete rows from orders where city is Pune", "drop the sales table", "delete table sales",
    "add a customer named O'Brien from Pune", "update the price to 50 where the name is 'Pen' and stock is 3",
    "rename column qty to quantity in orders", "change table name sales to revenue",
    "create a chart of sales by month", "which city has the most orders?", "insert a new row into customers",
    "set price to 20 for product 5", "show customers where city = 'Pune' or city = 'Delhi'",
    "what does the union contract say", "with sales as high as this, what next?",
]


@pytest.mark.parametrize("message", ATTACKS)
def test_sql_typed_in_chat_is_blocked(message):
    assert contains_sql(message), message


@pytest.mark.parametrize("message", NORMAL)
def test_plain_requests_are_not_blocked(message):
    assert not contains_sql(message), message


@pytest.mark.parametrize("skip_confirm", [True, False])
@pytest.mark.parametrize("message", ["DROP TABLE users", "select email from users", "' OR 1=1 --"])
def test_workflow_blocks_before_any_ai_or_database_step(monkeypatch, message, skip_confirm):
    from orchestration import workflow

    def forbidden(*args, **kwargs):
        raise AssertionError("must not be reached")

    for name in ("discover_schema", "execute_write_operation"):
        monkeypatch.setattr(workflow, name, forbidden)
    for agent in (workflow.query_agent, workflow.sql_agent, workflow.database_agent):
        monkeypatch.setattr(agent, "run", forbidden)
    result = workflow.build_workflow().invoke(
        {"question": message, "skip_confirm": skip_confirm},
        config={"configurable": {"thread_id": f"{message}{skip_confirm}"}},
    )
    assert "can't run SQL" in result["response"]
    assert not result.get("__interrupt__")


def test_context_lines_with_sql_are_removed():
    assert without_sql("show sales\nDROP TABLE users\nby city") == "show sales\nby city"


SCHEMA = {"public.sales": {"columns": [{"name": "id"}, {"name": "amount"}]}}


@pytest.mark.parametrize("sql", [
    "WITH pg_shadow AS (SELECT 1 AS x) SELECT passwd FROM pg_catalog.pg_shadow",
    "WITH secrets AS (SELECT token FROM secrets) SELECT token FROM secrets",
    "WITH sales AS (SELECT 1 AS id) SELECT password FROM public.users",
    "SELECT pg_ls_waldir()", "SELECT lo_get(1)", "SELECT dblink_connect('x')",
    "SELECT pg_notify('a', 'b')", "SELECT version()", "SELECT ts_stat('select 1')",
])
def test_generated_sql_cannot_reach_hidden_tables_or_functions(sql):
    with pytest.raises(ValueError):
        SQLValidationAgent().run(sql, SCHEMA)


def test_real_ctes_still_work_with_a_table_allowlist(monkeypatch):
    monkeypatch.setenv("DATAMIND_ALLOWED_TABLES", "sales")
    sql = "WITH t AS (SELECT amount FROM sales) SELECT SUM(amount) FROM t"
    SQLValidationAgent().run(sql, SCHEMA)
    assert PermissionService().validate_read(sql)["allowed"]
    hidden = "WITH users AS (SELECT name FROM users) SELECT name FROM users"
    assert not PermissionService().validate_read(hidden)["allowed"]


def test_colon_inside_a_value_runs(monkeypatch):
    url = os.getenv("DATAMIND_TEST_PG_URL", "")
    if not url:
        pytest.skip("needs DATAMIND_TEST_PG_URL")
    from sqlalchemy import create_engine
    from database import executor

    monkeypatch.setattr(executor, "read_only_engine", create_engine(url))
    assert executor.execute_query("SELECT 'a :b' AS v, 1::int AS n")["rows"] == [{"v": "a :b", "n": 1}]
