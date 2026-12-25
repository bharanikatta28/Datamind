"""Checks against a real, disposable PostgreSQL database. Skipped unless
DATAMIND_TEST_PG_URL is set, e.g. postgresql+psycopg://test:test@localhost/test
It drops and recreates the tables dm_live_customers and the schema datamind_auth,
so it refuses to run if that schema already exists."""
import os

import pytest

URL = os.getenv("DATAMIND_TEST_PG_URL", "")
pytestmark = pytest.mark.skipif(not URL, reason="DATAMIND_TEST_PG_URL is not set")

os.environ.setdefault("DATABASE_URL", "postgresql+psycopg://test:test@localhost/test")
os.environ.setdefault("GEMINI_API_KEY", "test-key")

from sqlalchemy import create_engine, inspect, text

from database import schema_discovery, user_store


@pytest.fixture(scope="module")
def engine():
    engine = create_engine(URL)
    if inspect(engine).has_schema("datamind_auth"):
        pytest.fail("datamind_auth already exists. Use an empty test database.")
    with engine.begin() as conn:
        conn.execute(text("DROP SCHEMA IF EXISTS dm_schema_b CASCADE"))
        conn.execute(text("DROP TABLE IF EXISTS dm_live_customers"))
        conn.execute(text("CREATE SCHEMA dm_schema_b"))
        conn.execute(text("CREATE TABLE dm_schema_b.dm_live_orders (order_id INTEGER PRIMARY KEY, amount NUMERIC, placed_at DATE)"))
        conn.execute(text("CREATE VIEW dm_schema_b.dm_order_totals AS SELECT amount FROM dm_schema_b.dm_live_orders"))
        conn.execute(text("CREATE TABLE dm_live_customers (id SERIAL PRIMARY KEY, email TEXT, "
                          "phone TEXT, city TEXT, joined DATE, spend NUMERIC)"))
        conn.execute(text("INSERT INTO dm_live_customers (email, phone, city, joined, spend) VALUES "
                          "('a@example.com','9876543210','Pune','2026-01-05',10), "
                          "('not-an-email','12',' pune ','2026-02-05',-5), "
                          "(NULL,'9876543210','PUNE','2026-03-05',20)"))
    yield engine
    schema_discovery.invalidate_schema_cache()
    with engine.begin() as conn:
        conn.execute(text("DROP TABLE IF EXISTS dm_live_customers"))
        conn.execute(text("DROP SCHEMA IF EXISTS dm_schema_b CASCADE"))
        conn.execute(text("DROP SCHEMA IF EXISTS datamind_auth CASCADE"))


def test_quality_queries_and_error_codes(engine, monkeypatch):
    from agents.error_recovery_agent import safe_feedback
    from analytics_tools import insights

    monkeypatch.setattr(schema_discovery, "engine", engine)
    schema = schema_discovery.discover_schema(force_refresh=True)
    report = insights.quality_report(engine, schema, "public.dm_live_customers")
    assert report["rows"] == 3 and report["missing_values"] == {"email": 1}
    assert report["negative_values"] == {"spend": 1}
    found = {(i["column"], i["affected"]) for i in report["issues"]}
    assert {("email", 1), ("phone", 1)} <= found
    assert any(column == "city" for column, _ in found)
    try:
        with engine.connect() as conn:
            conn.execute(text("SELECT CAST(email AS INTEGER) FROM dm_live_customers"))
    except Exception as error:
        assert "a@example.com" in str(error)
        assert "a@example.com" not in safe_feedback(error)


def test_schema_discovery_multiple_schemas_and_views(engine, monkeypatch):
    monkeypatch.setattr(schema_discovery, "engine", engine)
    schema = schema_discovery.discover_schema(force_refresh=True)
    assert "public.dm_live_customers" in schema
    assert "dm_schema_b.dm_live_orders" in schema
    assert "dm_schema_b.dm_order_totals" in schema
    assert schema["dm_schema_b.dm_live_orders"]["object_type"] == "table"
    assert schema["dm_schema_b.dm_order_totals"]["object_type"] == "view"
    assert {c["name"] for c in schema["dm_schema_b.dm_live_orders"]["columns"]} == {
        "order_id", "amount", "placed_at"
    }
    assert schema["dm_schema_b.dm_live_orders"]["primary_keys"] == ["order_id"]


def test_user_store_and_schema_is_hidden(engine, monkeypatch):
    store = user_store.PostgresUserStore(engine)
    assert store.lookup("boss") == (None, False) and store.list() == {}
    with store.change() as accounts:
        accounts.add("boss", user_store.hash_password("long-password"), "viewer")
        accounts.set_role("boss", "admin")
    account, any_accounts = store.lookup("boss")
    assert any_accounts and account[1] == "admin"
    assert user_store.verify_password("long-password", account[0])
    assert store.lookup("nobody") == (None, True)
    monkeypatch.setattr(schema_discovery, "engine", engine)
    schema = schema_discovery.discover_schema(force_refresh=True)
    assert not any(name.startswith("datamind_auth.") for name in schema)
    with store.change() as accounts:
        accounts.remove("boss")
    assert store.list() == {}
