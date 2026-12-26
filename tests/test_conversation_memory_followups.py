from database.conversation_memory import SQLiteConversationMemory
from agents.conversation_context_agent import ConversationContextAgent


def test_followup_retrieves_recent_chain_and_stays_thread_scoped(tmp_path):
    memory = SQLiteConversationMemory(tmp_path / "memory.sqlite3")
    memory.add_turn(
        "chat-a", "What is total revenue?", "", intent="read",
        database_backed=True,
        context_metadata={"metric": "revenue", "dimensions": ["product"], "time_period": "2025"},
    )
    memory.add_turn(
        "chat-a", "Show the top product by revenue", "", intent="read",
        database_backed=True,
        context_metadata={"metric": "revenue", "dimensions": ["product"]},
    )
    memory.add_turn("chat-b", "What is total expense?", "", intent="read")

    followup = memory.retrieve("chat-a", "Compare it with last year")
    questions = [item["question"] for item in followup]
    assert "What is total revenue?" in questions
    assert "Show the top product by revenue" in questions
    assert all("expense" not in question.casefold() for question in questions)
    assert memory.retrieve("chat-b", "Compare it with last year")[0]["question"] == "What is total expense?"


def test_context_metadata_persists_across_memory_reopen(tmp_path):
    path = tmp_path / "memory.sqlite3"
    memory = SQLiteConversationMemory(path)
    memory.add_turn(
        "chat-a", "Revenue by product", "", intent="read",
        context_metadata={"metric": "revenue", "dimensions": ["product"], "filters": ["region=North"]},
    )

    reopened = SQLiteConversationMemory(path)
    turns = reopened.list_turns("chat-a")
    assert turns[0]["context_metadata"]["metric"] == "revenue"
    assert turns[0]["context_metadata"]["filters"] == ["region=North"]


def test_context_agent_limits_history_to_safe_metadata():
    context_agent = ConversationContextAgent()
    metadata = context_agent.build_context(
        "chat-a",
        [{
            "question": "Revenue by product",
            "intent": "read",
            "operation_ref": "",
            "memory_response": "",
            "context_metadata": {"metric": "revenue", "dimensions": ["product"], "query_ref": "abc123"},
        }],
    )
    text = context_agent.format_context(metadata)
    assert "metric=revenue" in text
    assert "dimensions=product" in text
    assert "abc123" in text
    assert "query PostgreSQL again" in text
    assert len(text) < context_agent.MAX_CONTEXT_CHARS + 600
