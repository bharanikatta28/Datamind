"""Persistence tests for analytical context, saved analyses and result paging."""
from database.conversation_memory import SQLiteConversationMemory


def test_structured_context_survives_new_memory_instance(tmp_path):
    path = tmp_path / "memory.sqlite3"
    memory = SQLiteConversationMemory(path)
    memory.save_thread_context("thread-a", {
        "date_range": {"start": "2025-01-01", "end": "2026-01-01"},
        "filters": [{"column": "region", "value": "West"}],
        "metrics": ["gross_profit"],
        "dimensions": ["product_category"],
        "financial_confirmed": {"revenue": "reporting.total_sales"},
        "financial_pending_confirmation": {"role": "cogs", "options": ["a.cost", "b.amount"]},
        "pending_approval": {"type": "write_approval", "action": "update"},
    })
    restored = SQLiteConversationMemory(path).get_thread_context("thread-a")
    assert restored["date_range"]["start"] == "2025-01-01"
    assert restored["filters"][0]["value"] == "West"
    assert restored["financial_confirmed"]["revenue"] == "reporting.total_sales"
    assert restored["financial_pending_confirmation"]["role"] == "cogs"
    assert restored["pending_approval"]["type"] == "write_approval"


def test_saved_analyses_are_owner_scoped_and_survive_restart(tmp_path):
    path = tmp_path / "memory.sqlite3"
    memory = SQLiteConversationMemory(path)
    saved_id = memory.save_analysis("thread-a", "alice", "FY25 revenue", "Revenue in 2025", {
        "metric": "revenue", "date_range": {"start": "2025-01-01", "end": "2026-01-01"},
        "summary": {"revenue": 123.45},
    })
    restored = SQLiteConversationMemory(path)
    assert restored.get_saved_analysis(saved_id, "alice")["payload"]["summary"]["revenue"] == 123.45
    assert restored.get_saved_analysis(saved_id, "bob") is None
    assert len(restored.list_saved_analyses("alice")) == 1
    assert restored.delete_saved_analysis(saved_id, "alice") is True


def test_server_paging_sessions_survive_restart_and_are_owner_scoped(tmp_path):
    path = tmp_path / "memory.sqlite3"
    memory = SQLiteConversationMemory(path)
    query_id = memory.create_query_session(
        "thread-a", "alice", "SELECT id FROM public.items ORDER BY id", ["id"], page_size=100
    )
    restored = SQLiteConversationMemory(path)
    session = restored.get_query_session(query_id, "alice")
    assert session["page_size"] == 100
    assert "ORDER BY id" in session["sql"]
    assert restored.get_query_session(query_id, "bob") is None
