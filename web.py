import base64
from concurrent.futures import ThreadPoolExecutor
import binascii
import hashlib
import hmac
import json
import logging
import os
import re
from pathlib import Path
from types import SimpleNamespace
import secrets
import time
from datetime import date
from uuid import UUID, uuid4

import sqlglot
from sqlglot import expressions as exp
from fastapi import FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.encoders import jsonable_encoder
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from langgraph.types import Command
from agents.follow_up_agent import answer_to_clarification, standalone_question
from config import llm
from orchestration.workflow import (_confirmed_answer, _visible_schema_or_empty, is_all_tables_data_question,
                                    is_greeting, named_tables_data_request)
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from config import llm
from database.schema_discovery import discover_schema, refresh_schema
from database.conversation_memory import SQLiteConversationMemory
from database.connection import engine
from database.executor import read_only_engine, _make_read_only
from database.write_operations import write_engine
from database.import_operations import (
    ALL_SHEETS,
    column_type_label,
    readable_dates,
    MAX_UPLOAD_BYTES,
    create_table_from_dataframe,
    create_tables_from_worksheets,
    normalize_table_name,
    read_all_worksheets,
    read_upload_file,
    table_exists,
)
from orchestration.workflow import build_workflow
from agents.conversation_context_agent import ConversationContextAgent
from agents.permission_service import PermissionService
from agents.schema_cleanup_agent import SchemaCleanupAgent
from agents.sql_guard import BLOCKED_PLACEHOLDER, contains_sql, without_sql
from agents.validation_agent import SQLValidationAgent


logger = logging.getLogger(__name__)
BASE_DIR = Path(__file__).resolve().parent
try:
    _runtime_settings = json.loads((BASE_DIR / "datamind_runtime_settings.json").read_text(encoding="utf-8"))
    if isinstance(_runtime_settings.get("allow_ai_analysis"), bool):
        os.environ["DATAMIND_ALLOW_AI_ANALYSIS"] = (
            "true" if _runtime_settings["allow_ai_analysis"] else "false"
        )
except (OSError, ValueError, AttributeError):
    pass
OUTPUT_DIR = BASE_DIR / "output"
STATIC_DIR = BASE_DIR / "static"
TEMPLATE_PATH = BASE_DIR / "templates" / "index.html"
IMPORT_TOKEN_SECRET = hashlib.sha256(
    os.getenv("IMPORT_TOKEN_SECRET", secrets.token_hex(32)).encode()
).digest()
IMPORT_TOKEN_LIFETIME_SECONDS = 600

app = FastAPI(title="DataMind Data Handling Agent")
app.mount(
    "/static",
    StaticFiles(directory=str(STATIC_DIR)),
    name="static",
)

# Long-running chat workflows execute independently of the browser connection.
# Their state is persisted in the conversation SQLite database and can be
# restored after a single-process application restart.
CHAT_JOB_EXECUTOR = ThreadPoolExecutor(
    max_workers=max(1, min(int(os.getenv("DATAMIND_CHAT_WORKERS", "1")), 16)),
    thread_name_prefix="datamind-chat",
)

workflow = build_workflow()
context_agent = ConversationContextAgent()
conversation_memory = SQLiteConversationMemory()
permission_service = PermissionService()
schema_cleanup_agent = SchemaCleanupAgent(permission_service)


class QuestionRequest(BaseModel):
    question: str = Field(min_length=1, max_length=4000)
    context: str = Field(default="", max_length=3000)
    thread_id: UUID | None = None
    user_id: str = Field(default="", max_length=200)
    skip_confirm: bool = False


class DropTablesRequest(BaseModel):
    tables: list[str] = Field(min_length=1, max_length=50)
    cascade: bool = False
    user_id: str = Field(default="", max_length=200)


class ApprovalRequest(BaseModel):
    thread_id: UUID
    approved: bool


class RenameChatRequest(BaseModel):
    title: str = Field(min_length=1, max_length=120)


class SaveAnalysisRequest(BaseModel):
    thread_id: UUID
    title: str = Field(default="", max_length=120)
    question: str = Field(default="", max_length=4000)
    payload: dict = Field(default_factory=dict)


class AIAnalysisSettingRequest(BaseModel):
    enabled: bool


def _identity(http):
    state = getattr(http, "state", None)
    return getattr(state, "user", None), getattr(state, "role", None) == "admin"


def _can_manage_ai_analysis(http):
    """Only admins may change AI data-sharing; local unauthenticated owner is allowed."""
    _, is_admin = _identity(http)
    if is_admin:
        return True
    client = getattr(http, "client", None)
    local_client = bool(client and client.host in ("127.0.0.1", "::1"))
    unauthenticated_local = getattr(getattr(http, "state", None), "user", None) is None
    return local_client and unauthenticated_local and "x-forwarded-for" not in http.headers


def _ai_analysis_enabled():
    return os.getenv("DATAMIND_ALLOW_AI_ANALYSIS", "false").strip().casefold() == "true"


def _save_ai_analysis_setting(enabled: bool):
    """Persist the app-wide feature flag so Settings survives a server restart."""
    settings_path = BASE_DIR / "datamind_runtime_settings.json"
    temporary_path = settings_path.with_suffix(".json.tmp")
    payload = json.dumps({"allow_ai_analysis": bool(enabled)}, indent=2) + "\n"
    old_umask = os.umask(0o077)
    try:
        temporary_path.write_text(payload, encoding="utf-8")
    finally:
        os.umask(old_umask)
    try:
        os.chmod(temporary_path, 0o600)
    except OSError:
        pass
    os.replace(temporary_path, settings_path)
    try:
        os.chmod(settings_path, 0o600)
    except OSError:
        pass
    os.environ["DATAMIND_ALLOW_AI_ANALYSIS"] = "true" if enabled else "false"


def _require_owner(thread_id, http):
    if not conversation_memory.can_access(thread_id, *_identity(http)):
        raise HTTPException(status_code=404, detail="Chat not found.")


def _workflow_config(thread_id):
    return {"configurable": {"thread_id": str(thread_id)}}


def _answer_to_drop_question(question, turns):
    """Turns a reply of just a table name into "drop table <name>".

    Only right after the app asked which table to drop; the usual
    confirmation card is still shown before anything happens."""
    if not turns or not str(turns[-1].get("memory_response", "")).startswith("Which table should I drop?"):
        return question
    try:
        schema = permission_service.filter_schema(discover_schema())
    except Exception:
        logger.warning("Could not read tables for a follow-up")
        return question
    reply = question.strip().strip(".\"'").casefold()
    for name in schema:
        if reply in (name.casefold(), name.rsplit(".", 1)[-1].casefold()):
            return f"delete the {name.rsplit('.', 1)[-1]} table"
    return question


_GO_AHEAD = {"do it", "yes", "yes please", "ok", "okay", "go ahead", "please do", "sure"}


def _parse_date_range(question, previous=None):
    """Parse explicit calendar-year/date filters into an exclusive-end range."""
    text = str(question or "").casefold()
    today = date.today()
    if any(term in text for term in ("all time", "all years", "entire history", "without date filter")):
        return None
    date_pair = __import__("re").search(
        r"(20\d{2}-\d{2}-\d{2})\s+(?:to|through|until|and)\s+(20\d{2}-\d{2}-\d{2})", text
    )
    if date_pair:
        start = date.fromisoformat(date_pair.group(1))
        end_inclusive = date.fromisoformat(date_pair.group(2))
        if end_inclusive < start:
            return previous
        return {"start": start.isoformat(), "end": (end_inclusive.fromordinal(end_inclusive.toordinal()+1)).isoformat(), "label": f"{start} to {end_inclusive}"}
    years = [int(value) for value in __import__("re").findall(r"\b(19\d{2}|20\d{2})\b", text)]
    if len(set(years)) >= 2 and any(word in text for word in ("between", "from", "through", "to", "and")):
        start_year, end_year = min(years), max(years)
        return {"start": f"{start_year}-01-01", "end": f"{end_year + 1}-01-01", "label": f"{start_year}–{end_year}"}
    if years:
        year = years[0]
        return {"start": f"{year}-01-01", "end": f"{year + 1}-01-01", "label": str(year)}
    if "last year" in text:
        year = today.year - 1
        return {"start": f"{year}-01-01", "end": f"{year + 1}-01-01", "label": str(year)}
    if "this year" in text or "year to date" in text or "ytd" in text:
        return {"start": f"{today.year}-01-01", "end": (today.fromordinal(today.toordinal()+1)).isoformat(), "label": f"{today.year} year to date"}
    return previous


def _is_financial_follow_up(question):
    text = str(question or "").casefold()
    return any(term in text for term in (
        "revenue", "sales", "gross profit", "net profit", "profit", "margin",
        "cogs", "cost of goods", "expenses", "discount", "financial performance",
    ))


def _follow_up_question(question, turns):
    """Gives a short reply the meaning it has after the previous answer."""
    if not turns:
        return question
    reply = " ".join(question.casefold().replace(".", " ").split())
    last_answer = str(turns[-1].get("memory_response", ""))
    asked_for_table = last_answer.startswith("I couldn't find a table that matches")
    offered = "I can look" in last_answer
    if (reply in _GO_AHEAD and offered) or asked_for_table:
        earlier = " ".join(str(t.get("question", "")).casefold() for t in turns[-3:])
        if "sales" in earlier and "product" in earlier:
            return "sales by product"
    if (asked_for_table and 0 < len(reply.split()) <= 4
            and reply.split()[0] not in ("show", "list", "delete", "drop", "no", "hi", "hello", "thanks", "cancel")):
        return f"{turns[-1].get('question', '')} (use the table: {question})"
    return _answer_to_drop_question(question, turns)


def _follow_up_context(question, turns):
    """Resolve pronoun/comparison references using this chat's previous request.

    This adds guidance only; it does not reuse previous result values or SQL.
    """
    text = " ".join(str(question).casefold().split())
    is_reference = bool(__import__("re").search(
        r"\b(it|that|those|these|them|same|previous|above|former|latter|"
        r"compare|versus|vs|again|more|also|instead|last year|this year|"
        r"show more|break down)\b",
        text,
    ))
    if not is_reference or not turns:
        return ""

    write_actions = {"insert", "update", "delete", "drop_table", "rename_table", "rename_column"}
    previous = next((turn for turn in reversed(turns)
                     if str(turn.get("operation_ref") or "").casefold() not in write_actions
                     and turn.get("question")), None)
    if not previous:
        return ""

    metadata = previous.get("context_metadata") or {}
    details = []
    if metadata.get("metric"):
        details.append("metric=" + str(metadata["metric"]))
    if metadata.get("dimensions"):
        details.append("dimensions=" + ", ".join(map(str, metadata["dimensions"])))
    if metadata.get("time_period"):
        details.append("previous time period=" + str(metadata["time_period"]))
    if metadata.get("date_range"):
        details.append("previous date range=" + str(metadata["date_range"]))
    if metadata.get("filters"):
        details.append("previous filters=" + ", ".join(map(str, metadata["filters"])))
    suffix = (" Known query details: " + "; ".join(details) + ".") if details else ""
    return (
        "Follow-up reference resolution: The current message appears to refer to "
        "the previous data request: '" + str(previous["question"]) + "'." + suffix +
        " Carry forward the earlier metric, dimensions and filters unless the current "
        "message changes them. If it asks for a new date comparison, change only the "
        "date window. Run a fresh PostgreSQL query; never reuse old result values or "
        "claim that historical results are current. If the reference is still unclear, ask."
    )


def _failure_detail(error):
    """A useful reason without repeating the error text, which may hold data."""
    module, name = type(error).__module__, type(error).__name__
    if name == "LLMUnavailable" or module.split(".")[0] in ("llm_provider", "langchain_google_genai", "langchain_groq", "google", "groq"):
        return (f"The AI service did not answer ({name}). Check the API key, model name "
                "and usage limit in .env, then try again.")
    if module.startswith(("sqlalchemy", "psycopg")):
        return f"The database could not be used ({name}). Check that PostgreSQL is running."
    return f"Something went wrong ({name}). The server window has the details."


def _keep_result(thread_id, payload):
    """History is a convenience: failing to save it must not fail the answer."""
    try:
        conversation_memory.save_result(thread_id, payload)
    except Exception:
        logger.warning("Could not save a result to chat history")


def _tables_used(result):
    """Names of the tables a turn worked on, so follow-up questions can reuse them."""
    names = []
    plan = result.get("write_plan") or {}
    if plan.get("new_table"):
        names.append(plan["new_table"])
    elif plan.get("table"):
        names.append(plan["table"])
    names += result.get("analysed_tables") or []
    data = result.get("database_result") or {}
    names += [entry["table"] for entry in data.get("tables_data") or [] if entry.get("table")]
    if result.get("sql"):
        try:
            tree = sqlglot.parse_one(result["sql"], read="postgres")
            ctes = {cte.alias_or_name for cte in tree.find_all(exp.CTE)}
            names += [
                f"{table.db}.{table.name}" if table.db else table.name
                for table in tree.find_all(exp.Table) if table.name not in ctes
            ]
        except Exception:
            logger.warning("Could not read table names from the query")
    return list(dict.fromkeys(names))[:8]


def _safe_memory_response(result):
    if (
        not result.get("response")
        or result.get("sql")
        or result.get("database_result")
        or result.get("write_result")
        or result.get("__interrupt__")
    ):
        return ""
    return str(result["response"]).strip()


def _is_database_backed_result(result):
    return bool(
        result.get("sql")
        or result.get("database_result")
        or result.get("write_result")
    )


async def _read_import_file(file):
    if not file.filename:
        raise HTTPException(status_code=422, detail="Choose a file to upload.")
    content = await file.read(MAX_UPLOAD_BYTES + 1)
    if len(content) > MAX_UPLOAD_BYTES:
        raise HTTPException(
            status_code=413,
            detail="File exceeds the 10 MB upload limit.",
        )
    return content


def _import_preview(file_name, content, requested_table_name, sheet_name):
    try:
        table_name = normalize_table_name(requested_table_name)
        dataframe, sheet_names, selected_sheet = read_upload_file(
            file_name,
            content,
            sheet_name,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    try:
        if table_exists(table_name, bind=engine):
            raise HTTPException(
                status_code=409,
                detail=(
                    f"Table '{table_name}' already exists. "
                    "Choose a new table name."
                ),
            )
    except SQLAlchemyError as exc:
        logger.exception("Could not check whether an import table exists")
        raise HTTPException(
            status_code=500,
            detail="Could not check the database for an existing table.",
        ) from exc

    return table_name, dataframe, sheet_names, selected_sheet


def _all_sheets_import(file_name, content, requested_prefix):
    try:
        prefix = normalize_table_name(requested_prefix)
        items, skipped, sheet_names = read_all_worksheets(
            file_name,
            content,
            prefix,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    try:
        existing = [
            item["table_name"]
            for item in items
            if table_exists(item["table_name"], bind=engine)
        ]
    except SQLAlchemyError as exc:
        logger.exception("Could not check whether import tables exist")
        raise HTTPException(
            status_code=500,
            detail="Could not check the database for existing tables.",
        ) from exc
    if existing:
        raise HTTPException(
            status_code=409,
            detail=(
                f"These tables already exist: {', '.join(existing)}. "
                "Delete them first or import a different file."
            ),
        )
    return prefix, items, skipped, sheet_names


def _create_import_token(content, table_name, sheet_name, owner=None):
    payload = {
        "digest": hashlib.sha256(content).hexdigest(),
        "table_name": table_name,
        "sheet_name": sheet_name,
        "owner": owner,
        "expires_at": int(time.time()) + IMPORT_TOKEN_LIFETIME_SECONDS,
    }
    encoded = base64.urlsafe_b64encode(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    ).decode().rstrip("=")
    signature = hmac.new(
        IMPORT_TOKEN_SECRET,
        encoded.encode(),
        hashlib.sha256,
    ).hexdigest()
    return f"{encoded}.{signature}"


def _verify_import_token(token, content, table_name, sheet_name, owner=None):
    try:
        encoded, signature = token.split(".", 1)
        expected_signature = hmac.new(
            IMPORT_TOKEN_SECRET,
            encoded.encode(),
            hashlib.sha256,
        ).hexdigest()
        if not hmac.compare_digest(signature, expected_signature):
            raise ValueError("invalid signature")

        payload_bytes = base64.urlsafe_b64decode(
            encoded + "=" * (-len(encoded) % 4)
        )
        payload = json.loads(payload_bytes)
        if not isinstance(payload, dict):
            raise ValueError("invalid token payload")
    except (ValueError, TypeError, UnicodeDecodeError, binascii.Error) as exc:
        raise HTTPException(
            status_code=400,
            detail="Import preview is invalid. Preview the file again.",
        ) from exc

    expires_at = payload.get("expires_at")
    if not isinstance(expires_at, int) or expires_at < int(time.time()):
        raise HTTPException(
            status_code=410,
            detail="Import preview expired. Preview the file again.",
        )

    if (
        payload.get("digest") != hashlib.sha256(content).hexdigest()
        or payload.get("table_name") != table_name
        or payload.get("sheet_name") != sheet_name
        or payload.get("owner") != owner
    ):
        raise HTTPException(
            status_code=400,
            detail=(
                "The file or import destination changed after preview. "
                "Preview it again before confirming."
            ),
        )


def _serialize_workflow_result(result, thread_id, question=""):
    interrupts = result.get("__interrupt__", ())
    if interrupts:
        return {
            "thread_id": str(thread_id),
            "pending_approval": interrupts[0].value,
            "pending": True,
        }

    database_result = result.get("database_result", {})
    analytics_result = result.get("analytics_result", {})
    rows = database_result.get("rows", [])
    chart_url = _chart_url(result.get("chart_path"))
    response = {
        "thread_id": str(thread_id),
        "question": question,
        "response": result.get("response") or None,
        "answer": result.get("answer") or None,
        "clarification": result.get("clarification") or None,
        "sql": result.get("sql", ""),
        "metrics": analytics_result.get("metrics", {}),
        "analytics_message": analytics_result.get(
            "message",
            "No summary is available."
        ),
        "columns": database_result.get("columns", []),
        "rows": rows,
        "row_count": database_result.get("row_count", len(rows)),
        "tables_data": database_result.get("tables_data", []),
        "chart_url": chart_url,
        "chart_requested": bool(
            result.get("intent", {}).get("wants_visualization")
        ),
        "financial_pending": result.get("financial_pending") or {},
        "financial_confirmed": result.get("financial_confirmed") or {},
        "financial_plan": {
            key: value for key, value in (result.get("financial_plan") or {}).items()
            if key not in {"sql"}
        },
        "truncated": bool(database_result.get("truncated")),
    }
    return jsonable_encoder(response)


def _chart_url(chart_path):
    """Return a URL only for charts stored under a conversation-specific name."""
    if not chart_path:
        return None

    path = Path(chart_path)
    if not path.is_absolute():
        path = BASE_DIR / path
    path = path.resolve()
    try:
        relative_path = path.relative_to((OUTPUT_DIR / "chat_charts").resolve())
    except ValueError as exc:
        raise ValueError("Generated chart must be inside the chat chart directory.") from exc

    parts = relative_path.parts
    if len(parts) != 1 or not path.is_file():
        return None
    filename = parts[0]
    if not re.fullmatch(r"[0-9a-fA-F-]{36}-[0-9a-f]{32}\.html", filename):
        return None
    try:
        UUID(filename[:36])
    except ValueError:
        return None
    return f"/charts/chat_charts/{filename}"


from analytics_tools.routes import router as insights_router
from analytics_tools.advanced import router as advanced_router

app.include_router(insights_router)
app.include_router(advanced_router)

from admin_routes import router as admin_router

app.include_router(admin_router)

from analytics_tools import insights
from database.executor import read_only_engine
from auth import RANK, require_login

app.middleware("http")(require_login)


@app.middleware("http")
async def add_security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault("X-Permitted-Cross-Domain-Policies", "none")
    response.headers.setdefault("Cross-Origin-Resource-Policy", "same-origin")
    response.headers.setdefault(
        "Content-Security-Policy",
        "default-src 'self'; base-uri 'self'; object-src 'none'; frame-ancestors 'self'; "
        "form-action 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data: blob:; font-src 'self' data:; connect-src 'self'; "
        "frame-src 'self' blob:"
    )
    response.headers.setdefault(
        "Permissions-Policy",
        "camera=(), geolocation=(), microphone=(), payment=(), usb=()"
    )
    if not request.url.path.startswith("/static/"):
        response.headers.setdefault("Cache-Control", "no-store")
    if request.url.scheme == "https" or os.getenv("DATAMIND_SECURE_COOKIES", "").casefold() == "true":
        response.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
    return response


@app.get("/charts/chat_charts/{filename}")
def get_private_chat_chart(filename: str, http: Request):
    """Serve only the signed-in owner's generated chart from their chat."""
    if not re.fullmatch(r"[0-9a-fA-F-]{36}-[0-9a-f]{32}\.html", filename):
        raise HTTPException(status_code=404, detail="Chart not found.")
    thread_id = filename[:36]
    try:
        UUID(thread_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail="Chart not found.") from exc
    _require_owner(thread_id, http)
    root = (OUTPUT_DIR / "chat_charts").resolve()
    chart_path = (root / filename).resolve()
    try:
        chart_path.relative_to(root)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail="Chart not found.") from exc
    if not chart_path.is_file():
        raise HTTPException(status_code=404, detail="Chart not found.")
    return FileResponse(
        chart_path,
        media_type="text/html",
        headers={
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "sandbox allow-scripts; default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; img-src data: blob:; font-src data:; connect-src 'none'; base-uri 'none'; form-action 'none'; frame-ancestors 'self'",
            "Referrer-Policy": "no-referrer",
        },
    )


@app.get("/")
def home():
    return FileResponse(str(TEMPLATE_PATH))


@app.get("/tables")
def get_database_tables(refresh: bool = False):
    try:
        raw_schema = (
            refresh_schema()
            if refresh
            else discover_schema(force_refresh=False)
        )
        schema = permission_service.filter_schema(raw_schema)
    except Exception:
        logger.exception("Could not discover database tables")
        raise HTTPException(
            status_code=500,
            detail="Could not load database tables.",
        )

    for table_name, details in list(schema.items()):
        try:
            found = insights.text_column_kinds(read_only_engine, schema, table_name)
        except Exception:
            logger.warning("Could not check text columns in %s", table_name)
            continue
        schema[table_name] = {**details, "columns": [
            {**c, "type": f"{found[c['name']].upper()} (TEXT)"} if c["name"] in found else c
            for c in details["columns"]
        ]}

    tables = [
        {
            "name": table_name,
            "columns": [
                {
                    "name": column["name"],
                    "type": column["type"],
                    "nullable": column["nullable"],
                }
                for column in details["columns"]
            ],
        }
        for table_name, details in sorted(schema.items())
    ]
    return JSONResponse(
        content={
            "tables": tables,
            "hidden_count": max(len(raw_schema) - len(schema), 0),
        },
        headers={"Cache-Control": "no-store"},
    )


@app.post("/tables/delete")
def delete_database_tables(request: DropTablesRequest, http: Request):
    try:
        result = schema_cleanup_agent.drop_tables(
            request.tables,
            cascade=request.cascade,
            user_id=_identity(http)[0] or "local",
        )
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except Exception:
        logger.exception("Could not delete tables")
        raise HTTPException(
            status_code=500,
            detail="Could not delete the tables.",
        )
    return JSONResponse(
        content=result,
        headers={"Cache-Control": "no-store"},
    )


@app.get("/privacy")
def privacy():
    return {"ai_data_analysis": _ai_analysis_enabled()}


@app.get("/settings")
def get_application_settings(http: Request):
    return {
        "allow_ai_analysis": _ai_analysis_enabled(),
        "can_manage_ai_analysis": _can_manage_ai_analysis(http),
    }


@app.post("/settings/ai-analysis")
def update_ai_analysis_setting(request: AIAnalysisSettingRequest, http: Request):
    if not _can_manage_ai_analysis(http):
        raise HTTPException(status_code=403, detail="Only an administrator can change AI Analysis.")
    try:
        _save_ai_analysis_setting(request.enabled)
    except OSError as exc:
        logger.exception("Could not persist AI Analysis setting")
        raise HTTPException(status_code=500, detail="Could not save the AI Analysis setting.") from exc
    return {"allow_ai_analysis": _ai_analysis_enabled()}


@app.get("/health")
def health():
    try:
        from database.connection import test_connection
        test_connection()
    except Exception as exc:
        logger.exception("Database health check failed")
        raise HTTPException(
            status_code=503,
            detail="Database is unavailable.",
        ) from exc
    return {"status": "ok", "database": "connected"}


@app.get("/database/schema")
def get_database_schema():
    return get_database_tables()


@app.get("/database/tables")
def get_database_tables_alias():
    return get_database_tables()


@app.get("/chat/history/{session_id}")
def get_chat_history(session_id: str, http: Request = None):
    try:
        UUID(session_id)
    except ValueError as exc:
        raise HTTPException(
            status_code=422,
            detail="session_id must be a valid UUID.",
        ) from exc
    _require_owner(session_id, http)
    return {
        "session_id": session_id,
        "history": [
            {**turn, **({"result": saved} if saved else {})}
            for turn, saved in zip(
                conversation_memory.list_turns(session_id),
                conversation_memory.saved_results(session_id),
            )
        ],
    }


@app.get("/chat/threads")
def get_chat_threads(http: Request = None):
    try:
        owner, is_admin = _identity(http)
        threads = conversation_memory.list_threads(limit=10000)
        threads = conversation_memory.filter_accessible(threads, owner, is_admin)[:200]
    except Exception as exc:
        logger.exception("Could not load recent chats")
        raise HTTPException(
            status_code=500,
            detail="Could not load recent chats.",
        ) from exc
    return {"threads": threads}


@app.patch("/chat/threads/{session_id}")
def rename_chat_thread(session_id: str, request: RenameChatRequest, http: Request = None):
    try:
        thread_id = str(UUID(session_id))
    except ValueError as exc:
        raise HTTPException(
            status_code=422,
            detail="session_id must be a valid UUID.",
        ) from exc
    _require_owner(thread_id, http)

    try:
        renamed = conversation_memory.rename_thread(thread_id, request.title)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("Could not rename chat")
        raise HTTPException(
            status_code=500,
            detail="Could not rename chat.",
        ) from exc
    if not renamed:
        raise HTTPException(status_code=404, detail="Chat not found.")

    return {"session_id": thread_id, "title": request.title.strip()}


@app.delete("/chat/threads")
def delete_all_chat_threads(http: Request = None):
    try:
        owner, is_admin = _identity(http)
        ids = conversation_memory.accessible_ids(owner, is_admin)
        chart_directory = OUTPUT_DIR / "chat_charts"
        deleted_charts = 0
        if chart_directory.is_dir():
            pattern_list = ["*.html"] if owner is None else [f"{i}-*.html" for i in ids]
            for pattern in pattern_list:
                for chart_path in chart_directory.glob(pattern):
                    if chart_path.is_file():
                        chart_path.unlink()
                        deleted_charts += 1
        if owner is None:
            deleted = conversation_memory.delete_all_threads()
        else:
            turns = [conversation_memory.delete_thread(i) for i in ids]
            deleted = {
                "deleted_threads": sum(1 for n in turns if n),
                "deleted_turns": sum(turns),
            }
        checkpointer = getattr(workflow, "checkpointer", None)
        if checkpointer is not None and hasattr(checkpointer, "delete_thread"):
            for thread_id in ids:
                checkpointer.delete_thread(thread_id)
    except Exception as exc:
        logger.exception("Could not delete all chats")
        raise HTTPException(
            status_code=500,
            detail="Could not delete all chats.",
        ) from exc

    return {
        **deleted,
        "deleted_charts": deleted_charts,
        "message": "All chats deleted.",
    }


@app.delete("/chat/memory/{session_id}")
def delete_chat_memory(session_id: str, http: Request = None):
    try:
        thread_id = str(UUID(session_id))
    except ValueError as exc:
        raise HTTPException(
            status_code=422,
            detail="session_id must be a valid UUID.",
        ) from exc

    _require_owner(thread_id, http)

    try:
        chart_directory = OUTPUT_DIR / "chat_charts"
        deleted_charts = 0
        if chart_directory.is_dir():
            for chart_path in chart_directory.glob(f"{thread_id}-*.html"):
                if chart_path.is_file():
                    chart_path.unlink()
                    deleted_charts += 1
        deleted_turns = conversation_memory.delete_thread(thread_id)
        checkpointer = getattr(workflow, "checkpointer", None)
        if checkpointer is not None and hasattr(checkpointer, "delete_thread"):
            checkpointer.delete_thread(thread_id)
    except Exception as exc:
        logger.exception("Could not delete chat")
        raise HTTPException(
            status_code=500,
            detail="Could not delete chat.",
        ) from exc

    return {
        "session_id": thread_id,
        "deleted_turns": deleted_turns,
        "deleted_charts": deleted_charts,
        "message": "Chat deleted.",
    }


@app.delete("/chat/memory/{session_id}/from/{turn_number}")
def truncate_chat_memory(session_id: str, turn_number: int, http: Request = None):
    try:
        thread_id = str(UUID(session_id))
    except ValueError as exc:
        raise HTTPException(
            status_code=422,
            detail="session_id must be a valid UUID.",
        ) from exc
    if turn_number < 1:
        raise HTTPException(
            status_code=422,
            detail="turn_number must be positive.",
        )

    _require_owner(thread_id, http)

    try:
        deleted_turns = conversation_memory.delete_turns_from(
            thread_id,
            turn_number,
        )
    except Exception as exc:
        logger.exception("Could not update chat history")
        raise HTTPException(
            status_code=500,
            detail="Could not update chat history.",
        ) from exc

    return {
        "session_id": thread_id,
        "deleted_turns": deleted_turns,
        "message": "Chat history updated.",
    }


@app.post("/import/preview")
async def preview_file_import(
    file: UploadFile = File(...),
    table_name: str = Form(...),
    sheet_name: str = Form(default=""),
    http: Request = None,
):
    content = await _read_import_file(file)
    owner = _identity(http)[0]
    if sheet_name == ALL_SHEETS:
        prefix, items, skipped, sheet_names = _all_sheets_import(
            file.filename,
            content,
            table_name,
        )
        return {
            "all_sheets": True,
            "approval_token": _create_import_token(content, prefix, ALL_SHEETS, owner),
            "table_name": prefix,
            "row_count": sum(len(item["dataframe"]) for item in items),
            "columns": [],
            "preview_rows": [],
            "tables": [
                {
                    "sheet": item["sheet"],
                    "table_name": item["table_name"],
                    "row_count": len(item["dataframe"]),
                    "columns": list(item["dataframe"].columns),
                }
                for item in items
            ],
            "skipped": skipped,
            "sheet_names": sheet_names,
            "selected_sheet": ALL_SHEETS,
        }
    table_name, dataframe, sheet_names, selected_sheet = _import_preview(
        file.filename,
        content,
        table_name,
        sheet_name,
    )
    preview_rows = json.loads(
        readable_dates(dataframe).to_json(orient="records", date_format="iso")
    )
    return {
        "approval_token": _create_import_token(
            content,
            table_name,
            selected_sheet,
            owner,
        ),
        "table_name": table_name,
        "row_count": len(dataframe),
        "columns": [
            {"name": name, "type": column_type_label(dataframe[name])}
            for name in dataframe.columns
        ],
        "preview_rows": preview_rows,
        "sheet_names": sheet_names,
        "selected_sheet": selected_sheet,
    }


@app.post("/import/approve")
async def approve_file_import(
    file: UploadFile = File(...),
    table_name: str = Form(...),
    approval_token: str = Form(...),
    sheet_name: str = Form(default=""),
    http: Request = None,
):
    content = await _read_import_file(file)
    owner = _identity(http)[0]
    if sheet_name == ALL_SHEETS:
        prefix, items, _, _ = _all_sheets_import(
            file.filename,
            content,
            table_name,
        )
        _verify_import_token(approval_token, content, prefix, ALL_SHEETS, owner)
        try:
            created = create_tables_from_worksheets(items, bind=write_engine)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except SQLAlchemyError as exc:
            logger.exception("Could not import all worksheets")
            raise HTTPException(
                status_code=500,
                detail="Could not import the workbook. Nothing was imported.",
            ) from exc
        total_rows = sum(created.values())
        return {
            "table_name": prefix,
            "row_count": total_rows,
            "tables": [
                {"table_name": name, "row_count": count}
                for name, count in created.items()
            ],
            "message": (
                f"Imported {len(created)} worksheets as tables "
                f"({total_rows} rows): {', '.join(created)}."
            ),
        }
    table_name, dataframe, _, selected_sheet = _import_preview(
        file.filename,
        content,
        table_name,
        sheet_name,
    )
    _verify_import_token(
        approval_token,
        content,
        table_name,
        selected_sheet,
        owner,
    )

    try:
        inserted_rows = create_table_from_dataframe(
            dataframe,
            table_name,
            bind=write_engine,
        )
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except SQLAlchemyError as exc:
        logger.exception("Could not create a table from the uploaded file")
        raise HTTPException(
            status_code=500,
            detail="Could not import the file into the database.",
        ) from exc

    return {
        "table_name": table_name,
        "row_count": inserted_rows,
        "message": f"Imported {inserted_rows} rows into public.{table_name}.",
    }


def _outer_pagination_order_clause(sql_text, output_columns):
    """Translate a SELECT's ORDER BY into the outer paged-result scope.

    Repeatable pagination requires ordering by columns selected by the query.
    Complex expressions or unselected sort columns are rejected for paging
    rather than silently producing unstable pages.
    """
    try:
        tree = sqlglot.parse_one(str(sql_text), read="postgres")
    except Exception:
        return None
    order = tree.args.get("order")
    if not order:
        return None
    output_lookup = {str(name).casefold(): str(name) for name in output_columns or []}
    terms = []
    for item in order.expressions:
        expression = getattr(item, "this", item)
        column_name = None
        if isinstance(expression, exp.Column):
            column_name = expression.name
        elif isinstance(expression, exp.Literal) and not expression.is_string:
            try:
                ordinal = int(expression.this)
            except (TypeError, ValueError):
                return None
            if ordinal < 1 or ordinal > len(output_columns or []):
                return None
            column_name = output_columns[ordinal - 1]
        else:
            return None
        resolved = output_lookup.get(str(column_name).casefold())
        if not resolved:
            return None
        quoted = '"' + resolved.replace('"', '""') + '"'
        direction = " DESC" if bool(getattr(item, "args", {}).get("desc")) else " ASC"
        nulls_first = getattr(item, "args", {}).get("nulls_first")
        nulls = " NULLS FIRST" if nulls_first is True else " NULLS LAST" if nulls_first is False else ""
        terms.append(f"datamind_page.{quoted}{direction}{nulls}")
    return " ORDER BY " + ", ".join(terms) if terms else None


@app.post("/analyses/saved")
def save_analysis(request: SaveAnalysisRequest, http: Request = None):
    thread_id = str(request.thread_id)
    _require_owner(thread_id, http)
    owner, _ = _identity(http)
    try:
        analysis_id = conversation_memory.save_analysis(
            thread_id, owner, request.title, request.question, request.payload
        )
    except ValueError as exc:
        raise HTTPException(status_code=413 if "too large" in str(exc).casefold() else 400, detail=str(exc)) from exc
    return {"analysis_id": analysis_id, "saved": True}


@app.get("/analyses/saved")
def list_saved_analyses(thread_id: str | None = None, limit: int = Query(default=100, ge=1, le=200), http: Request = None):
    owner, is_admin = _identity(http)
    if thread_id:
        try:
            normalized_thread = str(UUID(thread_id))
        except ValueError as exc:
            raise HTTPException(status_code=422, detail="thread_id must be a valid UUID.") from exc
        _require_owner(normalized_thread, http)
    else:
        normalized_thread = None
    # Admins may inspect all saved analyses; ordinary users see their own.
    effective_owner = None if is_admin else owner
    return {"analyses": conversation_memory.list_saved_analyses(effective_owner, normalized_thread, limit)}


@app.get("/analyses/saved/{analysis_id}")
def get_saved_analysis(analysis_id: str, http: Request = None):
    owner, is_admin = _identity(http)
    saved = conversation_memory.get_saved_analysis(analysis_id, None if is_admin else owner)
    if not saved:
        raise HTTPException(status_code=404, detail="Saved analysis not found.")
    _require_owner(saved["thread_id"], http)
    return saved


@app.delete("/analyses/saved/{analysis_id}")
def delete_saved_analysis(analysis_id: str, http: Request = None):
    owner, is_admin = _identity(http)
    saved = conversation_memory.get_saved_analysis(analysis_id, None if is_admin else owner)
    if not saved:
        raise HTTPException(status_code=404, detail="Saved analysis not found.")
    _require_owner(saved["thread_id"], http)
    deleted = conversation_memory.delete_saved_analysis(analysis_id, None if is_admin else owner)
    return {"deleted": bool(deleted)}


@app.get("/results/{query_id}/page")
def get_result_page(
    query_id: str,
    page: int = Query(default=2, ge=2, le=10000),
    http: Request = None,
):
    owner, _ = _identity(http)
    session = conversation_memory.get_query_session(query_id, owner)
    if not session:
        raise HTTPException(status_code=404, detail="Result page session expired or not found.")
    _require_owner(session["thread_id"], http)
    sql_text = str(session["sql"]).strip().rstrip(";")
    try:
        tree = sqlglot.parse_one(sql_text, read="postgres")
    except Exception as exc:
        raise HTTPException(status_code=400, detail="Saved query is no longer valid for paging.") from exc
    if not isinstance(tree, (exp.Select, exp.Union)) or tree.args.get("locks") or tree.args.get("into"):
        raise HTTPException(status_code=403, detail="Only read-only SELECT results can be paged.")
    schema = permission_service.filter_schema(discover_schema())
    try:
        validated = SQLValidationAgent().run(sql_text, schema)
    except ValueError as exc:
        raise HTTPException(status_code=403, detail="Saved query failed the SQL safety policy.") from exc
    if not validated.get("valid") or not validated.get("sql"):
        raise HTTPException(status_code=403, detail="Saved query failed the SQL safety policy.")
    sql_text = validated["sql"]
    policy = permission_service.validate_read(sql_text, schema)
    if not policy.get("allowed"):
        raise HTTPException(status_code=403, detail="Query access is not permitted.")
    page_size = session["page_size"]
    offset = (page - 1) * page_size
    if offset > 1_000_000:
        raise HTTPException(status_code=416, detail="Requested page is beyond the supported result window.")
    order_clause = _outer_pagination_order_clause(sql_text, session.get("columns", []))
    if order_clause is None:
        raise HTTPException(
            status_code=409,
            detail="This query sorts by an expression or column that is not included in its output. Include the sort column in SELECT for repeatable paging.",
        )
    paged_sql = f"SELECT * FROM ({sql_text}) AS datamind_page{order_clause} LIMIT :dm_limit OFFSET :dm_offset"
    try:
        with read_only_engine.connect() as connection:
            undo = _make_read_only(connection, read_only_engine.dialect.name)
            try:
                result = connection.execution_options(stream_results=True).execute(
                    text(paged_sql), {"dm_limit": page_size + 1, "dm_offset": offset}
                )
                columns = list(result.keys())
                fetched = result.fetchmany(page_size + 1)
            finally:
                connection.rollback()
                if undo:
                    connection.exec_driver_sql(undo)
                    connection.commit()
    except Exception as exc:
        logger.exception("Server-side result pagination failed")
        raise HTTPException(status_code=500, detail="Could not load the next result page.") from exc
    has_more = len(fetched) > page_size
    rows = [dict(zip(columns, row)) for row in fetched[:page_size]]
    return jsonable_encoder({
        "query_id": query_id, "page": page, "page_size": page_size,
        "columns": columns, "rows": rows, "row_count": len(rows),
        "has_more": has_more,
    })


@app.post("/ask")
@app.post("/chat")
def ask_question(request: QuestionRequest, http: Request = None):
    question = request.question.strip()
    if not question:
        raise HTTPException(
            status_code=422,
            detail="Question cannot be empty.",
        )
    if request.thread_id and not conversation_memory.claim(request.thread_id, *_identity(http)):
        raise HTTPException(status_code=404, detail="Chat not found.")

    try:
        thread_id = request.thread_id or uuid4()
        thread_key = str(thread_id)
        if not request.thread_id:
            conversation_memory.claim(thread_key, *_identity(http))
        blocked = contains_sql(question)
        thread_state = conversation_memory.get_thread_context(thread_key)
        parsed_date_range = _parse_date_range(question, thread_state.get("date_range"))
        if not _is_financial_follow_up(question) and any(
            marker in question.casefold() for marker in ("all time", "all years", "entire history", "without date filter")
        ):
            parsed_date_range = None
        retrieved_history = conversation_memory.retrieve(
            thread_key,
            "" if blocked else question,
        )
        metadata = context_agent.build_context(
            thread_id,
            retrieved_history,
            max_messages=5,
        )
        stored_context = context_agent.format_context(metadata)
        thread_turns = conversation_memory.list_turns(thread_key)
        # Resolve what this message means in light of the chat so far.
        asked = question
        if not blocked and thread_turns:
            pending = thread_state.get("financial_pending_confirmation") or {}
            picked = "financial_confirmed" in _confirmed_answer(
                {"question": question, "financial_pending": pending})
            # "show all data" and "show the X table" are complete as typed.
            complete = is_all_tables_data_question(question) or named_tables_data_request(
                question, _visible_schema_or_empty)
            if not picked and not complete:
                resolved = _follow_up_question(question, thread_turns)
                if resolved == question:
                    resolved = answer_to_clarification(question, thread_turns)
                if resolved == question and not is_greeting(question):
                    resolved = standalone_question(question, thread_turns, llm)
                if resolved != question:
                    asked = resolved
                    parsed_date_range = _parse_date_range(asked)
        follow_up_context = _follow_up_context(question, thread_turns)
        combined_context = "\n".join(
            value
            for value in (
                without_sql(request.context).strip(),
                stored_context,
                follow_up_context,
            )
            if value
        )
        last_tables = conversation_memory.last_tables(thread_key)
        if last_tables:
            combined_context += "\nTables currently being discussed: " + ", ".join(last_tables)
        workflow_started = time.perf_counter()
        result = workflow.invoke(
            {
                "last_tables": last_tables,
                "question": asked,
                "conversation_context": combined_context,
                "conversation_state": thread_state,
                "date_range": parsed_date_range,
                "financial_confirmed": thread_state.get("financial_confirmed", {}),
                "financial_pending": thread_state.get("financial_pending_confirmation", {}),
                "conversation_id": thread_key,
                "user_id": _identity(http)[0] or "local",
                "skip_confirm": request.skip_confirm,
            },
            config=_workflow_config(thread_id),
        )
        logger.info("/ask workflow completed in %.3fs (thread=%s)",
                    time.perf_counter() - workflow_started, thread_key)
        # Blocked text is not kept, so it can never reach a later AI prompt.
        if blocked:
            question = BLOCKED_PLACEHOLDER
        serialized = _serialize_workflow_result(
            result,
            thread_id,
            question,
        )
        database_result = result.get("database_result") or {}
        sql_text = str(result.get("sql") or "").strip().rstrip(";")
        if database_result.get("truncated") and sql_text and serialized.get("columns"):
            owner, _ = _identity(http)
            page_size = max(10, min(int(os.getenv("DATAMIND_PAGE_SIZE", "100")), 500))
            query_id = conversation_memory.create_query_session(
                thread_key, owner, sql_text, serialized.get("columns", []), page_size=page_size
            )
            stable_order_clause = _outer_pagination_order_clause(sql_text, serialized.get("columns", []))
            serialized["pagination"] = {
                "query_id": query_id, "page": 1, "page_size": page_size,
                "has_more": True, "stable_order": stable_order_clause is not None,
            }
        intent = result.get("intent", {})
        operation_ref = (
            intent.get("action")
            if intent.get("action") != "read"
            else ""
        )
        safe_response = _safe_memory_response(result)
        sql_text = str(result.get("sql") or "")
        query_ref = hashlib.sha256(sql_text.encode("utf-8")).hexdigest()[:16] if sql_text else ""
        context_metadata = {
            "intent": intent.get("intent", ""),
            "action": intent.get("action", ""),
            "metric": intent.get("metric"),
            "dimensions": list(intent.get("dimensions") or []),
            "filters": list(intent.get("filters") or []),
            "time_period": intent.get("time_period"),
            "date_range": parsed_date_range,
            "query_ref": query_ref,
            # After a picked option the workflow restores the original question.
            "resolved_question": "" if blocked else str(result.get("question") or asked),
            "clarification": str(result.get("clarification") or "")[:500],
        }
        conversation_memory.add_turn(
            thread_id=thread_key,
            question=question,
            answer=safe_response,
            intent=intent.get("intent", ""),
            operation_ref=operation_ref,
            database_backed=_is_database_backed_result(result),
            tables=_tables_used(result),
            context_metadata=context_metadata,
        )
        _keep_result(thread_key, serialized)
        current_date_range = parsed_date_range
        current_confirmed = result.get("financial_confirmed") or thread_state.get("financial_confirmed", {})
        pending_finance = result.get("financial_pending") or {}
        pending_approval = serialized.get("pending_approval") if serialized.get("pending") else None
        conversation_memory.save_thread_context(thread_key, {
            "date_range": current_date_range,
            "filters": list(intent.get("filters") or thread_state.get("filters") or []),
            "metrics": list(intent.get("metrics") or ([intent.get("metric")] if intent.get("metric") else thread_state.get("metrics") or [])),
            "metric": intent.get("metric") or thread_state.get("metric"),
            "dimensions": list(intent.get("dimensions") or thread_state.get("dimensions") or []),
            "financial_confirmed": current_confirmed,
            "financial_pending_confirmation": pending_finance,
            "pending_approval": pending_approval,
            "last_query_ref": query_ref,
            "last_question": question,
            "last_tables": _tables_used(result),
            "updated_at": int(time.time()),
        })
    except Exception as error:
        logger.exception("Agent failed to process a question")
        raise HTTPException(status_code=500, detail=_failure_detail(error))

    return serialized


def _run_persisted_chat_job(job_id: str):
    """Run a saved chat request without depending on the browser connection."""
    job = conversation_memory.get_chat_job(job_id)
    if not job or not conversation_memory.claim_chat_job(job_id):
        return
    identity_request = SimpleNamespace(
        state=SimpleNamespace(
            user=job.get("owner"),
            role="admin" if job.get("is_admin") else "user",
        )
    )
    try:
        request_data = dict(job.get("request") or {})
        request_data["thread_id"] = job["thread_id"]
        result = ask_question(QuestionRequest(**request_data), identity_request)
        conversation_memory.complete_chat_job(job_id, result)
        logger.info("Chat job %s completed (thread=%s)", job_id, job["thread_id"])
    except HTTPException as error:
        detail = error.detail if isinstance(error.detail, str) else "The request could not be completed."
        conversation_memory.fail_chat_job(job_id, detail)
        logger.warning("Chat job %s failed: %s", job_id, detail)
    except Exception:
        logger.exception("Background chat job %s failed", job_id)
        conversation_memory.fail_chat_job(
            job_id, "The request failed. Check the DataMind server log for details."
        )


@app.post("/ask/jobs")
def enqueue_chat_question(request: QuestionRequest, http: Request = None):
    """Start a durable chat job and return immediately to the browser."""
    question = request.question.strip()
    if not question:
        raise HTTPException(status_code=422, detail="Question cannot be empty.")

    thread_id = request.thread_id or uuid4()
    owner, is_admin = _identity(http)
    thread_key = str(thread_id)
    if not conversation_memory.claim(thread_key, owner, is_admin):
        raise HTTPException(status_code=404, detail="Chat not found.")

    request_payload = request.dict()
    request_payload["question"] = question
    request_payload["thread_id"] = thread_key
    job_id = str(uuid4())
    try:
        conversation_memory.create_chat_job(
            job_id, thread_key, owner, question, request_payload, is_admin=is_admin
        )
        CHAT_JOB_EXECUTOR.submit(_run_persisted_chat_job, job_id)
    except Exception as error:
        logger.exception("Could not queue chat job")
        try:
            conversation_memory.fail_chat_job(
                job_id, "The request could not be queued. Check the server log."
            )
        except Exception:
            pass
        raise HTTPException(
            status_code=500, detail="DataMind could not start this request. Please retry."
        ) from error

    return JSONResponse(
        status_code=202,
        content={"job_id": job_id, "thread_id": thread_key, "status": "queued"},
        headers={"Cache-Control": "no-store"},
    )


@app.get("/ask/jobs/{job_id}")
def get_chat_job_status(job_id: str, http: Request = None):
    job = conversation_memory.get_chat_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Chat request not found.")
    _require_owner(job["thread_id"], http)
    return {
        "job_id": job["job_id"],
        "thread_id": job["thread_id"],
        "question": job["question"],
        "status": job["status"],
        "result": job["result"] if job["status"] == "completed" else None,
        "error": job["error"] if job["status"] == "failed" else "",
    }


@app.get("/chat/threads/{session_id}/latest-job")
def get_latest_chat_job(session_id: str, http: Request = None):
    try:
        thread_id = str(UUID(session_id))
    except ValueError as exc:
        raise HTTPException(
            status_code=422, detail="session_id must be a valid UUID."
        ) from exc
    _require_owner(thread_id, http)
    job = conversation_memory.latest_chat_job(thread_id)
    if not job:
        return {"job": None}
    return {
        "job": {
            "job_id": job["job_id"],
            "thread_id": job["thread_id"],
            "question": job["question"],
            "status": job["status"],
            "result_available": bool(job.get("result")) if job["status"] == "completed" else False,
            "error": job["error"] if job["status"] == "failed" else "",
        }
    }


@app.on_event("startup")
def resume_interrupted_chat_jobs():
    """Re-queue work that was interrupted by a single-process server restart."""
    try:
        jobs = conversation_memory.recover_chat_jobs()
        for job in jobs:
            CHAT_JOB_EXECUTOR.submit(_run_persisted_chat_job, job["job_id"])
        if jobs:
            logger.info("Re-queued %d interrupted DataMind chat job(s)", len(jobs))
    except Exception:
        logger.exception("Could not restore pending chat jobs")


@app.post("/approve")
@app.post("/chat/confirm")
def approve_operation(request: ApprovalRequest, http: Request = None):
    _require_owner(request.thread_id, http)
    config = _workflow_config(request.thread_id)

    try:
        snapshot = workflow.get_state(config)
        pending_approvals = [
            item.value
            for task in snapshot.tasks
            for item in task.interrupts
            if isinstance(item.value, dict)
            and item.value.get("type") in {"write_approval", "read_approval"}
        ]
        if not pending_approvals:
            raise HTTPException(
                status_code=409,
                detail="There is no pending database operation for approval.",
            )
        role = getattr(getattr(http, "state", None), "role", None)
        changes_data = any(p["type"] == "write_approval" for p in pending_approvals)
        if request.approved and changes_data and role and RANK[role] < RANK["manager"]:
            raise HTTPException(status_code=403, detail="Changing data needs the manager role.")
        drops_table = any(p.get("action") == "drop_table" for p in pending_approvals)
        if request.approved and drops_table and role and RANK[role] < RANK["admin"]:
            raise HTTPException(status_code=403, detail="Dropping tables needs the admin role.")
        result = workflow.invoke(
            Command(resume={"approved": request.approved}),
            config=config,
        )
    except HTTPException:
        raise
    except Exception:
        logger.exception("Could not resume the approved database operation")
        raise HTTPException(
            status_code=500,
            detail="Could not process the approval.",
        )

    serialized = _serialize_workflow_result(result, request.thread_id)
    conversation_memory.save_thread_context(str(request.thread_id), {
        "pending_approval": serialized.get("pending_approval"),
        "financial_pending_confirmation": result.get("financial_pending") or {},
        "financial_confirmed": result.get("financial_confirmed") or {},
        "updated_at": int(time.time()),
    })
    if not serialized.get("pending_approval"):
        _keep_result(str(request.thread_id), serialized)
    if request.approved and not serialized.get("pending_approval"):
        try:
            refreshed = permission_service.filter_schema(refresh_schema())
            serialized["schema_refreshed"] = True
            serialized["tables"] = [
                {
                    "name": table_name,
                    "columns": [
                        {
                            "name": column["name"],
                            "type": column["type"],
                            "nullable": column["nullable"],
                        }
                        for column in details["columns"]
                    ],
                }
                for table_name, details in sorted(refreshed.items())
            ]
        except Exception:
            logger.exception("Could not refresh schema after approval")
            serialized["schema_refreshed"] = False
    return serialized


@app.post("/chat/cancel")
def cancel_operation(request: ApprovalRequest, http: Request = None):
    request.approved = False
    return approve_operation(request, http)