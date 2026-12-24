import json
import re
import sqlite3
from contextlib import closing
from pathlib import Path


_DEFAULT_DATABASE_PATH = (
    Path(__file__).resolve().parents[1] / "datamind_memory.sqlite3"
)
_STOP_WORDS = {
    "a",
    "about",
    "after",
    "all",
    "an",
    "and",
    "are",
    "as",
    "at",
    "be",
    "before",
    "can",
    "could",
    "do",
    "does",
    "for",
    "from",
    "how",
    "i",
    "in",
    "is",
    "it",
    "me",
    "of",
    "on",
    "or",
    "please",
    "show",
    "tell",
    "that",
    "the",
    "this",
    "to",
    "what",
    "when",
    "where",
    "which",
    "who",
    "why",
    "with",
    "would",
    "you",
}


class SQLiteConversationMemory:
    def __init__(self, database_path=None):
        self.database_path = Path(database_path or _DEFAULT_DATABASE_PATH)
        self._initialized = False

    def _ensure_schema(self, connection):
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS conversation_memory (
                thread_id TEXT NOT NULL,
                turn_number INTEGER NOT NULL,
                question TEXT NOT NULL,
                answer TEXT NOT NULL DEFAULT '',
                intent TEXT NOT NULL DEFAULT '',
                operation_ref TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (thread_id, turn_number)
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS conversation_thread_titles (
                thread_id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        connection.execute(
            "CREATE TABLE IF NOT EXISTS conversation_thread_owners "
            "(thread_id TEXT PRIMARY KEY, owner TEXT NOT NULL)"
        )
        columns = {row[1] for row in connection.execute("PRAGMA table_info(conversation_memory)")}
        if "table_names" not in columns:
            connection.execute(
                "ALTER TABLE conversation_memory ADD COLUMN table_names TEXT NOT NULL DEFAULT ''"
            )
        if "result_json" not in columns:
            connection.execute(
                "ALTER TABLE conversation_memory ADD COLUMN result_json TEXT NOT NULL DEFAULT ''"
            )
        connection.commit()
        self._initialized = True

    def _connect(self):
        needs_init = not self._initialized or not self.database_path.exists()
        self.database_path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(str(self.database_path), timeout=5)
        connection.row_factory = sqlite3.Row
        if needs_init:
            self._ensure_schema(connection)
        return connection

    def add_turn(
        self,
        thread_id,
        question,
        answer,
        intent="",
        operation_ref="",
        database_backed=False,
        tables=(),
    ):
        if not thread_id:
            raise ValueError("A chat thread ID is required for memory.")
        if not question or not question.strip():
            raise ValueError("A non-empty question is required for memory.")

        stored_answer = "" if database_backed else str(answer or "").strip()
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                """
                SELECT COALESCE(MAX(turn_number), 0) + 1
                FROM conversation_memory
                WHERE thread_id = ?
                """,
                (str(thread_id),),
            ).fetchone()
            connection.execute(
                """
                INSERT INTO conversation_memory (
                    thread_id,
                    turn_number,
                    question,
                    answer,
                    intent,
                    operation_ref,
                    table_names
                )
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(thread_id),
                    row[0],
                    question.strip(),
                    stored_answer,
                    str(intent or ""),
                    str(operation_ref or ""),
                    ",".join(tables),
                ),
            )

    @staticmethod
    def _tokens(text):
        return {
            token
            for token in re.findall(r"[a-z0-9]+", str(text).casefold())
            if len(token) > 1 and token not in _STOP_WORDS
        }

    def retrieve(self, thread_id, query, limit=5):
        if not thread_id or limit <= 0:
            return []

        with closing(self._connect()) as connection:
            rows = connection.execute(
                """
                SELECT turn_number, question, answer, intent, operation_ref
                FROM conversation_memory
                WHERE thread_id = ?
                ORDER BY turn_number DESC
                """,
                (str(thread_id),),
            ).fetchall()

        if not rows:
            return []

        query_tokens = self._tokens(query)
        ranked = []
        for row in rows:
            document_tokens = self._tokens(
                " ".join((row["question"], row["answer"], row["intent"]))
            )
            score = (
                len(query_tokens.intersection(document_tokens))
                / len(query_tokens)
                if query_tokens
                else 0
            )
            ranked.append((score, row["turn_number"], row))

        matches = [item for item in ranked if item[0] > 0]
        selected = sorted(
            matches,
            key=lambda item: (-item[0], -item[1]),
        )[:limit]
        latest = max(ranked, key=lambda item: item[1])
        if not selected:
            selected = [latest]
        elif all(item[1] != latest[1] for item in selected):
            selected = selected[: max(0, limit - 1)] + [latest]

        selected.sort(key=lambda item: item[1])
        return [
            {
                "question": row["question"],
                "intent": row["intent"],
                "operation_ref": row["operation_ref"],
                "memory_response": row["answer"],
            }
            for _, _, row in selected
        ]

    def save_result(self, thread_id, payload):
        """Keep what the latest turn showed (at most 500 rows per table)."""
        data = {key: payload[key] for key in (
            "response", "answer", "columns", "rows", "tables_data",
            "metrics", "analytics_message", "chart_url", "sql",
        ) if payload.get(key)}
        if not any(data.get(k) for k in ("rows", "tables_data", "metrics", "chart_url")):
            return
        if "rows" in data:
            data["rows"] = data["rows"][:500]
        if "tables_data" in data:
            data["tables_data"] = [{**t, "rows": t.get("rows", [])[:500]} for t in data["tables_data"]]
        with closing(self._connect()) as connection, connection:
            connection.execute(
                "UPDATE conversation_memory SET result_json = ? WHERE thread_id = ? AND turn_number = "
                "(SELECT MAX(turn_number) FROM conversation_memory WHERE thread_id = ?)",
                (json.dumps(data, default=str), str(thread_id), str(thread_id)),
            )

    def saved_results(self, thread_id):
        with closing(self._connect()) as connection:
            rows = connection.execute(
                "SELECT result_json FROM conversation_memory WHERE thread_id = ? ORDER BY turn_number",
                (str(thread_id),),
            ).fetchall()
        return [json.loads(row[0]) if row[0] else None for row in rows]

    def last_tables(self, thread_id):
        """Table names (schema metadata, never rows) from the latest turn that used any."""
        if not thread_id:
            return []
        with closing(self._connect()) as connection:
            row = connection.execute(
                "SELECT table_names FROM conversation_memory "
                "WHERE thread_id = ? AND table_names != '' "
                "ORDER BY turn_number DESC LIMIT 1",
                (str(thread_id),),
            ).fetchone()
        return row[0].split(",") if row else []

    def list_turns(self, thread_id):
        if not thread_id:
            return []
        with closing(self._connect()) as connection:
            rows = connection.execute(
                """
                SELECT question, answer, intent, operation_ref
                FROM conversation_memory
                WHERE thread_id = ?
                ORDER BY turn_number
                """,
                (str(thread_id),),
            ).fetchall()
        return [
            {
                "question": row["question"],
                "intent": row["intent"],
                "operation_ref": row["operation_ref"],
                "memory_response": row["answer"],
            }
            for row in rows
        ]

    def can_access(self, thread_id, owner, is_admin=False):
        if owner is None:
            return True
        with closing(self._connect()) as connection:
            row = connection.execute(
                "SELECT owner FROM conversation_thread_owners WHERE thread_id = ?",
                (str(thread_id),),
            ).fetchone()
            if row:
                return row["owner"] == owner
            legacy = connection.execute(
                "SELECT 1 FROM conversation_memory WHERE thread_id = ? LIMIT 1",
                (str(thread_id),),
            ).fetchone()
        return is_admin or not legacy

    def claim(self, thread_id, owner, is_admin=False):
        if not self.can_access(thread_id, owner, is_admin):
            return False
        if owner is not None:
            with closing(self._connect()) as connection, connection:
                connection.execute(
                    "INSERT OR IGNORE INTO conversation_thread_owners "
                    "SELECT ?, ? WHERE NOT EXISTS "
                    "(SELECT 1 FROM conversation_memory WHERE thread_id = ?)",
                    (str(thread_id), owner, str(thread_id)),
                )
            return self.can_access(thread_id, owner, is_admin)
        return True

    def filter_accessible(self, threads, owner, is_admin=False):
        """Same rule as can_access, with one query for the whole list."""
        if owner is None:
            return threads
        with closing(self._connect()) as connection:
            owners = dict(connection.execute(
                "SELECT thread_id, owner FROM conversation_thread_owners"
            ).fetchall())
        return [
            t for t in threads
            if owners.get(t["thread_id"], owner if is_admin else None) == owner
        ]

    def accessible_ids(self, owner, is_admin=False):
        with closing(self._connect()) as connection:
            rows = connection.execute(
                "SELECT thread_id FROM conversation_memory "
                "UNION SELECT thread_id FROM conversation_thread_owners"
            ).fetchall()
        return [r[0] for r in rows if self.can_access(r[0], owner, is_admin)]

    def list_threads(self, limit=30):
        if limit <= 0:
            return []
        with closing(self._connect()) as connection:
            rows = connection.execute(
                """
                SELECT
                    memory.thread_id,
                    COALESCE(
                        thread_titles.title,
                        (
                            SELECT first_turn.question
                            FROM conversation_memory AS first_turn
                            WHERE first_turn.thread_id = memory.thread_id
                            ORDER BY first_turn.turn_number
                            LIMIT 1
                        )
                    ) AS title,
                    MAX(memory.created_at) AS updated_at
                FROM conversation_memory AS memory
                LEFT JOIN conversation_thread_titles AS thread_titles
                    ON thread_titles.thread_id = memory.thread_id
                GROUP BY memory.thread_id
                ORDER BY MAX(memory.rowid) DESC, memory.thread_id
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        return [
            {
                "thread_id": row["thread_id"],
                "title": row["title"],
                "updated_at": row["updated_at"],
            }
            for row in rows
        ]

    def rename_thread(self, thread_id, title):
        if not thread_id:
            raise ValueError("A chat thread ID is required for renaming.")
        normalized_title = str(title or "").strip()
        if not normalized_title:
            raise ValueError("A chat title cannot be empty.")
        if len(normalized_title) > 120:
            raise ValueError("A chat title cannot exceed 120 characters.")

        with closing(self._connect()) as connection, connection:
            exists = connection.execute(
                "SELECT 1 FROM conversation_memory WHERE thread_id = ? LIMIT 1",
                (str(thread_id),),
            ).fetchone()
            if not exists:
                return False
            connection.execute(
                """
                INSERT INTO conversation_thread_titles (thread_id, title)
                VALUES (?, ?)
                ON CONFLICT(thread_id) DO UPDATE SET
                    title = excluded.title,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (str(thread_id), normalized_title),
            )
        return True

    def delete_thread(self, thread_id):
        if not thread_id:
            raise ValueError("A chat thread ID is required for memory deletion.")
        with closing(self._connect()) as connection, connection:
            result = connection.execute(
                "DELETE FROM conversation_memory WHERE thread_id = ?",
                (str(thread_id),),
            )
            connection.execute(
                "DELETE FROM conversation_thread_titles WHERE thread_id = ?",
                (str(thread_id),),
            )
            connection.execute(
                "DELETE FROM conversation_thread_owners WHERE thread_id = ?",
                (str(thread_id),),
            )
            return result.rowcount

    def delete_turns_from(self, thread_id, first_turn_number):
        if not thread_id:
            raise ValueError("A chat thread ID is required for memory deletion.")
        if first_turn_number < 1:
            raise ValueError("The first turn number must be positive.")
        with closing(self._connect()) as connection, connection:
            result = connection.execute(
                """
                DELETE FROM conversation_memory
                WHERE thread_id = ? AND turn_number >= ?
                """,
                (str(thread_id), first_turn_number),
            )
            return result.rowcount

    def delete_all_threads(self):
        with closing(self._connect()) as connection, connection:
            thread_count = connection.execute(
                "SELECT COUNT(DISTINCT thread_id) FROM conversation_memory"
            ).fetchone()[0]
            deleted_turns = connection.execute(
                "DELETE FROM conversation_memory"
            ).rowcount
            connection.execute("DELETE FROM conversation_thread_titles")
            connection.execute("DELETE FROM conversation_thread_owners")
        return {
            "deleted_threads": thread_count,
            "deleted_turns": deleted_turns,
        }
