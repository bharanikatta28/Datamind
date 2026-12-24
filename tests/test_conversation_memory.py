import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

os.environ.setdefault(
    "DATABASE_URL",
    "postgresql+psycopg://test:test@localhost/test",
)
os.environ.setdefault("GEMINI_API_KEY", "test-key")

from fastapi.testclient import TestClient

from database.conversation_memory import SQLiteConversationMemory
import web


class SQLiteConversationMemoryTests(unittest.TestCase):
    def test_memory_persists_and_retrieves_only_within_the_same_thread(self):
        with tempfile.TemporaryDirectory() as directory:
            database_path = Path(directory) / "memory.sqlite3"
            memory = SQLiteConversationMemory(database_path)
            memory.add_turn(
                thread_id="current-thread",
                question="What fields are in the products table?",
                answer="The products table has stock and price fields.",
                intent="schema advice",
            )
            memory.add_turn(
                thread_id="current-thread",
                question="What were the sales?",
                answer="Private database result: 12345",
                intent="read sales",
                database_backed=True,
            )
            memory.add_turn(
                thread_id="previous-thread",
                question="Previous chat secret",
                answer="Do not retrieve this.",
                intent="schema advice",
            )

            reopened_memory = SQLiteConversationMemory(database_path)
            retrieved = reopened_memory.retrieve(
                "current-thread",
                "Tell me about products fields",
            )

        questions = [turn["question"] for turn in retrieved]
        self.assertIn("What fields are in the products table?", questions)
        self.assertNotIn("Previous chat secret", questions)
        self.assertNotIn(
            "Private database result: 12345",
            [turn["memory_response"] for turn in retrieved],
        )

    def test_database_backed_answer_is_never_stored(self):
        with tempfile.TemporaryDirectory() as directory:
            memory = SQLiteConversationMemory(
                Path(directory) / "memory.sqlite3"
            )
            memory.add_turn(
                thread_id="thread",
                question="Show sales",
                answer="Revenue is 100.",
                database_backed=True,
            )

            turns = memory.list_turns("thread")

        self.assertEqual(len(turns), 1)
        self.assertEqual(turns[0]["question"], "Show sales")
        self.assertEqual(turns[0]["memory_response"], "")

    def test_list_threads_returns_titles_by_recent_activity(self):
        with tempfile.TemporaryDirectory() as directory:
            memory = SQLiteConversationMemory(
                Path(directory) / "memory.sqlite3"
            )
            memory.add_turn("older-thread", "Older chat title", "Safe answer")
            memory.add_turn("newer-thread", "Recent chat title", "Safe answer")
            memory.add_turn("newer-thread", "Follow-up question", "Safe answer")

            threads = memory.list_threads()

        self.assertEqual(
            [thread["thread_id"] for thread in threads],
            ["newer-thread", "older-thread"],
        )
        self.assertEqual(threads[0]["title"], "Recent chat title")

    def test_renamed_thread_title_persists_and_is_removed_with_thread(self):
        with tempfile.TemporaryDirectory() as directory:
            database_path = Path(directory) / "memory.sqlite3"
            memory = SQLiteConversationMemory(database_path)
            memory.add_turn("thread-to-rename", "Original title", "Safe answer")

            self.assertTrue(
                memory.rename_thread("thread-to-rename", "  New title  ")
            )
            reopened_memory = SQLiteConversationMemory(database_path)
            self.assertEqual(
                reopened_memory.list_threads()[0]["title"],
                "New title",
            )

            reopened_memory.delete_thread("thread-to-rename")
            self.assertEqual(reopened_memory.list_threads(), [])

    def test_rename_thread_rejects_empty_titles_and_missing_threads(self):
        with tempfile.TemporaryDirectory() as directory:
            memory = SQLiteConversationMemory(
                Path(directory) / "memory.sqlite3"
            )
            memory.add_turn("existing-thread", "Original title", "Safe answer")

            with self.assertRaisesRegex(ValueError, "cannot be empty"):
                memory.rename_thread("existing-thread", "   ")

            self.assertFalse(
                memory.rename_thread("missing-thread", "New title")
            )

    def test_recent_chats_endpoint_lists_memory_threads(self):
        with tempfile.TemporaryDirectory() as directory:
            memory = SQLiteConversationMemory(
                Path(directory) / "memory.sqlite3"
            )
            memory.add_turn("thread-id", "Recent question", "Safe answer")

            with patch.object(web, "conversation_memory", memory):
                response = TestClient(web.app).get("/chat/threads")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json()["threads"][0]["title"],
            "Recent question",
        )

    def test_rename_chat_endpoint_updates_recent_chat_title(self):
        with tempfile.TemporaryDirectory() as directory:
            memory = SQLiteConversationMemory(
                Path(directory) / "memory.sqlite3"
            )
            thread_id = str(uuid4())
            memory.add_turn(thread_id, "Original question", "Safe answer")

            with patch.object(web, "conversation_memory", memory):
                response = TestClient(web.app).patch(
                    f"/chat/threads/{thread_id}",
                    json={"title": "Renamed chat"},
                )

            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()["title"], "Renamed chat")
            self.assertEqual(memory.list_threads()[0]["title"], "Renamed chat")

    def test_delete_all_chats_clears_all_threads_and_chat_charts(self):
        with tempfile.TemporaryDirectory() as directory:
            memory = SQLiteConversationMemory(
                Path(directory) / "memory.sqlite3"
            )
            output_directory = Path(directory) / "output"
            chart_directory = output_directory / "chat_charts"
            chart_directory.mkdir(parents=True)
            chart_one = chart_directory / "thread-one-chart.html"
            chart_two = chart_directory / "thread-two-chart.html"
            unrelated_file = chart_directory / "notes.txt"
            chart_one.write_text("<html>one</html>", encoding="utf-8")
            chart_two.write_text("<html>two</html>", encoding="utf-8")
            unrelated_file.write_text("keep", encoding="utf-8")
            memory.add_turn("thread-one", "First chat", "Safe answer")
            memory.add_turn("thread-two", "Second chat", "Safe answer")
            memory.add_turn("thread-two", "Follow-up", "Safe answer")

            with (
                patch.object(web, "conversation_memory", memory),
                patch.object(web, "OUTPUT_DIR", output_directory),
            ):
                response = TestClient(web.app).delete("/chat/threads")

            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()["deleted_threads"], 2)
            self.assertEqual(response.json()["deleted_turns"], 3)
            self.assertEqual(response.json()["deleted_charts"], 2)
            self.assertEqual(memory.list_threads(), [])
            self.assertFalse(chart_one.exists())
            self.assertFalse(chart_two.exists())
            self.assertTrue(unrelated_file.exists())

    def test_truncate_chat_memory_removes_selected_turn_and_later_turns(self):
        with tempfile.TemporaryDirectory() as directory:
            memory = SQLiteConversationMemory(
                Path(directory) / "memory.sqlite3"
            )
            thread_id = str(uuid4())
            memory.add_turn(thread_id, "First question", "First answer")
            memory.add_turn(thread_id, "Second question", "Second answer")
            memory.add_turn(thread_id, "Third question", "Third answer")

            with patch.object(web, "conversation_memory", memory):
                response = TestClient(web.app).delete(
                    f"/chat/memory/{thread_id}/from/2"
                )

            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()["deleted_turns"], 2)
            self.assertEqual(
                [turn["question"] for turn in memory.list_turns(thread_id)],
                ["First question"],
            )

    def test_delete_memory_endpoint_removes_only_the_requested_thread(self):
        with tempfile.TemporaryDirectory() as directory:
            memory = SQLiteConversationMemory(
                Path(directory) / "memory.sqlite3"
            )
            output_directory = Path(directory) / "output"
            chart_directory = output_directory / "chat_charts"
            chart_directory.mkdir(parents=True)
            target_thread = str(uuid4())
            other_thread = str(uuid4())
            target_chart = chart_directory / f"{target_thread}-chart.html"
            other_chart = chart_directory / f"{other_thread}-chart.html"
            target_chart.write_text("target", encoding="utf-8")
            other_chart.write_text("other", encoding="utf-8")
            memory.add_turn(
                target_thread,
                "Target question",
                "Safe answer",
            )
            memory.add_turn(
                other_thread,
                "Other question",
                "Other answer",
            )

            with (
                patch.object(web, "conversation_memory", memory),
                patch.object(web, "OUTPUT_DIR", output_directory),
            ):
                response = TestClient(web.app).delete(
                    f"/chat/memory/{target_thread}"
                )

            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()["deleted_turns"], 1)
            self.assertEqual(response.json()["deleted_charts"], 1)
            self.assertFalse(target_chart.exists())
            self.assertTrue(other_chart.exists())
            self.assertEqual(memory.list_turns(target_thread), [])
            self.assertEqual(
                memory.list_turns(other_thread)[0]["question"],
                "Other question",
            )

    def test_delete_memory_endpoint_rejects_invalid_thread_id(self):
        response = TestClient(web.app).delete("/chat/memory/not-a-uuid")

        self.assertEqual(response.status_code, 422)


if __name__ == "__main__":
    unittest.main()
