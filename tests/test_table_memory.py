from database.conversation_memory import SQLiteConversationMemory as ConversationMemory
from llm_provider import build_llm, DEFAULT_GROQ_MODEL
import web


def test_last_table_survives_turns_without_one(tmp_path):
    memory = ConversationMemory(tmp_path / "m.db")
    memory.add_turn("t", "show orders", "", database_backed=True, tables=["public.orders"])
    memory.add_turn("t", "thanks", "You're welcome")
    assert memory.last_tables("t") == ["public.orders"]
    assert memory.last_tables("other") == []


def test_tables_are_read_from_sql():
    sql = "WITH x AS (SELECT id FROM sales.orders) SELECT id FROM x JOIN customers c USING (id)"
    assert sorted(web._tables_used({"sql": sql})) == ["customers", "sales.orders"]


def test_retired_groq_model_is_replaced():
    llm = build_llm({"LLM_PROVIDER": "groq", "GROQ_API_KEY": "k", "GROQ_MODEL": "llama-3.3-70b-versatile"})
    assert llm.models[0][1].chat.model_name == DEFAULT_GROQ_MODEL


def test_follow_up_keeps_the_earlier_table(monkeypatch):
    from orchestration import workflow
    tables = {"public.orders": {"columns": []}, "public.staff": {"columns": []}}
    monkeypatch.setattr(workflow, "discover_schema", lambda: tables)
    monkeypatch.setattr(workflow.permission_service, "filter_schema", lambda schema: schema)
    monkeypatch.setattr(workflow.schema_agent, "run", lambda **kwargs: {})
    result = workflow.schema_node({"question": "sort them", "last_tables": ["orders"],
                                   "intent": {"action": "read"}})
    assert list(result["schema"]) == ["public.orders"]


def test_results_come_back_in_history_but_not_in_llm_memory(tmp_path):
    memory = ConversationMemory(tmp_path / "m.db")
    memory.add_turn("t", "show orders", "", database_backed=True)
    memory.save_result("t", {"columns": ["name"], "rows": [{"name": "Secret"}]})
    assert memory.saved_results("t")[0]["rows"] == [{"name": "Secret"}]
    assert "Secret" not in str(memory.retrieve("t", "orders")) + str(memory.list_turns("t"))


def test_help_questions_are_in_scope():
    from orchestration.workflow import is_in_scope_conversation as in_scope
    assert in_scope("what kind of help you do ?")
    assert in_scope("how can you help me?")
    assert not in_scope("can you help me write python code")
    assert not in_scope("what kind of food do you like")


def test_one_table_is_not_asked_for(monkeypatch):
    from orchestration import workflow
    from agents.query_agent import QueryIntent
    ask = QueryIntent(intent="x", action="rename_column", operation="rename",
                      clarification_needed=True, clarification_question="Which table?")
    clear = ask.model_copy(update={"clarification_needed": False})
    replies = iter([ask, clear])
    monkeypatch.setattr(workflow, "_visible_schema_or_empty", lambda: {"public.staff": {}})
    monkeypatch.setattr(workflow.query_agent, "run", lambda *a: next(replies))
    assert workflow.query_node({"question": "rename column a to b"})["clarification"] == ""
