"""Database values must not reach the LLM through error retries or browser context."""
import os

os.environ.setdefault("DATABASE_URL", "postgresql+psycopg://test:test@localhost/test")
os.environ.setdefault("GEMINI_API_KEY", "test-key")

from pathlib import Path

from orchestration import workflow


class DriverError(Exception):
    sqlstate = "22P02"


def test_database_error_text_is_not_sent_back_to_the_model(monkeypatch):
    def fail(sql):
        try:
            raise DriverError('invalid input syntax for type integer: "secret@example.com"')
        except DriverError as error:
            raise RuntimeError(f"Query execution failed: {error}")

    monkeypatch.setattr(workflow.database_agent, "run", fail)
    feedback = workflow.database_node({"sql": "SELECT 1", "sql_attempts": 1})["sql_error"]
    assert "22P02" in feedback and "secret" not in feedback


def test_browser_context_is_rebuilt_from_user_messages_only():
    script = Path("static/app.js").read_text(encoding="utf-8")
    assert 'activeTranscript.filter((item) => item.role === "user")' in script
