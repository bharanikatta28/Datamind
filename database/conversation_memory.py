import json
import os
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
        connection.execute(
            "CREATE TABLE IF NOT EXISTS conversation_thread_context ("
            "thread_id TEXT PRIMARY KEY, context_json TEXT NOT NULL DEFAULT '{}', "
            "updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)"
        )
        connection.execute(
            "CREATE TABLE IF NOT EXISTS saved_analyses ("
            "analysis_id TEXT PRIMARY KEY, thread_id TEXT NOT NULL, owner TEXT, "
            "title TEXT NOT NULL, question TEXT NOT NULL DEFAULT '', "
            "payload_json TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)"
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_saved_analyses_owner_date "
            "ON saved_analyses(owner, created_at DESC)"
        )
        connection.execute(
            "CREATE TABLE IF NOT EXISTS query_sessions ("
            "query_id TEXT PRIMARY KEY, thread_id TEXT NOT NULL, owner TEXT, "
            "sql_text TEXT NOT NULL, columns_json TEXT NOT NULL DEFAULT '[]', "
            "page_size INTEGER NOT NULL, expires_at REAL NOT NULL, "
            "created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)"
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_query_sessions_expiry ON query_sessions(expires_at)"
        )
        connection.execute(
            "CREATE TABLE IF NOT EXISTS chat_jobs ("
            "job_id TEXT PRIMARY KEY, thread_id TEXT NOT NULL, owner TEXT, "
            "is_admin INTEGER NOT NULL DEFAULT 0, question TEXT NOT NULL, "
            "request_json TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'queued', "
            "result_json TEXT NOT NULL DEFAULT '', error TEXT NOT NULL DEFAULT '', "
            "created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, "
            "updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)"
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_chat_jobs_thread_created "
            "ON chat_jobs(thread_id, created_at DESC)"
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_chat_jobs_state_created "
            "ON chat_jobs(state, created_at)"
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
        if "context_json" not in columns:
            connection.execute(
                "ALTER TABLE conversation_memory ADD COLUMN context_json TEXT NOT NULL DEFAULT ''"
            )
        connection.commit()
        self._initialized = True

    def _connect(self):
        needs_init = not self._initialized or not self.database_path.exists()
        self.database_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.database_path.parent, 0o700)
        except OSError:
            # Windows ACLs and some managed filesystems do not support POSIX modes.
            pass
        connection = sqlite3.connect(str(self.database_path), timeout=5)
        try:
            os.chmod(self.database_path, 0o600)
        except OSError:
            pass
        for suffix in ("-wal", "-shm"):
            sidecar = Path(str(self.database_path) + suffix)
            if sidecar.exists():
                try:
                    os.chmod(sidecar, 0o600)
                except OSError:
                    pass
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
        context_metadata=None,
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
                    table_names,
                    context_json
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(thread_id),
                    row[0],
                    question.strip(),
                    stored_answer,
                    str(intent or ""),
                    str(operation_ref or ""),
                    ",".join(tables),
                    json.dumps(context_metadata or {}, ensure_ascii=False, default=str),
                ),
            )

    @staticmethod
    def _tokens(text):
        return {
            token
            for token in re.findall(r"[a-z0-9]+", str(text).casefold())
            if len(token) > 1 and token not in _STOP_WORDS
        }

    @staticmethod
    def _is_follow_up(query):
        text = " ".join(re.findall(r"[a-z0-9]+", str(query).casefold()))
        return bool(re.search(
            r"\b(it|that|those|these|them|same|previous|above|former|latter|"
            r"again|more|compare|versus|vs|also|instead|last year|this year|"
            r"show more|break down)\b",
            text,
        ))

    def retrieve(self, thread_id, query, limit=5):
        if not thread_id or limit <= 0:
            return []

        with closing(self._connect()) as connection:
            rows = connection.execute(
                """
                SELECT turn_number, question, answer, intent, operation_ref, context_json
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
                len(query_tokens.intersection(document_tokens)) / len(query_tokens)
                if query_tokens else 0
            )
            ranked.append((score, row["turn_number"], row))

        selected_by_turn = {}
        # Coreferential follow-ups need their immediate conversational chain,
        # even when token overlap is low (e.g. "compare it with last year").
        if self._is_follow_up(query):
            for item in ranked[: min(3, limit)]:
                selected_by_turn[item[1]] = item

        matches = [item for item in ranked if item[0] > 0]
        for item in sorted(matches, key=lambda item: (-item[0], -item[1])):
            if len(selected_by_turn) >= limit:
                break
            selected_by_turn[item[1]] = item

        if not selected_by_turn:
            selected_by_turn[ranked[0][1]] = ranked[0]
        selected = sorted(selected_by_turn.values(), key=lambda item: item[1])[-limit:]

        output = []
        for _, _, row in selected:
            try:
                metadata = json.loads(row["context_json"] or "{}")
            except (ValueError, TypeError):
                metadata = {}
            output.append({
                "question": row["question"],
                "intent": row["intent"],
                "operation_ref": row["operation_ref"],
                "memory_response": row["answer"],
                "context_metadata": metadata if isinstance(metadata, dict) else {},
            })
        return output

    def save_result(self, thread_id, payload):
        """Persist the complete result returned by the database executor.

        The executor owns the configurable safety ceiling; memory must not
        silently apply a second, smaller 500-row truncation.
        """
        data = {key: payload[key] for key in (
            "response", "answer", "columns", "rows", "tables_data",
            "metrics", "analytics_message", "chart_url", "sql",
        ) if payload.get(key)}
        if not any(data.get(k) for k in ("rows", "tables_data", "metrics", "chart_url")):
            return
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
                SELECT question, answer, intent, operation_ref, context_json
                FROM conversation_memory
                WHERE thread_id = ?
                ORDER BY turn_number
                """,
                (str(thread_id),),
            ).fetchall()
        output = []
        for row in rows:
            try:
                metadata = json.loads(row["context_json"] or "{}")
            except (ValueError, TypeError):
                metadata = {}
            output.append({
                "question": row["question"],
                "intent": row["intent"],
                "operation_ref": row["operation_ref"],
                "memory_response": row["answer"],
                "context_metadata": metadata if isinstance(metadata, dict) else {},
            })
        return output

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

    def create_chat_job(self, job_id, thread_id, owner, question, request_payload, is_admin=False):
        """Persist a chat request before work starts so the browser can safely leave."""
        if not job_id or not thread_id or not str(question or '').strip():
            raise ValueError("A job ID, chat thread and question are required.")
        serialized = json.dumps(request_payload or {}, ensure_ascii=False, default=str)
        with closing(self._connect()) as connection, connection:
            connection.execute(
                "INSERT INTO chat_jobs(job_id, thread_id, owner, is_admin, question, request_json, state) "
                "VALUES (?, ?, ?, ?, ?, ?, 'queued')",
                (str(job_id), str(thread_id), None if owner is None else str(owner),
                 1 if is_admin else 0, str(question).strip(), serialized),
            )
        return str(job_id)

    @staticmethod
    def _chat_job_dict(row):
        if not row:
            return None
        try:
            request_payload = json.loads(row["request_json"] or "{}")
        except (TypeError, ValueError):
            request_payload = {}
        try:
            result = json.loads(row["result_json"] or "null")
        except (TypeError, ValueError):
            result = None
        return {
            "job_id": row["job_id"],
            "thread_id": row["thread_id"],
            "owner": row["owner"],
            "is_admin": bool(row["is_admin"]),
            "question": row["question"],
            "request": request_payload if isinstance(request_payload, dict) else {},
            "status": row["state"],
            "result": result,
            "error": row["error"] or "",
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def get_chat_job(self, job_id):
        with closing(self._connect()) as connection:
            row = connection.execute(
                "SELECT * FROM chat_jobs WHERE job_id = ?", (str(job_id),)
            ).fetchone()
        return self._chat_job_dict(row)

    def latest_chat_job(self, thread_id):
        if not thread_id:
            return None
        with closing(self._connect()) as connection:
            row = connection.execute(
                "SELECT * FROM chat_jobs WHERE thread_id = ? "
                "ORDER BY created_at DESC, rowid DESC LIMIT 1",
                (str(thread_id),),
            ).fetchone()
        return self._chat_job_dict(row)

    def claim_chat_job(self, job_id):
        """Only one worker can transition a queued job to running."""
        with closing(self._connect()) as connection, connection:
            cursor = connection.execute(
                "UPDATE chat_jobs SET state = 'running', updated_at = CURRENT_TIMESTAMP "
                "WHERE job_id = ? AND state = 'queued'",
                (str(job_id),),
            )
            return cursor.rowcount == 1

    def complete_chat_job(self, job_id, result):
        serialized = json.dumps(result, ensure_ascii=False, default=str)
        if len(serialized.encode("utf-8")) > 8_000_000:
            raise ValueError("The chat result is too large to persist safely.")
        with closing(self._connect()) as connection, connection:
            connection.execute(
                "UPDATE chat_jobs SET state = 'completed', result_json = ?, error = '', "
                "updated_at = CURRENT_TIMESTAMP WHERE job_id = ?",
                (serialized, str(job_id)),
            )

    def fail_chat_job(self, job_id, error):
        safe_error = str(error or "The request could not be completed.")[:1000]
        with closing(self._connect()) as connection, connection:
            connection.execute(
                "UPDATE chat_jobs SET state = 'failed', error = ?, updated_at = CURRENT_TIMESTAMP "
                "WHERE job_id = ?",
                (safe_error, str(job_id)),
            )

    def recover_chat_jobs(self):
        """Re-queue interrupted jobs on a single-process application restart."""
        with closing(self._connect()) as connection, connection:
            connection.execute(
                "UPDATE chat_jobs SET state = 'queued', updated_at = CURRENT_TIMESTAMP "
                "WHERE state = 'running'"
            )
            connection.execute(
                "DELETE FROM chat_jobs WHERE created_at < datetime('now', '-30 days') "
                "AND state IN ('completed', 'failed')"
            )
            rows = connection.execute(
                "SELECT * FROM chat_jobs WHERE state = 'queued' ORDER BY created_at"
            ).fetchall()
        return [self._chat_job_dict(row) for row in rows]

    def list_threads(self, limit=30):
        if limit <= 0:
            return []
        with closing(self._connect()) as connection:
            rows = connection.execute(
                """
                WITH thread_activity AS (
                    SELECT thread_id, MAX(created_at) AS updated_at
                    FROM conversation_memory GROUP BY thread_id
                    UNION ALL
                    SELECT thread_id, MAX(created_at) AS updated_at
                    FROM chat_jobs GROUP BY thread_id
                ), grouped_activity AS (
                    SELECT thread_id, MAX(updated_at) AS updated_at
                    FROM thread_activity GROUP BY thread_id
                )
                SELECT
                    activity.thread_id,
                    COALESCE(
                        titles.title,
                        (SELECT first_turn.question FROM conversation_memory AS first_turn
                         WHERE first_turn.thread_id = activity.thread_id
                         ORDER BY first_turn.turn_number LIMIT 1),
                        (SELECT first_job.question FROM chat_jobs AS first_job
                         WHERE first_job.thread_id = activity.thread_id
                         ORDER BY first_job.created_at, first_job.rowid LIMIT 1)
                    ) AS title,
                    activity.updated_at
                FROM grouped_activity AS activity
                LEFT JOIN conversation_thread_titles AS titles
                    ON titles.thread_id = activity.thread_id
                ORDER BY activity.updated_at DESC, activity.thread_id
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

    def get_thread_context(self, thread_id):
        """Return structured, thread-scoped analytical context."""
        if not thread_id:
            return {}
        with closing(self._connect()) as connection:
            row = connection.execute(
                "SELECT context_json FROM conversation_thread_context WHERE thread_id = ?",
                (str(thread_id),),
            ).fetchone()
        if not row:
            return {}
        try:
            value = json.loads(row["context_json"] or "{}")
        except (TypeError, ValueError):
            return {}
        return value if isinstance(value, dict) else {}

    def save_thread_context(self, thread_id, updates, replace=False):
        """Persist metrics, date ranges, filters, mappings and pending actions.

        Only JSON-compatible metadata should be passed here. Database result
        rows are intentionally not copied into this context record.
        """
        if not thread_id:
            raise ValueError("A chat thread ID is required for context persistence.")
        updates = updates if isinstance(updates, dict) else {}
        with closing(self._connect()) as connection, connection:
            row = connection.execute(
                "SELECT context_json FROM conversation_thread_context WHERE thread_id = ?",
                (str(thread_id),),
            ).fetchone()
            try:
                current = json.loads(row[0] or "{}") if row and not replace else {}
            except (ValueError, TypeError):
                current = {}
            if not isinstance(current, dict):
                current = {}
            for key, value in updates.items():
                if value is None:
                    current.pop(key, None)
                else:
                    current[key] = value
            connection.execute(
                "INSERT INTO conversation_thread_context(thread_id, context_json, updated_at) "
                "VALUES (?, ?, CURRENT_TIMESTAMP) ON CONFLICT(thread_id) DO UPDATE SET "
                "context_json = excluded.context_json, updated_at = CURRENT_TIMESTAMP",
                (str(thread_id), json.dumps(current, ensure_ascii=False, default=str)),
            )
        return current

    def save_analysis(self, thread_id, owner, title, question, payload):
        """Store a user-saved analysis locally, scoped to its chat owner."""
        import uuid
        if not thread_id:
            raise ValueError("A chat thread ID is required to save an analysis.")
        title = str(title or question or "Saved analysis").strip()[:120]
        question = str(question or "").strip()[:4000]
        if not title:
            raise ValueError("A saved analysis needs a title.")
        serialized = json.dumps(payload or {}, ensure_ascii=False, default=str)
        if len(serialized.encode("utf-8")) > 2_000_000:
            raise ValueError("The saved analysis is too large. Save a summary or fewer rows.")
        analysis_id = str(uuid.uuid4())
        with closing(self._connect()) as connection, connection:
            connection.execute(
                "INSERT INTO saved_analyses(analysis_id, thread_id, owner, title, question, payload_json) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (analysis_id, str(thread_id), None if owner is None else str(owner), title, question, serialized),
            )
        return analysis_id

    def list_saved_analyses(self, owner=None, thread_id=None, limit=100):
        limit = max(1, min(int(limit), 200))
        clauses, params = [], []
        if owner is not None:
            clauses.append("owner = ?")
            params.append(str(owner))
        if thread_id:
            clauses.append("thread_id = ?")
            params.append(str(thread_id))
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        params.append(limit)
        with closing(self._connect()) as connection:
            rows = connection.execute(
                "SELECT analysis_id, thread_id, title, question, created_at "
                "FROM saved_analyses" + where + " ORDER BY created_at DESC, analysis_id DESC LIMIT ?",
                params,
            ).fetchall()
        return [dict(row) for row in rows]

    def get_saved_analysis(self, analysis_id, owner=None):
        with closing(self._connect()) as connection:
            if owner is None:
                row = connection.execute(
                    "SELECT * FROM saved_analyses WHERE analysis_id = ?", (str(analysis_id),)
                ).fetchone()
            else:
                row = connection.execute(
                    "SELECT * FROM saved_analyses WHERE analysis_id = ? AND owner = ?",
                    (str(analysis_id), str(owner)),
                ).fetchone()
        if not row:
            return None
        try:
            payload = json.loads(row["payload_json"] or "{}")
        except (TypeError, ValueError):
            payload = {}
        return {
            "analysis_id": row["analysis_id"], "thread_id": row["thread_id"],
            "title": row["title"], "question": row["question"],
            "created_at": row["created_at"], "payload": payload,
        }

    def delete_saved_analysis(self, analysis_id, owner=None):
        with closing(self._connect()) as connection, connection:
            if owner is None:
                result = connection.execute(
                    "DELETE FROM saved_analyses WHERE analysis_id = ?", (str(analysis_id),)
                )
            else:
                result = connection.execute(
                    "DELETE FROM saved_analyses WHERE analysis_id = ? AND owner = ?",
                    (str(analysis_id), str(owner)),
                )
        return result.rowcount > 0

    def create_query_session(self, thread_id, owner, sql_text, columns, page_size=100, ttl_seconds=1800):
        """Register server-side SQL paging for an already authorized chat query."""
        import uuid, time
        if not thread_id or not sql_text:
            raise ValueError("A thread and read-only query are required for pagination.")
        query_id = str(uuid.uuid4())
        with closing(self._connect()) as connection, connection:
            connection.execute("DELETE FROM query_sessions WHERE expires_at <= ?", (time.time(),))
            connection.execute(
                "INSERT INTO query_sessions(query_id, thread_id, owner, sql_text, columns_json, page_size, expires_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (query_id, str(thread_id), None if owner is None else str(owner), str(sql_text),
                 json.dumps(list(columns or [])), max(10, min(int(page_size), 500)), time.time() + ttl_seconds),
            )
        return query_id

    def get_query_session(self, query_id, owner=None):
        import time
        with closing(self._connect()) as connection, connection:
            connection.execute("DELETE FROM query_sessions WHERE expires_at <= ?", (time.time(),))
            if owner is None:
                row = connection.execute("SELECT * FROM query_sessions WHERE query_id = ?", (str(query_id),)).fetchone()
            else:
                row = connection.execute(
                    "SELECT * FROM query_sessions WHERE query_id = ? AND owner = ?",
                    (str(query_id), str(owner)),
                ).fetchone()
        if not row:
            return None
        try:
            columns = json.loads(row["columns_json"] or "[]")
        except (ValueError, TypeError):
            columns = []
        return {"query_id": row["query_id"], "thread_id": row["thread_id"],
                "sql": row["sql_text"], "columns": columns,
                "page_size": int(row["page_size"]), "expires_at": row["expires_at"]}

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
            connection.execute("DELETE FROM conversation_thread_context WHERE thread_id = ?", (str(thread_id),))
            connection.execute("DELETE FROM chat_jobs WHERE thread_id = ?", (str(thread_id),))
            connection.execute("DELETE FROM query_sessions WHERE thread_id = ?", (str(thread_id),))
            connection.execute("DELETE FROM saved_analyses WHERE thread_id = ?", (str(thread_id),))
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
            connection.execute("DELETE FROM conversation_thread_context")
            connection.execute("DELETE FROM chat_jobs")
            connection.execute("DELETE FROM query_sessions")
            connection.execute("DELETE FROM saved_analyses")
        return {
            "deleted_threads": thread_count,
            "deleted_turns": deleted_turns,
        }
