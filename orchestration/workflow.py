from database import dialect as db
import hmac
import os
import re
import logging
from typing import TypedDict
from uuid import uuid4

import pandas as pd
from langgraph.graph import StateGraph, END
from langgraph.checkpoint.memory import MemorySaver
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from langgraph.types import interrupt
from sqlglot import exp
import sqlglot

from agents.sql_guard import BLOCKED_REPLY, contains_sql
from agents.query_agent import QueryAgent
from agents.sql_agent import SQLAgent
from agents.write_agent import WriteAgent
from analytics_tools import ai_share, chat
from config import llm
from database.executor import max_result_rows
from analytics_tools.semantic_finance import plan_financial_query, sql_violations
from database.executor import read_only_engine
from agents.answer_agent import AnswerAgent
from agents.validation_agent import SQLValidationAgent
from agents.database_agent import DatabaseAgent
from agents.analytics_agent import AnalyticsAgent
from agents.visualization_agent import VisualizationAgent
from agents.schema_agent import SchemaAgent
from agents.business_chat_agent import BusinessChatAgent
from agents.conversational_agent import ConversationalAgent
from agents.schema_response_agent import SchemaResponseAgent
from agents.planning_agent import QueryPlanningAgent
from agents.result_verification_agent import ResultVerificationAgent
from agents.permission_service import PermissionService
from agents.schema_cleanup_agent import SchemaCleanupAgent
from agents.error_recovery_agent import ErrorRecoveryAgent, safe_feedback
from database.schema_discovery import discover_schema
from database.write_operations import (
    execute_write_operation,
    hash_sql,
    prepare_write_operation,
    write_engine,
)

MAX_SQL_ATTEMPTS = 3
logger = logging.getLogger(__name__)


class AgentState(TypedDict, total=False):

    question: str
    conversation_id: str
    user_id: str

    conversation_context: str
    last_tables: list

    response: str

    schema: dict

    intent: dict

    clarification: str

    unsupported_request: str
    financial_pending: dict
    financial_confirmed: dict
    financial_plan: dict

    sql: str

    sql_explanation: str

    sql_attempts: int

    sql_error: str

    validation: dict

    database_result: dict

    analysed_tables: list

    skip_confirm: bool

    analytics_result: dict

    chart_path: str

    answer: str

    error: str

    write_plan: dict

    write_preview: dict

    write_approved: bool

    write_result: dict
    read_preview: dict
    read_approved: bool
    execution_plan: dict
    permission_status: dict
    verification_status: dict
    error_details: dict


schema_agent = SchemaAgent()
query_agent = QueryAgent()
sql_agent = SQLAgent()
write_agent = WriteAgent()
answer_agent = AnswerAgent()
validation_agent = SQLValidationAgent()
database_agent = DatabaseAgent()
analytics_agent = AnalyticsAgent()
visualization_agent = VisualizationAgent()
conversational_agent = ConversationalAgent()
business_chat_agent = BusinessChatAgent()
schema_response_agent = SchemaResponseAgent()
query_planning_agent = QueryPlanningAgent()
result_verification_agent = ResultVerificationAgent()
permission_service = PermissionService()
schema_cleanup_agent = SchemaCleanupAgent(permission_service)
error_recovery_agent = ErrorRecoveryAgent()


_REVENUE_HINTS = (
    "revenue", "sales", "income", "turnover", "line_total", "order_total",
    "total_price", "total_amount", "sale_amount",
)
_COST_HINTS = ("cost", "expense", "spend", "expenditure", "cogs")
_REVENUE_TABLE_WORDS = {
    "revenue", "sales", "sale", "income", "order", "orders", "invoice",
    "invoices", "payment", "payments", "transaction", "transactions",
}
_COST_TABLE_WORDS = {
    "cost", "costs", "expense", "expenses", "spend", "spending",
    "expenditure", "purchase", "purchases",
}
_FINANCIAL_QUESTION_WORDS = {
    "profit", "profitability", "loss", "losses", "margin", "margins",
    "revenue", "sales", "income", "earnings", "expense", "expenses",
    "cost", "costs", "spend", "spending", "expenditure",
}


def _any_hint(columns, hints):
    return any(hint in column for column in columns for hint in hints)


def _financial_tables(schema):
    """Tables that look like they hold revenue, cost, expense or profit data."""
    found = []
    for table_name, table in sorted(schema.items()):
        tokens = set(
            re.findall(r"[a-z0-9]+", table_name.rsplit(".", 1)[-1].casefold())
        )
        columns = {
            re.sub(r"[^a-z0-9]+", "_", item["name"].casefold()).strip("_")
            for item in table["columns"]
        }
        if (
            _any_hint(columns, _REVENUE_HINTS + _COST_HINTS + ("profit",))
            or tokens & (_REVENUE_TABLE_WORDS | _COST_TABLE_WORDS)
        ):
            found.append(table_name)
    return found


def is_greeting(question: str):

    normalized = " ".join(
        question.casefold().strip().strip("!?.,").split()
    )
    return normalized in {
        "hi",
        "hello",
        "hey",
        "hi there",
        "hello there",
        "hey there",
        "good morning",
        "good afternoon",
        "good evening",
        "how are you",
        "thanks",
        "thank you",
        "what can you do",
        "help",
    }


_HELP_QUESTION = re.compile(
    r"(what|which) (kind|type|sort)s? of (help|things?|work|tasks?|questions?)\b.*\b(you|i ask)\b.*"
    r"|(what|how) (all )?(else )?(can|do|could|will) (you|u) (help|do)( me| for me| here| with)?( my data| this)?"
    r"|(can|could|will) (you|u) help( me)?"
    r"|who (are|r) (you|u)"
    r"|(what are )?your (features|capabilities|functions)"
    r"|(thanks|thank you|ok|okay|bye|good bye|nice|great)( so much| very much)?"
)


def is_in_scope_conversation(question: str):
    normalized = " ".join(
        re.findall(r"[a-z0-9]+", question.casefold())
    )
    if _HELP_QUESTION.fullmatch(normalized):
        return True
    return normalized in {
        "what can you do",
        "what can datamind do",
        "what does datamind do",
        "what is datamind",
        "what is your role",
        "how do i use you",
        "how do i use datamind",
        "how to use datamind",
        "how to use this agent",
        "how can i use the data agent",
        "what is the data handling agent",
        "can you analyze my data",
        "can you query my database",
    }


_TABLE_LIST_PATTERNS = (
    r"\b(?:list|show|display)\s+(?:me\s+)?(?:all\s+)?(?:the\s+)?(?:all\s+)?"
    r"(?:available\s+|existing\s+|connected\s+)?(?:table\s+names|tables)\b",
    r"\bwhat\s+tables\b",
    r"\bwhich\s+tables\b",
    r"\b(?:available|existing|connected)\s+tables\b",
    r"\btable\s+names\b",
    r"\bdatabase\s+schema\b",
    r"\b(?:list|show|what(?:\s+s|\s+is)?)\s+(?:in\s+)?(?:the\s+)?(?:database|schema)\b",
)


_ALL_TABLES_DATA_PATTERNS = (
    r"\b(?:list|show|display|get|fetch|view|print)\s+(?:me\s+)?(?:all\s+)?(?:the\s+)?(?:all\s+)?"
    r"(?:available\s+|existing\s+|connected\s+)?(?:every\s+)?(?:table\s+names|tables)\s+"
    r"(?:data|rows|records|contents?|values)\b",
    r"\b(?:list|show|display|get|fetch|view|print)\s+(?:me\s+)?(?:all\s+)?(?:the\s+)?"
    r"(?:data|rows|records|contents?|values)\s+(?:from|of|in)\s+(?:all|every)\s+"
    r"(?:the\s+)?(?:available\s+|existing\s+|connected\s+)?tables?\b",
    r"\b(?:all|every)\s+tables?\s+(?:data|rows|records|contents?|values)\b",
)


_ALL_TABLES_VERBS = {
    "list", "show", "display", "print", "get", "fetch", "view", "give",
    "see", "select", "dump", "output", "read", "retrieve", "open", "load",
    "return", "tell", "present",
}
_ALL_TABLES_DATA_WORDS = {
    "data", "rows", "records", "contents", "content", "values", "entries",
    "everything", "full", "complete",
}
_ALL_TABLES_FILLER = {
    "me", "the", "all", "every", "each", "entire", "whole", "my", "your",
    "our", "of", "in", "from", "and", "with", "their", "its", "available",
    "existing", "connected", "database", "db", "at", "a", "time", "once",
    "together", "please", "can", "could", "you", "i", "want", "to", "need",
    "would", "like", "now", "here", "one", "by", "tables", "table", "names",
    "name", "list", "them", "it", "also", "too", "as", "well", "on", "screen",
}


_ANALYTIC_WORDS = {
    "where", "join", "count", "sum", "total", "average", "avg", "min", "max",
    "group", "grouped", "sort", "sorted", "order", "top", "between", "than",
    "per", "compare", "trend", "chart", "graph", "plot", "revenue", "profit",
    "sales",
}


def all_tables_intent(question: str):
    words = re.findall(r"[a-z0-9]+", question.casefold())
    text = " ".join(words)
    word_set = set(words)
    if not re.search(
        r"\b(?:all|every|each|entire|whole)\b(?: \w+){0,3} tables?\b", text
    ):
        return None
    if not word_set & _ALL_TABLES_VERBS:
        return None
    if word_set & _ANALYTIC_WORDS:
        return None
    return "data" if word_set & _ALL_TABLES_DATA_WORDS else "names"


def is_all_tables_data_question(question: str):
    if all_tables_intent(question) == "data":
        return True
    normalized = " ".join(
        re.findall(r"[a-z0-9]+", question.casefold())
    )
    return any(
        re.search(pattern, normalized)
        for pattern in _ALL_TABLES_DATA_PATTERNS
    )


def is_table_list_question(question: str):
    if is_all_tables_data_question(question):
        return False
    if all_tables_intent(question) == "names":
        return True
    normalized = " ".join(
        re.findall(r"[a-z0-9]+", question.casefold())
    )
    return any(
        re.search(pattern, normalized)
        for pattern in _TABLE_LIST_PATTERNS
    )


_WIPE_VERBS = {
    "delete", "clear", "wipe", "empty", "truncate", "erase", "remove", "drop",
}


_WIPE_COMMAND_WORDS = _WIPE_VERBS | {
    "please", "pls", "can", "could", "would", "you", "i", "want", "to", "the", "a",
    "all", "every", "each", "entire", "whole", "of", "my", "our", "this", "these",
    "database", "db", "from", "in", "and", "now", "completely", "them", "their",
    "its", "table", "tables", "data", "records", "rows", "just", "also",
    "everything", "contents", "content", "schema",
}
_DROP_NEGATION_RE = re.compile(
    r"\b(?:not|never|dont|don t)\b(?: \w+){0,2} (?:delete|drop|remove|erase|destroy)\b"
)


def all_tables_wipe_intent(question: str):
    words = re.findall(r"[a-z0-9]+", question.casefold())
    text, word_set = " ".join(words), set(words)
    if not word_set & _WIPE_VERBS or word_set - _WIPE_COMMAND_WORDS:
        return None
    match = re.search(
        r"\b(?:all|every|each|entire|whole)\b(?: \w+){0,3} "
        r"(tables?|data|records|rows)\b",
        text,
    )
    if not match:
        return None
    noun = match.group(1)
    return "drop" if "drop" in word_set and noun.startswith("table") else "data"


_ANALYSE_WORDS = {
    "analyse", "analyze", "analysis", "analise", "analize", "anlyse", "anlyze",
    "summarise", "summarize", "summary", "insights",
}
_NOT_ANALYSIS_WORDS = _WIPE_VERBS | {
    "insert", "add", "update", "rename", "chart", "graph", "plot", "schema",
    "structure",
}
ANALYSIS_ROW_LIMIT = 5000


def analysis_request(question: str, schema_loader, last_tables=()):
    """For "analyse the ... table": the tables to analyse, [] when it is unclear
    which one, or None when this is not an analysis request."""
    text = " ".join(re.findall(r"[a-z0-9]+", str(question).casefold()))
    words = set(text.split())
    if not words & _ANALYSE_WORDS or words & _NOT_ANALYSIS_WORDS:
        return None
    if is_in_scope_conversation(question):
        return None
    schema = schema_loader()
    if not schema:
        return None
    named = _match_tables_by_name(text, schema)
    if named:
        return sorted(named)
    if not words & {"table", "tables", "data", "it", "this", "that", "them"}:
        return None
    if len(schema) == 1 or words & {"all", "every", "tables"}:
        return sorted(schema)[:10]
    return sorted(
        name for name in schema
        if {name, name.rsplit(".", 1)[-1]} & set(last_tables or ())
    )


def analyse_tables_node(state: AgentState):
    """Reads the table(s) and returns the AI's analysis instead of SQL.

    Asking for the analysis is what lets the AI see the data: personal and
    restricted columns are still removed, and only a sample and totals are sent."""
    def reply(text, tables=()):
        return {
            "response": text,
            "analysed_tables": list(tables),
            "database_result": {"columns": [], "rows": [], "row_count": 0},
        }

    if os.getenv("DATAMIND_ALLOW_AI_ANALYSIS", "false").strip().casefold() != "true":
        return reply("AI reading of data is turned off. No rows were sent. An administrator can "
                     "enable it with DATAMIND_ALLOW_AI_ANALYSIS=true.")
    schema = _visible_schema_or_empty()
    names = analysis_request(state["question"], lambda: schema, state.get("last_tables"))
    if not names:
        return reply("Which table should I analyse? I can see: " + ", ".join(sorted(schema)) + ".")

    tables, cut_short = [], []
    for name in names[:10]:
        columns = [c["name"] for c in schema[name].get("columns", []) if c.get("name")]
        if not columns:
            continue
        sql = "SELECT {} FROM {} LIMIT {}".format(
            ", ".join(map(_quote_pg_identifier, columns)),
            ".".join(map(_quote_pg_identifier, name.split(".", 1))),
            ANALYSIS_ROW_LIMIT,
        )
        if not permission_service.validate_read(
            sql, schema=schema, user_id=state.get("user_id")
        ).get("allowed"):
            continue
        try:
            result = database_agent.run(sql)
        except Exception as error:
            logger.exception("Could not read table %s for analysis", name)
            return reply(f"I couldn't read {name}: "
                         + read_failure_reason(error, name, read_only_engine.url.username))
        rows = result.get("rows", [])
        if len(rows) >= ANALYSIS_ROW_LIMIT:
            cut_short.append(name)
        tables.append({"name": name, "columns": result.get("columns", []), "rows": rows})

    setting = permission_service._csv_setting
    try:
        payload, shared = ai_share.prepare(
            tables,
            denied_tables=setting("DATAMIND_DENIED_TABLES"),
            denied_columns=setting("DATAMIND_DENIED_COLUMNS"),
            allowed_tables=setting("DATAMIND_ALLOWED_TABLES"),
            allowed_columns=setting("DATAMIND_ALLOWED_COLUMNS"),
        )
    except ValueError as error:
        return reply(str(error), names)
    logger.info("AI analysis: user=%s rows=%s columns=%s", state.get("user_id"),
                shared["rows_summarised"], len(shared["columns"]))
    try:
        answer = ai_share.analyse(state["question"], payload, llm, shared["withheld"])
    except Exception as error:
        logger.warning("AI analysis failed (%s)", type(error).__name__)
        return reply("The AI model could not analyse this data. Try again.", names)
    note = (f"Based on {shared['rows_sampled']} sample rows and totals over "
            f"{shared['rows_summarised']} rows.")
    if cut_short:
        note += f" Only the first {ANALYSIS_ROW_LIMIT:,} rows of {', '.join(cut_short)} were read."
    if shared["withheld"]:
        note += f" Held back for privacy: {', '.join(shared['withheld'])}."
    return reply(f"{answer or 'The AI model returned no answer.'}\n\n{note}", names)


def blocked_sql_node(state: AgentState):
    logger.warning("Blocked SQL typed into chat: user=%s", state.get("user_id"))
    return {"response": BLOCKED_REPLY}


def route_question(state: AgentState):
    if contains_sql(state["question"]):
        return "blocked_sql"
    if table_drop_request(state["question"], _visible_schema_or_empty):
        return "drop_tables"
    if all_tables_wipe_intent(state["question"]):
        return "all_tables_wipe"
    if is_all_tables_data_question(state["question"]):
        return "all_tables_data"
    if named_tables_data_request(state["question"], _visible_schema_or_empty):
        return "named_tables_data"
    if is_table_list_question(state["question"]):
        return "table_names"
    if is_greeting(state["question"]):
        return "greeting"
    if chat.match(state["question"], _visible_schema_or_empty()):
        return "insights"
    if analysis_request(state["question"], _visible_schema_or_empty,
                        state.get("last_tables")) is not None:
        return "analyse_tables"
    return "query"


def insights_node(state: AgentState):
    schema = _visible_schema_or_empty()
    found = chat.match(state["question"], schema)
    chart_path = ""
    if found[0] == "sales":
        try:
            best = chat.insights.sales_summary(read_only_engine, schema, *found[1])["best"]
            if best:
                chart_path = visualization_agent.run(
                    data=[{found[1][2]: key, found[1][1]: value} for key, value in best],
                    x=found[1][2],
                    y=found[1][1],
                    output_path=visualization_agent.output_dir / "chat_charts" / f"{uuid4().hex}.html",
                )
        except Exception:
            logger.exception("Could not chart the sales summary")
    return {
        "response": chat.answer(read_only_engine, schema, found),
        "chart_path": chart_path or "",
        "database_result": {"columns": [], "rows": [], "row_count": 0},
    }


def _confirmed_answer(state):
    """Turns a reply such as "public.sales.net_sales" back into the original question."""
    pending = state.get("financial_pending") or {}
    reply = state.get("question", "").casefold()
    chosen = [o for o in pending.get("options", []) if o.casefold() in reply]
    chosen = [o for o in chosen if not any(o != x and o in x for x in chosen)]
    if len(chosen) != 1:
        return {"financial_pending": {}}
    return {
        "question": pending["question"],
        "financial_pending": {},
        "financial_confirmed": {**(state.get("financial_confirmed") or {}), pending["role"]: chosen[0]},
    }


def financial_node(state: AgentState):
    plan = plan_financial_query(
        state["question"],
        _visible_schema_or_empty() or state.get("schema", {}),
        state.get("financial_confirmed"),
    )
    if "clarify" in plan:
        return {
            "financial_plan": plan,
            "clarification": plan["clarify"],
            "financial_pending": {"question": state["question"], "role": plan["role"],
                                  "options": plan["options"]},
        }
    if "unsupported" in plan:
        return {"financial_plan": plan, "unsupported_request": plan["unsupported"]}
    if "sql" in plan:
        return {"financial_plan": plan, "sql": plan["sql"], "sql_explanation": plan["explanation"],
                "schema": _visible_schema_or_empty() or state.get("schema", {}),
                "sql_attempts": MAX_SQL_ATTEMPTS}
    return {"financial_plan": plan}


def route_after_financial(state: AgentState):
    if state.get("unsupported_request"):
        return "unsupported"
    if state.get("clarification"):
        return "clarification"
    return "validation" if state.get("sql") else "query_plan"


def begin_request_node(state: AgentState):

    return {
        **_confirmed_answer(state),
        "financial_plan": {},
        "response": "",
        "conversation_id": state.get("conversation_id", ""),
        "user_id": state.get("user_id", ""),
        "schema": {},
        "intent": {},
        "clarification": "",
        "unsupported_request": "",
        "sql": "",
        "sql_explanation": "",
        "sql_attempts": 0,
        "sql_error": "",
        "validation": {},
        "database_result": {},
        "analysed_tables": [],
        "analytics_result": {},
        "chart_path": "",
        "answer": "",
        "write_plan": {},
        "write_preview": {},
        "write_approved": False,
        "write_result": {},
        "read_preview": {},
        "read_approved": False,
        "execution_plan": {},
        "permission_status": {},
        "verification_status": {},
        "error_details": {},
        "conversation_context": state.get("conversation_context", ""),
    }


def greeting_node(state: AgentState):

    return {
        "response": conversational_agent.run(
            question=state["question"],
            context=state.get("conversation_context", ""),
        )
    }


def _quote_pg_identifier(identifier: str) -> str:
    return db.quote(identifier)


def _all_tables_row_limit():
    default_limit = 50000
    try:
        value = int(os.getenv("DATAMIND_ALL_TABLES_ROW_LIMIT", str(default_limit)))
    except ValueError:
        value = default_limit
    return max(1, min(value, 500000))


def all_tables_data_node(state: AgentState):
    return _tables_data_response(state)


def named_tables_data_node(state: AgentState):
    """Shows every row and every column of the table(s) the user named."""
    schema = _visible_schema_or_empty()
    tables = named_tables_data_request(state["question"], lambda: schema)
    if not tables:
        return {
            "response": (
                "I couldn't tell which table to show. Tell me the table name, "
                "for example \"show the employees table\"."
            )
        }
    return _tables_data_response(state, only_tables=tables)


_REWRITABLE_CODES = ("42601", "42703", "42P01", "42702", "42803", "42804",
                     "42883", "22", "57014")


def rewrite_can_help(error) -> bool:
    seen = set()
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        code = getattr(getattr(error, "orig", error), "sqlstate", None)
        if code:
            return code.startswith(_REWRITABLE_CODES)
        error = error.__cause__ or error.__context__
    return False


def read_failure_reason(error, table_name, db_user=""):
    """A plain reason for a failed read, built from the error code only.

    The driver's message is not repeated because it can contain stored values."""
    code, seen = "", set()
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        original = getattr(error, "orig", None)
        code = getattr(error, "sqlstate", None) or getattr(original, "sqlstate", None) or code
        error = error.__cause__ or error.__context__
    user = db_user or "your read-only user"
    if code == "42501":
        return (f"the database user \"{user}\" is not allowed to read it. Run this in pgAdmin: "
                f"GRANT SELECT ON {table_name} TO {user};")
    if code in ("42P01", "42703"):
        return "the table or one of its columns no longer exists. Ask \"list tables\" and try again."
    if code == "57014":
        return "the query took longer than 30 seconds. Ask for fewer rows."
    if code.startswith("28") or code.startswith("08") or not code:
        return "the database connection failed. Check READ_ONLY_DATABASE_URL in .env."
    return f"PostgreSQL returned error {code}. The server window has the details."


def _tables_data_response(state: AgentState, only_tables=None):
    try:
        full_schema = permission_service.filter_schema(discover_schema())
    except Exception:
        logger.exception("Could not discover tables to fetch data")
        return {
            "response": "I couldn't access the connected database to fetch table data.",
        }

    table_names = sorted(full_schema)
    if only_tables:
        table_names = [name for name in table_names if name in set(only_tables)]
    if not table_names:
        return {
            "response": "No tables are currently available in the connected database.",
        }

    row_limit = min(_all_tables_row_limit(), max_result_rows())
    queries = []
    skipped = []
    for table_name in table_names:
        columns = [
            col["name"]
            for col in full_schema[table_name].get("columns", [])
            if col.get("name")
        ]
        if not columns:
            continue
        quoted_table = ".".join(
            _quote_pg_identifier(part)
            for part in table_name.split(".", 1)
        )
        quoted_cols = ", ".join(
            _quote_pg_identifier(col)
            for col in columns
        )
        sql = f"SELECT {quoted_cols} FROM {quoted_table} LIMIT {row_limit}"
        count_sql = f"SELECT COUNT(*) AS total_rows FROM {quoted_table}"
        allowed = all(
            permission_service.validate_read(
                statement,
                schema=full_schema,
                user_id=state.get("user_id"),
            ).get("allowed")
            for statement in (sql, count_sql)
        )
        if allowed:
            queries.append((table_name, sql, count_sql))
        else:
            skipped.append(table_name)

    if not queries:
        return {
            "response": "No readable tables or columns are currently available.",
        }

    queried_tables = [table_name for table_name, _, _ in queries]
    preview_sql = "\n".join(f"{sql};" for _, sql, _ in queries)
    sql_hash = hash_sql(preview_sql)

    if _confirm_reads_enabled() and not state.get("skip_confirm"):
        decision = interrupt(
            {
                "type": "read_approval",
                "action": "read",
                "tables": queried_tables,
                "sql": preview_sql,
                "sql_hash": sql_hash,
                "explanation": (
                    f"Fetch up to {row_limit} rows from each of "
                    f"{len(queried_tables)} "
                    f"{'table' if len(queried_tables) == 1 else 'tables'}."
                ),
            }
        )
        approved = isinstance(decision, dict) and decision.get("approved") is True
        if not approved:
            return {
                "response": "No problem, I cancelled that. I didn't run any query on your database.",
            }
        if not hmac.compare_digest(hash_sql(preview_sql), sql_hash):
            return {
                "response": (
                    "The approved query changed after approval. "
                    "No database query was executed."
                ),
            }

    tables_data = []
    shown_rows = 0
    errors = []
    reasons = []
    truncated_tables = []
    for table_name, sql, count_sql in queries:
        try:
            result = database_agent.run(sql)
            rows = result.get("rows", [])
            columns = result.get("columns", [])
            total = len(rows)
            if len(rows) >= row_limit:
                try:
                    count_rows = database_agent.run(count_sql).get("rows", [])
                    total = max(int(next(iter(count_rows[0].values()))), len(rows))
                except Exception:
                    logger.exception("Could not count rows for table %s", table_name)
            truncated = total > len(rows)
            if truncated:
                truncated_tables.append(table_name)
            shown_rows += len(rows)
            tables_data.append(
                {
                    "table": table_name,
                    "columns": columns,
                    "rows": rows,
                    "row_count": total,
                    "truncated": truncated,
                }
            )
        except Exception as exc:
            logger.exception("Could not fetch data for table %s", table_name)
            errors.append(table_name)
            reasons.append(
                f"I couldn't read {table_name}: "
                + read_failure_reason(exc, table_name, read_only_engine.url.username)
            )

    if not tables_data:
        return {
            "response": "\n".join(reasons) or "I couldn't retrieve data from the available tables.",
        }

    message = (
        f"Here is the data from {len(tables_data)} "
        f"{'table' if len(tables_data) == 1 else 'tables'} "
        f"({shown_rows} {'row' if shown_rows == 1 else 'rows'} in total). "
        "Each table is in its own section below; open a section to see its rows."
    )
    if truncated_tables:
        message += (
            f" To keep things readable I show at most the first {row_limit} "
            f"rows of each table, and {len(truncated_tables)} of them "
            f"{'has' if len(truncated_tables) == 1 else 'have'} more rows."
        )
    if errors:
        message += f" I couldn't read these tables: {', '.join(errors)}."
    if skipped:
        message += (
            f" I skipped these because access is restricted: "
            f"{', '.join(skipped)}."
        )

    return {
        "response": message,
        "sql": preview_sql,
        "database_result": {
            "columns": [],
            "rows": [],
            "row_count": shown_rows,
            "tables_data": tables_data,
        },
    }


def refresh_schema_state():
    import importlib

    hooks = {
        "database.schema_discovery": (
            "clear_schema_cache", "refresh_schema_cache",
            "invalidate_schema_cache", "refresh_schema",
        ),
        "database.schema_embeddings": (
            "refresh_schema_embeddings", "rebuild_schema_embeddings",
            "build_schema_embeddings", "update_schema_embeddings",
            "sync_schema_embeddings", "clear_schema_embeddings",
        ),
    }
    ran = []
    for module_name, names in hooks.items():
        try:
            module = importlib.import_module(module_name)
        except Exception:
            continue
        cache_clear = getattr(
            getattr(module, "discover_schema", None), "cache_clear", None
        )
        if callable(cache_clear):
            cache_clear()
            ran.append(f"{module_name}.discover_schema.cache_clear")
        for name in names:
            hook = getattr(module, name, None)
            if callable(hook):
                try:
                    hook()
                    ran.append(f"{module_name}.{name}")
                except Exception:
                    logger.exception("Schema refresh hook %s failed", name)
                break
    for attr in ("refresh", "reload", "reset"):
        hook = getattr(schema_agent, attr, None)
        if callable(hook):
            try:
                hook()
                ran.append(f"schema_agent.{attr}")
            except Exception:
                logger.exception("schema_agent.%s failed", attr)
            break
    try:
        from database.connection import engine as read_engine
        if write_engine is not read_engine:
            write_engine.dispose()
            ran.append("database.write_operations.write_engine.dispose")
    except Exception:
        logger.exception("Could not dispose write_engine during schema refresh")
    if ran:
        logger.info("Schema refreshed via: %s", ran)
    else:
        logger.warning("No schema refresh hooks found; schema is read live")
    return ran


def all_tables_wipe_node(state: AgentState):
    from sqlalchemy import text

    mode = all_tables_wipe_intent(state["question"])
    try:
        schema = permission_service.filter_schema(discover_schema())
    except Exception:
        logger.exception("Could not discover schema for bulk wipe")
        return {
            "response": "I couldn't read the database, so nothing was changed."
        }

    tables = sorted(schema)
    if not tables:
        return {"response": "There are no tables I can modify."}

    action = "delete" if mode == "data" else "drop_table"
    blocked = [
        table
        for table in tables
        if not permission_service.validate_write(
            {"action": action, "table": table},
            user_id=state.get("user_id"),
        )["allowed"]
    ]
    if blocked:
        return {
            "response": (
                f"I can't modify: {', '.join(blocked)}. "
                "Nothing was changed."
            )
        }

    quoted_tables = [
        ".".join(_quote_pg_identifier(part) for part in table.split(".", 1))
        for table in tables
    ]
    quoted = ", ".join(quoted_tables)
    sql = (
        f"TRUNCATE TABLE {quoted} RESTART IDENTITY;"
        if mode == "data"
        else f"DROP TABLE {quoted};"
    )

    try:
        estimated_rows = 0
        with write_engine.connect() as conn:
            for quoted_table in quoted_tables:
                estimated_rows += conn.execute(
                    text(f"SELECT COUNT(*) FROM {quoted_table}")
                ).scalar() or 0
    except Exception:
        logger.exception("Could not count rows before bulk wipe")
        estimated_rows = None

    decision = interrupt(
        {
            "type": "write_approval",
            "action": action,
            "table": f"ALL {len(tables)} TABLES ({', '.join(tables)})",
            "tables": tables,
            "estimated_rows": estimated_rows,
            "explanation": (
                "Removes every row from all listed tables "
                "(table structure is kept)."
                if mode == "data"
                else "PERMANENTLY drops all listed tables and their data."
            ),
            "sql": sql,
        }
    )
    if not (isinstance(decision, dict) and decision.get("approved") is True):
        return {
            "response": "Cancelled. Nothing in your database was changed."
        }

    try:
        with write_engine.begin() as conn:
            conn.execute(text(sql))
        logger.info("Bulk wipe done: mode=%s tables=%s", mode, tables)
    except Exception as exc:
        logger.exception("Bulk wipe failed")
        if getattr(getattr(exc, "orig", None), "sqlstate", None) in ("0A000", "2BP01"):
            return {
                "response": (
                    "Nothing was changed: a table or view outside this list "
                    "depends on these tables."
                )
            }
        return {
            "response": (
                f"The operation failed ({type(exc).__name__}) and nothing "
                "was changed. Check the server log for details."
            )
        }

    verb = "Emptied" if mode == "data" else "Dropped"
    response = f"Done. {verb} {len(tables)} tables: {', '.join(tables)}."
    if refresh_schema_state():
        response += " I've refreshed the schema."
    return {"response": response}


_DROP_VERBS = {"delete", "drop", "remove", "erase", "destroy"}
_DROP_ROW_WORDS = {
    "data", "row", "rows", "record", "records", "entry", "entries", "where", "older",
    "newer", "than", "before", "after", "duplicate", "duplicates", "only",
    "column", "columns", "value", "values", "chat", "chats", "conversation",
    "conversations", "history",
}
_DROP_QUESTION_STARTS = {
    "how", "what", "why", "when", "which", "explain", "should", "is", "are",
    "does",
}
_DROP_STOP_WORDS = {
    "the", "a", "an", "please", "pls", "from", "my", "our", "in", "of", "to",
    "database", "db", "i", "want", "you", "can", "could", "would", "now",
    "it", "this", "that", "and", "also", "for", "me", "just", "completely",
}
_DROP_EXPLICIT_WORDS = {"table", "tables", "schema", "schemas", "structure", "drop"}
_DROP_EXCEPT_RE = re.compile(
    r"\b(?:except|excluding|besides|apart from|other than|but not|but keep|and keep|keep)\b"
)
_DROP_ALL_RE = re.compile(
    r"\b(?:all|every|each|entire|whole|complete)\b(?: \w+){0,3} "
    r"(?:tables?|schemas?|database)\b"
    r"|\b(?:schemas?|database)\b"
)
_DROP_DATA_SUFFIX_RE = re.compile(
    r"\b(?:and|with|along with|plus) (?:all |any |every )?"
    r"(?:its |their |the |of its |of their )?"
    r"(?:data|records|rows|contents?|entries)\b"
)


def _visible_schema_or_empty():
    try:
        return permission_service.filter_schema(discover_schema())
    except Exception:
        logger.exception("Could not discover schema for drop-table routing")
        return {}


def table_drop_request(question: str, schema_loader=None):
    """Classify a request that removes whole tables (structure AND data).

    Returns {"mode": "drop"} when the request clearly asks to delete tables
    or the schema, {"mode": "ambiguous"} when it names a table with a delete
    verb but doesn't say rows or table, and None for anything else (row
    deletes, questions, other requests).
    """
    text = " ".join(re.findall(r"[a-z0-9]+", str(question).casefold()))
    if (
        not text
        or text.split()[0] in _DROP_QUESTION_STARTS
        or _DROP_NEGATION_RE.search(text)
    ):
        return None
    text = _DROP_DATA_SUFFIX_RE.sub(" ", text)
    words = set(text.split())
    if not words & _DROP_VERBS:
        return None
    if words & _DROP_ROW_WORDS:
        rest = f" {text} "
        for table_name in (schema_loader() if schema_loader else {}):
            name = " ".join(re.findall(r"[a-z0-9]+", table_name.rsplit(".", 1)[-1].casefold()))
            rest = rest.replace(f" {name} ", " ")
        if set(rest.split()) & _DROP_ROW_WORDS:
            return None
    if words & _DROP_EXPLICIT_WORDS or _DROP_ALL_RE.search(text):
        return {"mode": "drop"}
    if schema_loader is None:
        return None
    schema = schema_loader()
    matched = _match_tables_by_name(text, schema) if schema else {}
    if not matched:
        return None
    name_tokens = set()
    for table_name in matched:
        for token in re.findall(r"[a-z0-9]+", table_name.rsplit(".", 1)[-1].casefold()):
            name_tokens.update({token, token + "s", token.rstrip("s")})
    if not words - _DROP_VERBS - _DROP_STOP_WORDS - name_tokens:
        return {"mode": "ambiguous"}
    return None


def drop_tables_node(state: AgentState):
    """Drops whole tables (structure + data) after the user approves."""
    from sqlalchemy import text as sql_text

    question = state["question"]
    try:
        visible = permission_service.filter_schema(
            discover_schema(force_refresh=True)
        )
    except Exception:
        logger.exception("Could not discover schema for table drop")
        return {
            "response": "I couldn't read the database, so nothing was changed."
        }
    if not visible:
        return {"response": "There are no tables I can see or modify."}

    request = table_drop_request(question, lambda: visible) or {}
    normalized = " ".join(re.findall(r"[a-z0-9]+", question.casefold()))
    words = set(normalized.split())
    parts = _DROP_EXCEPT_RE.split(normalized, maxsplit=1)
    head = parts[0]
    excluded = (
        _match_tables_by_name(parts[1], visible) if len(parts) > 1 else {}
    )
    named = _match_tables_by_name(head, visible)

    if request.get("mode") == "ambiguous" and named:
        names = ", ".join(sorted(named))
        return {
            "response": (
                f"Do you want to delete only the rows in {names} and keep "
                "the table, or drop the whole table permanently (its "
                "structure and all its data)? Say \"delete the "
                f"{sorted(named)[0].rsplit('.', 1)[-1]} table\" to remove it, "
                "or \"delete all rows from it\" to keep the table."
            )
        }

    if named:
        targets = sorted(table for table in named if table not in excluded)
    elif _DROP_ALL_RE.search(head):
        targets = sorted(table for table in visible if table not in excluded)
    elif len(visible) == 1 and "table" in words and not words - _DROP_VERBS - _DROP_STOP_WORDS - {"table"}:
        targets = list(visible)
    else:
        return {
            "response": (
                "Which table should I drop? These are the tables I can see: "
                + ", ".join(sorted(visible))
                + ". Nothing was changed."
            )
        }
    if not targets:
        return {"response": "No tables matched, so nothing was changed."}

    blocked = [
        table
        for table in targets
        if not permission_service.validate_write(
            {"action": "drop_table", "table": table},
            user_id=state.get("user_id"),
        )["allowed"]
    ]
    if blocked:
        return {
            "response": (
                f"I can't drop: {', '.join(blocked)}. Nothing was changed."
            )
        }

    cascade = "cascade" in words
    quoted_tables = [
        ".".join(_quote_pg_identifier(part) for part in table.split(".", 1))
        for table in targets
    ]
    sql = f"DROP TABLE {', '.join(quoted_tables)}{' CASCADE' if cascade else ''};"

    estimated_rows = 0
    try:
        from database.connection import engine as read_engine

        with read_engine.connect() as conn:
            for quoted_table in quoted_tables:
                estimated_rows += conn.execute(
                    sql_text(f"SELECT COUNT(*) FROM {quoted_table}")
                ).scalar() or 0
    except Exception:
        logger.exception("Could not count rows before dropping tables")
        estimated_rows = None

    decision = interrupt(
        {
            "type": "write_approval",
            "action": "drop_table",
            "table": (
                targets[0]
                if len(targets) == 1
                else f"{len(targets)} TABLES ({', '.join(targets)})"
            ),
            "tables": targets,
            "estimated_rows": estimated_rows,
            "cascade": cascade,
            "explanation": (
                "PERMANENTLY drops the listed tables, their structure and "
                "all their data."
            ),
            "sql": sql,
        }
    )
    if not (isinstance(decision, dict) and decision.get("approved") is True):
        return {"response": "Cancelled. No tables were deleted."}

    try:
        result = schema_cleanup_agent.drop_tables(
            targets,
            cascade=cascade,
            user_id=state.get("user_id"),
        )
    except ValueError as exc:
        message = str(exc)
        if "depend" in message.lower() and not cascade:
            message += (
                " To remove it together with the dependent objects, ask "
                "again and add the word \"cascade\"."
            )
        return {"response": message}
    except Exception:
        logger.exception("Table drop failed")
        return {
            "response": (
                "The delete failed and nothing was changed. Check the "
                "server log for details."
            )
        }

    dropped = result["dropped"]
    response = (
        f"Done. Permanently dropped {len(dropped)} "
        f"table{'s' if len(dropped) != 1 else ''} (structure and data): "
        f"{', '.join(dropped)}."
    )
    if result["skipped"]:
        response += " Skipped: " + "; ".join(
            f"{item['table']} ({item['reason']})" for item in result["skipped"]
        )
    refresh_schema_state()
    remaining = len(result["tables"])
    response += (
        f" I've refreshed the schema; {remaining} "
        f"table{'s' if remaining != 1 else ''} "
        f"{'remains' if remaining == 1 else 'remain'}."
    )
    return {"response": response}


_NAMED_READ_EXTRA_WORDS = {
    "column", "columns", "field", "fields", "row", "rows", "record", "records",
    "detail", "details", "information", "info", "everything", "entire",
    "whole", "full", "complete", "each", "every", "all", "table", "tables",
    "data", "content", "contents", "value", "values", "entries", "entry",
}
_NAMED_READ_BLOCKED_WORDS = {
    "insert", "update", "add", "change", "set", "rename", "create", "alter",
    "modify", "edit", "upload", "import",
}


def named_tables_data_request(question: str, schema_loader):
    """Plain "show the X table" requests: returns the matching table names.

    Anything with extra content (filters, sorting, counts, a column list,
    limits, ...) returns None so the normal SQL agent handles it.
    """
    text = " ".join(re.findall(r"[a-z0-9]+", str(question).casefold()))
    words = set(text.split())
    if not words & _ALL_TABLES_VERBS or words & _ANALYTIC_WORDS:
        return None
    if words & _DROP_VERBS or words & _NAMED_READ_BLOCKED_WORDS:
        return None
    schema = schema_loader()
    matched = _match_tables_by_name(text, schema) if schema else {}
    if not matched:
        generic = _ALL_TABLES_VERBS | _ALL_TABLES_FILLER | _NAMED_READ_EXTRA_WORDS
        if schema and words & {"data", "records", "rows"} and not words - generic:
            return sorted(schema)
        return None
    name_tokens = set()
    for table_name in matched:
        for token in re.findall(r"[a-z0-9]+", table_name.rsplit(".", 1)[-1].casefold()):
            name_tokens.update({token, token + "s", token.rstrip("s")})
    leftover = (
        words
        - _ALL_TABLES_VERBS
        - _ALL_TABLES_FILLER
        - _NAMED_READ_EXTRA_WORDS
        - name_tokens
    )
    return sorted(matched) if not leftover else None


def table_names_node(state: AgentState):
    try:
        full_schema = permission_service.filter_schema(discover_schema())
    except Exception:
        logger.exception("Could not discover table names")
        return {
            "response": "I couldn't access the connected database to list table names.",
        }

    table_names = sorted(full_schema)
    if not table_names:
        return {
            "response": "No tables are currently available in the connected database.",
        }

    rows = []
    for table_name in table_names:
        schema_name, short_table = (
            table_name.split(".", 1)
            if "." in table_name
            else ("", table_name)
        )
        columns = full_schema[table_name].get("columns", [])
        column_summary = ", ".join(
            f"{column['name']} ({column['type']})"
            for column in columns
        ) or "No columns"
        rows.append(
            {
                "schema": schema_name,
                "table": short_table,
                "column_count": len(columns),
                "columns": column_summary,
            }
        )

    return {
        "response": (
            f"Your database has {len(table_names)} "
            f"{'table' if len(table_names) == 1 else 'tables'}: "
            + ", ".join(table_names)
            + ". The table below lists the columns of each one."
        ),
        "database_result": {
            "columns": ["schema", "table", "column_count", "columns"],
            "rows": rows,
            "row_count": len(rows),
        },
    }


def _match_tables_by_name(question: str, schema: dict):
    tokens = set(re.findall(r"[a-z0-9]+", question.casefold()))
    variants = set(tokens)
    for token in tokens:
        if len(token) > 3 and token.endswith("ies"):
            variants.add(token[:-3] + "y")
        if len(token) > 3 and token.endswith("s"):
            variants.add(token[:-1])
        else:
            variants.add(token + "s")
            if token.endswith("y"):
                variants.add(token[:-1] + "ies")

    generic_words = {
        "data", "table", "tables", "record", "records", "row", "rows",
        "show", "list", "all", "info", "details",
    }
    matched = {}
    for table_name, details in schema.items():
        short_name = table_name.rsplit(".", 1)[-1].casefold()
        parts = set(re.findall(r"[a-z0-9]+", short_name))
        if short_name in generic_words:
            continue
        if short_name in variants or (parts and parts <= variants):
            matched[table_name] = details
    return matched


def schema_node(state: AgentState):
    try:
        visible_schema = permission_service.filter_schema(discover_schema())
    except Exception:
        logger.exception("Could not discover schema for table matching")
        visible_schema = {}
    schema = _match_tables_by_name(state["question"], visible_schema)
    data_gap = ""
    if not schema:
        previous = {
            name: details for name, details in visible_schema.items()
            if {name, name.rsplit(".", 1)[-1]} & set(state.get("last_tables") or [])
        }
        try:
            found = permission_service.filter_schema(
                schema_agent.run(
                    question=state["question"],
                    context=state.get("conversation_context", ""),
                )
            )
        except Exception:
            logger.exception("Table search failed")
            found = {}
        refers_back = re.search(
            r"\b(it|its|that|those|these|them|same|again|previous|above|there|sort|filter|chart|graph)\b",
            state["question"].casefold(),
        )
        schema = {**previous, **found} if (refers_back or not found) else found
    if len(visible_schema) == 1 and state.get("intent", {}).get("action") != "schema_advice":
        schema = dict(visible_schema)
    if not schema and state.get("intent", {}).get("action") == "schema_advice":
        return {
            "schema": {},
            "unsupported_request": "",
            "intent": {**state["intent"], "action": "business_chat"},
        }
    if not schema:
        if visible_schema:
            data_gap = (
                "I couldn't find a table that matches that. These are the "
                "tables I can see: "
                + ", ".join(sorted(visible_schema))
                + ". Which one would you like to look at?"
            )
        else:
            data_gap = (
                "I can't see any tables in the connected database. "
                "Please check that DATABASE_URL points to the right "
                "database and that DATAMIND_ALLOWED_TABLES or "
                "DATAMIND_DENIED_TABLES is not hiding your tables."
            )
    else:
        question_terms = set(re.findall(r"[a-z]+", state["question"].casefold()))
        if question_terms & _FINANCIAL_QUESTION_WORDS and visible_schema:
            for table_name in _financial_tables(visible_schema):
                if len(schema) >= 12:
                    break
                schema.setdefault(table_name, visible_schema[table_name])
    return {
        "schema": schema,
        "unsupported_request": data_gap,
    }


_RENAME_TABLE_REQUEST = re.compile(
    r"^\s*(?:please\s+|can you\s+|could you\s+)?(?:rename|change)\s+(?:the\s+|my\s+)?"
    r"(?:table\s+name\s+(?:of|from)\s+|name\s+of\s+(?:the\s+)?table\s+|table\s+)"
    r"(?:the\s+)?[\w.]+(?:\s+table)?\s+(?:into|to|as)\s+[\w.]+[\s.!?]*$",
    re.IGNORECASE,
)


def query_node(state: AgentState):

    result = query_agent.run(
        state["question"],
        state.get("conversation_context", ""),
    )
    data_gap = ""
    action = result.action
    tables = sorted(_visible_schema_or_empty()) if result.clarification_needed else []
    if len(tables) == 1 and "table" in str(result.clarification_question).casefold():
        result = query_agent.run(
            f"{state['question']} (the table is {tables[0]}, the only one in the database)",
            state.get("conversation_context", ""),
        )
        action = result.action
    if _RENAME_TABLE_REQUEST.match(state["question"]):
        action = "rename_table"
        result.clarification_needed = False
    if is_in_scope_conversation(state["question"]):
        action = "conversational"
        result.clarification_needed = False
    if action == "conversational" and not is_in_scope_conversation(
        state["question"]
    ):
        action = "out_of_scope"
    if action == "out_of_scope":
        data_gap = (
            "That one is outside what I can help with. I'm here for your "
            "connected data: I can look things up, calculate totals, draw "
            "charts, or update records for you. What would you like to do "
            "with your data?"
        )

    intent = result.model_dump(mode="json")
    intent["action"] = action
    return {
        "intent": intent,
        "unsupported_request": data_gap,
        "clarification": (
            (
                result.clarification_question
                or "Please clarify your data question."
            )
            if result.clarification_needed
            else ""
        )
    }


def route_after_query(state: AgentState):

    if state.get("unsupported_request"):
        return "unsupported"

    if state.get("clarification"):
        return "clarification"

    if state["intent"]["action"] == "conversational":
        return "conversational"

    if state["intent"]["action"] == "business_chat":
        return "business_chat"

    if state["intent"]["action"] == "out_of_scope":
        return "unsupported"

    return "schema"


def clarification_node(state: AgentState):

    return {}


def route_after_schema(state: AgentState):
    if state.get("unsupported_request"):
        return "unsupported"
    if state["intent"]["action"] == "business_chat":
        return "business_chat"
    if state["intent"]["action"] == "schema_advice":
        return "schema_response"
    if state["intent"]["action"] == "read":
        return "query_plan"
    return "write_plan"


def unsupported_request_node(state: AgentState):

    return {
        "response": state["unsupported_request"]
    }


def conversational_node(state: AgentState):

    response = conversational_agent.run(
        question=state["question"],
        context=state.get("conversation_context", ""),
    )
    return {
        "response": response
    }


def business_chat_node(state: AgentState):
    return {
        "response": business_chat_agent.run(
            question=state["question"],
            context=state.get("conversation_context", ""),
        )
    }


def schema_response_node(state: AgentState):
    return {
        "response": schema_response_agent.run(
            question=state["question"],
            schema=state["schema"],
        )
    }


def query_plan_node(state: AgentState):
    plan = query_planning_agent.run(
        question=state["question"],
        intent=state["intent"],
        context=state.get("conversation_context", ""),
    )
    clarification = ""
    if plan.needs_clarification:
        clarification = (
            plan.clarification_question
            or "Please clarify your data question."
        )
    return {
        "execution_plan": plan.model_dump(mode="json"),
        "clarification": clarification,
    }


def route_after_query_plan(state: AgentState):
    return "clarification" if state.get("clarification") else "sql"


def sql_node(state: AgentState):

    # Always pass the discovered, permission-filtered metadata (including
    # schema-qualified relation names and object types) into SQL generation.
    schema = state.get("schema") or permission_service.filter_schema(discover_schema())
    previous_sql = state.get("sql", "")
    result = sql_agent.run(
        question=state["question"],
        intent=state["intent"],
        schema=schema,
        context="\n".join(filter(None, [state.get("conversation_context", ""),
                                    state.get("financial_plan", {}).get("hint", "")])),
        previous_sql=previous_sql,
        correction_feedback=state.get("sql_error", ""),
        execution_plan=state.get("execution_plan", {}),
    )

    # A retry must make progress. Re-running an identical statement wastes
    # attempts and can loop on deterministic parser/catalog failures.
    normalise = lambda value: re.sub(r"\s+", " ", str(value or "")).strip().rstrip(";").casefold()
    if previous_sql and normalise(result.sql) == normalise(previous_sql):
        return {
            "sql": previous_sql,
            "sql_error": (
                "SQL generation repeated the same failed query. "
                "No database execution was attempted; please clarify the table or columns."
            ),
            "sql_attempts": MAX_SQL_ATTEMPTS,
        }
    return {
        "schema": schema,
        "sql": result.sql,
        "sql_explanation": result.explanation,
        "sql_attempts": state.get("sql_attempts", 0) + 1,
        "sql_error": "",
    }


def write_plan_node(state: AgentState):
    try:
        result = write_agent.run(
            question=state["question"],
            intent=state["intent"],
            schema=state["schema"],
            context=state.get("conversation_context", ""),
        )
    except Exception as exc:
        action = state["intent"]["action"]
        return {
            "clarification": (
                f"I couldn't prepare a safe {action} operation: {exc} "
                "Please restate the table, filters, and values. "
                "No changes were made."
            )
        }
    plan = result.model_dump(mode="json")
    permission = permission_service.validate_write(
        plan,
        user_id=state.get("user_id"),
    )
    if not permission["allowed"]:
        return {
            "permission_status": permission,
            "unsupported_request": permission["reason"],
        }
    try:
        preview = prepare_write_operation(
            plan,
            state["schema"],
            expected_action=state["intent"]["action"],
        )
    except ValueError as exc:
        action = state["intent"]["action"]
        clarifications = {
            "insert": "Specify the table and values to insert.",
            "update": (
                "Specify a filter for the records and the new values to set."
            ),
            "delete": (
                "Specify a filter that identifies the records to delete; "
                "a delete does not need replacement values."
            ),
            "rename_column": (
                "Specify the table, the current column name, and the new column name."
            ),
            "rename_table": "Specify the current table name and the new table name.",
            "drop_table": "Specify the exact table you want to permanently drop.",
        }
        return {
            "clarification": (
                f"I couldn't prepare a safe {action} operation: {exc} "
                f"{clarifications[action]} No changes were made."
            )
        }
    preview = dict(preview)
    preview.setdefault("sql_hash", hash_sql(preview.get("sql", "")))
    return {
        "write_plan": plan,
        "write_preview": preview,
    }


def route_after_write_plan(state: AgentState):

    if state.get("unsupported_request"):
        return "unsupported"
    return "clarification" if state.get("clarification") else "approval"


def write_approval_node(state: AgentState):

    decision = interrupt(
        {
            "type": "write_approval",
            **state["write_preview"],
        }
    )
    return {
        "write_approved": (
            isinstance(decision, dict)
            and decision.get("approved") is True
        )
    }


def route_after_write_approval(state: AgentState):

    return "execute" if state.get("write_approved") else "cancel"


def execute_write_node(state: AgentState):
    try:
        permission = permission_service.validate_write(
            state["write_plan"],
            user_id=state.get("user_id"),
        )
        if not permission["allowed"]:
            raise RuntimeError(permission["reason"])

        approved_sql_hash = (
            state["write_preview"].get("sql_hash")
            or hash_sql(state["write_preview"].get("sql", ""))
        )
        result = execute_write_operation(
            state["write_plan"],
            state["schema"],
            bind=write_engine,
            expected_action=state["intent"]["action"],
            expected_sql_hash=approved_sql_hash,
        )
    except (RuntimeError, ValueError) as exc:
        logger.exception("Approved write could not be executed")
        return {
            "write_result": {
                "action": state.get("intent", {}).get("action", ""),
                "table": state.get("write_preview", {}).get("table", ""),
                "error": str(exc),
            }
        }
    return {
        "write_result": result,
    }


def write_complete_node(state: AgentState):

    result = state["write_result"]
    if result.get("error"):
        return {
            "response": (
                "The approved operation could not be completed: "
                f"{result['error']} No database changes were made."
            )
        }
    action_labels = {
        "insert": "Insert",
        "update": "Update",
        "delete": "Delete",
        "rename_column": "Rename column",
        "rename_table": "Rename table",
        "drop_table": "Drop table",
    }
    action = result.get("action")
    if action not in action_labels:
        return {
            "response": "The database operation finished without a recognized result."
        }
    done_phrases = {
        "insert": "I've added the new row to",
        "update": "I've updated the records in",
        "delete": "I've deleted the matching records from",
        "rename_column": "I've renamed the column in",
        "rename_table": "I've renamed the table",
        "drop_table": "I've dropped the table",
    }
    response = f"Done! {done_phrases[action]} {result['table']}."
    if action == "rename_table":
        new_name = state.get("write_preview", {}).get("new_table", "")
        response = f"Done! I've renamed the table {result['table']} to {new_name}."
    affected_rows = result.get("affected_rows")
    if affected_rows is not None:
        response += (
            f" That affected {affected_rows} "
            f"{'row' if affected_rows == 1 else 'rows'}."
        )
    if action in {"drop_table", "rename_column", "rename_table"} and refresh_schema_state():
        response += " I've refreshed the schema."
    logger.info(
        "Database mutation completed: action=%s table=%s affected_rows=%s",
        result["action"],
        result["table"],
        affected_rows,
    )
    return {"response": response}


def write_cancelled_node(state: AgentState):

    return {
        "response": (
            "No problem, I cancelled that. Nothing in your database was "
            "changed."
        )
    }


def validation_node(state: AgentState):

    try:
        result = validation_agent.run(
            state["sql"],
            schema=state.get("schema"),
        )
        problem = sql_violations(result["sql"], state.get("question", ""))
        if problem:
            raise ValueError(problem)
    except ValueError as exc:
        recovery = error_recovery_agent.recover(
            exc,
            sql_attempts=state.get("sql_attempts", 0),
            max_attempts=MAX_SQL_ATTEMPTS,
        )
        return {
            "sql_error": str(exc),
            "error_details": recovery,
        }

    return {
        "validation": result,
        "sql": result["sql"],
        "sql_error": "",
    }


def permission_node(state: AgentState):
    status = permission_service.validate_read(
        state["sql"],
        schema=state.get("schema"),
        user_id=state.get("user_id"),
    )
    allowed = bool(status.get("allowed"))
    reason = status.get("reason", "")
    return {
        "permission_status": status,
        "unsupported_request": "" if allowed else reason,
        "sql_error": "",
    }


def _confirm_reads_enabled():
    return os.getenv("DATAMIND_CONFIRM_READS", "true").strip().casefold() == "true"


def read_approval_node(state: AgentState):
    sql = state["sql"]
    sql_hash = hash_sql(sql)
    preview = {
        "action": "read",
        "tables": list(state.get("permission_status", {}).get("tables", [])),
        "sql": sql,
        "sql_hash": sql_hash,
        "explanation": state.get("sql_explanation", ""),
    }
    decision = interrupt(
        {
            "type": "read_approval",
            **preview,
        }
    )
    approved = isinstance(decision, dict) and decision.get("approved") is True
    if approved:
        status = permission_service.validate_read(
            sql,
            schema=state.get("schema"),
            user_id=state.get("user_id"),
        )
        if not status.get("allowed"):
            return {
                "read_preview": preview,
                "read_approved": False,
                "permission_status": status,
                "unsupported_request": status.get(
                    "reason",
                    "Query is not permitted.",
                ),
            }
        if not hmac.compare_digest(hash_sql(state["sql"]), sql_hash):
            return {
                "read_preview": preview,
                "read_approved": False,
                "unsupported_request": (
                    "The approved query changed after approval. "
                    "No database query was executed."
                ),
            }
    return {
        "read_preview": preview,
        "read_approved": approved,
    }


def route_after_read_approval(state: AgentState):
    if state.get("unsupported_request"):
        return "denied"
    return "execute" if state.get("read_approved") else "cancel"


def read_cancelled_node(state: AgentState):
    return {
        "response": "No problem, I cancelled that. I didn't run any query on your database."
    }


def route_after_permission(state: AgentState):
    if not state["permission_status"].get("allowed"):
        return "denied"
    if state.get("skip_confirm") or not _confirm_reads_enabled():
        return "continue"
    return "approval"


def route_after_sql_check(state: AgentState):

    if not state.get("sql_error"):
        return "continue"

    if state.get("sql_attempts", 0) < MAX_SQL_ATTEMPTS:
        return "retry"

    return "failed"


def database_node(state: AgentState):

    try:
        result = database_agent.run(state["sql"])
    except RuntimeError as exc:
        if not rewrite_can_help(exc):
            reason = read_failure_reason(exc, "the table", read_only_engine.url.username)
            return {
                "sql_error": safe_feedback(exc),
                "sql_attempts": MAX_SQL_ATTEMPTS,
                "error_details": {"final": f"I couldn't run the query: {reason}"},
            }
        attempts = state.get("sql_attempts", 0)
        recovery = error_recovery_agent.recover(
            exc,
            sql_attempts=attempts,
            max_attempts=MAX_SQL_ATTEMPTS,
        )
        return {
            "sql_error": safe_feedback(exc),
            "error_details": recovery,
        }

    return {
        "database_result": result,
        "sql_error": "",
    }


def sql_failed_node(state: AgentState):
    details = state.get("error_details") or {}
    guidance = details.get(
        "guidance",
        "Please refine your question and try again.",
    )
    if details.get("final"):
        return {"answer": details["final"]}
    last_error = str(state.get("sql_error") or "").strip()[:300]
    return {
        "sql": "",
        "answer": (
            "I tried "
            f"{state.get('sql_attempts', 0)} times but couldn't build a "
            "working query for that. "
            f"{guidance} You could also tell me which table and columns "
            "to use, and I'll try again."
            + (f"\nLast problem: {last_error}" if last_error else "")
        )
    }


def analytics_node(state: AgentState):

    metric = state["intent"].get("metric")

    if state["database_result"].get("truncated"):
        return {"analytics_result": {"metrics": {}, "message": "Totals are omitted because the result was cut off."}}

    result = analytics_agent.run(
        state["database_result"],
        metric,
        include_summary=state["intent"].get("wants_summary", False),
    )

    return {
        "analytics_result": {
            "message": result.get("message", ""),
            "metrics": result.get("metrics", {}),
        }
    }


def verification_node(state: AgentState):
    analytics_result = dict(state.get("analytics_result") or {})
    status = result_verification_agent.run(
        database_result=state["database_result"],
        analytics_result=analytics_result,
        intent=state["intent"],
    )
    if not status.get("verified"):
        analytics_result = {
            **analytics_result,
            "metrics": {},
            "message": (
                "The local summary could not be verified, so totals were "
                "omitted. The retrieved rows are shown below."
            ),
        }
    return {
        "verification_status": status,
        "analytics_result": analytics_result,
    }


def _infer_chart_type(question, intent):
    text = " ".join(
        re.findall(r"[a-z0-9]+", f"{question} {intent.get('operation', '')}".casefold())
    )
    for words, chart_type in (
        (("donut", "doughnut"), "donut"), (("pie",), "pie"), (("histogram",), "histogram"),
        (("scatter",), "scatter"), (("area",), "area"), (("horizontal",), "hbar"),
        (("line chart", "line graph"), "line"), (("bar chart", "bar graph"), "bar"),
    ):
        asked = " ".join(re.findall(r"[a-z0-9]+", question.casefold()))
        if any(f" {word} " in f" {asked} " for word in words):
            return chart_type
    if any(term in text for term in ("pie", "share", "distribution", "proportion")):
        return "pie"
    if any(
        term in text
        for term in ("trend", "over time", "line", "monthly", "daily", "yearly")
    ):
        return "line"
    return "bar"


def visualization_node(state: AgentState):
    if not state["intent"].get("wants_visualization", False):
        return {
            "chart_path": ""
        }

    data = pd.DataFrame(state.get("database_result", {}).get("rows", []))

    if data.empty or len(data.columns) < 2 or len(data) < 2:
        return {
            "chart_path": ""
        }

    numeric_columns = []
    for column in data.columns:
        numeric_values = pd.to_numeric(
            data[column],
            errors="coerce"
        )
        if numeric_values.notna().any():
            data[column] = numeric_values
            numeric_columns.append(column)

    if not numeric_columns:
        return {
            "chart_path": ""
        }

    dimensions = [
        column
        for column in data.columns
        if column not in numeric_columns
    ]
    if dimensions:
        x = dimensions[0]
        y = numeric_columns[0]
    elif len(numeric_columns) > 1:
        x, y = numeric_columns[:2]
    else:
        return {
            "chart_path": ""
        }

    chart_type = _infer_chart_type(state.get("question", ""), state["intent"])
    if chart_type == "scatter":
        if len(numeric_columns) > 1:
            x, y = numeric_columns[:2]
        else:
            chart_type = "bar"

    if len(data) > 50 and chart_type not in ("scatter", "histogram"):
        data = (
            data.nlargest(50, y)
            if y in numeric_columns
            else data.head(50)
        )

    thread_id = state.get("conversation_id") or "chat"
    output_path = (
        visualization_agent.output_dir
        / "chat_charts"
        / f"{thread_id}-{uuid4().hex}.html"
    )
    try:
        path = visualization_agent.run(
            data=data,
            chart_type=chart_type,
            x=x,
            y=y,
            output_path=output_path,
        )
    except Exception:
        logger.exception("Could not generate a chart for the query result")
        return {
            "chart_path": ""
        }

    return {
        "chart_path": path or ""
    }


def route_after_analytics(state: AgentState):
    return (
        "visualization"
        if state["intent"].get("wants_visualization", False)
        else "answer"
    )


def suggest_filter_values(state: AgentState):

    tree = sqlglot.parse_one(
        state["sql"],
        read=db.SQLGLOT
    )
    where = tree.args.get("where")
    tables = list(tree.find_all(exp.Table))
    if where is None or len(tables) != 1:
        return ""

    table = tables[0]
    table_key = (
        f"{table.db}.{table.name}"
        if table.db
        else table.name
    )
    schema = state["schema"]
    if table_key not in schema:
        matches = [
            name
            for name in schema
            if name.casefold().endswith(f".{table.name.casefold()}")
            or name.casefold() == table.name.casefold()
        ]
        if len(matches) != 1:
            return ""
        table_key = matches[0]

    table_details = schema[table_key]
    columns = {
        column["name"].casefold(): column
        for column in table_details["columns"]
    }

    for reference in where.find_all(exp.Column):
        column = columns.get(reference.name.casefold())
        if column is None:
            continue

        column_type = column["type"].casefold()
        if not any(
            kind in column_type
            for kind in ("text", "char", "varchar", "enum", "citext")
        ):
            continue

        def quote_identifier(identifier):
            return '"' + identifier.replace('"', '""') + '"'

        qualified_table = ".".join(
            quote_identifier(part)
            for part in table_key.split(".", 1)
        )
        quoted_column = quote_identifier(column["name"])
        distinct_query = (
            f"SELECT DISTINCT {quoted_column} "
            f"FROM {qualified_table} "
            f"WHERE {quoted_column} IS NOT NULL "
            f"ORDER BY {quoted_column} "
            "LIMIT 25"
        )
        try:
            values_result = database_agent.run(distinct_query)
        except RuntimeError:
            logger.exception("Could not load filter value suggestions")
            continue
        values = [
            row[column["name"]]
            for row in values_result["rows"]
            if row[column["name"]] is not None
        ]
        if not values:
            continue

        displayed_values = ", ".join(
            f'"{str(value)[:80]}"'
            for value in values
        )
        suffix = (
            " Additional matching values may exist."
            if len(values) >= 25
            else ""
        )
        return (
            f"No rows matched the filter on {column['name']}. "
            f"Example values include: {displayed_values}.{suffix} "
            "Try asking again with an exact value."
        )

    return ""


def answer_node(state: AgentState):

    database_result = state["database_result"]
    rows = database_result.get("rows", [])
    row_count = database_result.get("row_count", len(rows))

    if database_result.get("truncated"):
        return {"answer": f"Only the first {len(rows):,} rows are shown; the query returned more. "
                          "Add a filter or ask for a grouped total."}

    if not rows:
        filter_suggestion = suggest_filter_values(state)
        if filter_suggestion:
            return {
                "answer": filter_suggestion
            }
        return {
            "answer": (
                "I checked your data, but nothing matches that request. "
                "If you like, I can try again with different filters or a "
                "different time period."
            )
        }

    answer = answer_agent.run(
        row_count=row_count,
        rows=rows,
        metrics=state["analytics_result"].get("metrics", {}),
        analytics_message=state["analytics_result"].get("message", ""),
        question=state["question"],
    )
    financial_plan = state.get("financial_plan") or {}
    sources = financial_plan.get("financial_sources") or {}
    gaps = financial_plan.get("financial_gaps") or {}
    if financial_plan.get("financial_overview"):
        if sources:
            answer += "\n\nCalculated from PostgreSQL columns: " + "; ".join(
                f"{role.replace('_', ' ')} = {column}" for role, column in sources.items()
            ) + "."
        if gaps:
            answer += "\n\nNot calculated (insufficient or ambiguous data): " + "; ".join(
                f"{role.replace('_', ' ')} — {reason}" for role, reason in gaps.items()
            ) + "."
        answer += "\nGross profit = revenue - COGS; net profit = gross profit - operating expenses."
        answer += "\nMissing measures are not treated as zero."
    return {"answer": answer}


def build_workflow():

    workflow = StateGraph(AgentState)

    workflow.add_node("route", begin_request_node)
    workflow.add_node("greeting", greeting_node)
    workflow.add_node("table_names", table_names_node)
    workflow.add_node("all_tables_data", all_tables_data_node)
    workflow.add_node("named_tables_data", named_tables_data_node)
    workflow.add_node("all_tables_wipe", all_tables_wipe_node)
    workflow.add_node("drop_tables", drop_tables_node)
    workflow.add_node("schema", schema_node)
    workflow.add_node("query", query_node)
    workflow.add_node("clarification", clarification_node)
    workflow.add_node("unsupported_request", unsupported_request_node)
    workflow.add_node("conversational", conversational_node)
    workflow.add_node("business_chat", business_chat_node)
    workflow.add_node("schema_response", schema_response_node)
    workflow.add_node("query_plan", query_plan_node)
    workflow.add_node("sql", sql_node)
    workflow.add_node("financial", financial_node)
    workflow.add_conditional_edges("financial", route_after_financial, {
        "unsupported": "unsupported_request", "clarification": "clarification",
        "validation": "validation", "query_plan": "query_plan"})
    workflow.add_node("write_plan", write_plan_node)
    workflow.add_node("write_approval", write_approval_node)
    workflow.add_node("execute_write", execute_write_node)
    workflow.add_node("write_complete", write_complete_node)
    workflow.add_node("write_cancelled", write_cancelled_node)
    workflow.add_node("validation", validation_node)
    workflow.add_node("database", database_node)
    workflow.add_node("permission", permission_node)
    workflow.add_node("read_approval", read_approval_node)
    workflow.add_node("read_cancelled", read_cancelled_node)
    workflow.add_node("sql_failed", sql_failed_node)
    workflow.add_node("analytics", analytics_node)
    workflow.add_node("verification", verification_node)
    workflow.add_node("visualization", visualization_node)
    workflow.add_node("answer", answer_node)

    workflow.set_entry_point("route")

    workflow.add_conditional_edges(
        "route",
        route_question,
        {
            "blocked_sql": "blocked_sql",
            "greeting": "greeting",
            "query": "query",
            "table_names": "table_names",
            "all_tables_data": "all_tables_data",
            "named_tables_data": "named_tables_data",
            "all_tables_wipe": "all_tables_wipe",
            "drop_tables": "drop_tables",
            "insights": "insights",
            "analyse_tables": "analyse_tables",
        }
    )

    workflow.add_node("blocked_sql", blocked_sql_node)
    workflow.add_edge("blocked_sql", END)
    workflow.add_edge("greeting", END)
    workflow.add_edge("table_names", END)
    workflow.add_edge("all_tables_data", END)
    workflow.add_edge("named_tables_data", END)
    workflow.add_edge("all_tables_wipe", END)
    workflow.add_edge("drop_tables", END)
    workflow.add_node("insights", insights_node)
    workflow.add_edge("insights", END)
    workflow.add_node("analyse_tables", analyse_tables_node)
    workflow.add_edge("analyse_tables", END)

    workflow.add_conditional_edges(
        "query",
        route_after_query,
        {
            "unsupported": "unsupported_request",
            "clarification": "clarification",
            "conversational": "conversational",
            "business_chat": "business_chat",
            "schema": "schema",
        }
    )

    workflow.add_conditional_edges(
        "schema",
        route_after_schema,
        {
            "unsupported": "unsupported_request",
            "schema_response": "schema_response",
            "business_chat": "business_chat",
            "query_plan": "financial",
            "write_plan": "write_plan",
        },
    )

    workflow.add_edge("clarification", END)
    workflow.add_edge("unsupported_request", END)
    workflow.add_edge("conversational", END)
    workflow.add_edge("business_chat", END)
    workflow.add_edge("schema_response", END)
    workflow.add_conditional_edges(
        "query_plan",
        route_after_query_plan,
        {
            "clarification": "clarification",
            "sql": "sql",
        },
    )
    workflow.add_conditional_edges(
        "write_plan",
        route_after_write_plan,
        {
            "clarification": "clarification",
            "approval": "write_approval",
            "unsupported": "unsupported_request",
        },
    )
    workflow.add_conditional_edges(
        "write_approval",
        route_after_write_approval,
        {
            "execute": "execute_write",
            "cancel": "write_cancelled",
        },
    )
    workflow.add_edge("execute_write", "write_complete")
    workflow.add_edge("write_complete", END)
    workflow.add_edge("write_cancelled", END)

    workflow.add_edge("sql", "validation")

    workflow.add_conditional_edges(
        "validation",
        route_after_sql_check,
        {
            "continue": "permission",
            "retry": "sql",
            "failed": "sql_failed",
        },
    )

    workflow.add_conditional_edges(
        "permission",
        route_after_permission,
        {
            "approval": "read_approval",
            "continue": "database",
            "denied": "unsupported_request",
        },
    )

    workflow.add_conditional_edges(
        "read_approval",
        route_after_read_approval,
        {
            "execute": "database",
            "cancel": "read_cancelled",
            "denied": "unsupported_request",
        },
    )
    workflow.add_edge("read_cancelled", END)

    workflow.add_conditional_edges(
        "database",
        route_after_sql_check,
        {
            "continue": "analytics",
            "retry": "sql",
            "failed": "sql_failed",
        },
    )

    workflow.add_edge("sql_failed", END)

    workflow.add_edge("analytics", "verification")
    workflow.add_conditional_edges(
        "verification",
        route_after_analytics,
        {
            "visualization": "visualization",
            "answer": "answer",
        },
    )
    workflow.add_edge("visualization", "answer")

    workflow.add_edge("answer", END)

    return workflow.compile(
        checkpointer=MemorySaver(
            serde=JsonPlusSerializer(pickle_fallback=True)
        )
    )