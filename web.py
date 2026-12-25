import base64
import binascii
import hashlib
import hmac
import json
import logging
import os
from pathlib import Path
import secrets
import time
from uuid import UUID, uuid4

import sqlglot
from sqlglot import expressions as exp
from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.encoders import jsonable_encoder
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from langgraph.types import Command
from sqlalchemy.exc import SQLAlchemyError

from config import llm
from database.schema_discovery import discover_schema, refresh_schema
from database.conversation_memory import SQLiteConversationMemory
from database.connection import engine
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
    "/charts",
    StaticFiles(directory=str(OUTPUT_DIR), check_dir=False),
    name="charts",
)
app.mount(
    "/static",
    StaticFiles(directory=str(STATIC_DIR)),
    name="static",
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
    temporary_path.write_text(payload, encoding="utf-8")
    os.replace(temporary_path, settings_path)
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


def _create_import_token(content, table_name, sheet_name):
    payload = {
        "digest": hashlib.sha256(content).hexdigest(),
        "table_name": table_name,
        "sheet_name": sheet_name,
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


def _verify_import_token(token, content, table_name, sheet_name):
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
    except (ValueError, TypeError, UnicodeDecodeError, binascii.Error) as exc:
        raise HTTPException(
            status_code=400,
            detail="Import preview is invalid. Preview the file again.",
        ) from exc

    if payload.get("expires_at", 0) < int(time.time()):
        raise HTTPException(
            status_code=410,
            detail="Import preview expired. Preview the file again.",
        )

    if (
        payload.get("digest") != hashlib.sha256(content).hexdigest()
        or payload.get("table_name") != table_name
        or payload.get("sheet_name") != sheet_name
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
    }
    return jsonable_encoder(response)


def _chart_url(chart_path):
    if not chart_path:
        return None

    path = Path(chart_path)
    if not path.is_absolute():
        path = BASE_DIR / path
    path = path.resolve()
    try:
        relative_path = path.relative_to(OUTPUT_DIR.resolve())
    except ValueError as exc:
        raise ValueError("Generated chart must be inside the output directory.") from exc

    if not path.is_file():
        return None
    return f"/charts/{relative_path.as_posix()}"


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
def delete_database_tables(request: DropTablesRequest):
    try:
        result = schema_cleanup_agent.drop_tables(
            request.tables,
            cascade=request.cascade,
            user_id=request.user_id,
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
):
    content = await _read_import_file(file)
    if sheet_name == ALL_SHEETS:
        prefix, items, skipped, sheet_names = _all_sheets_import(
            file.filename,
            content,
            table_name,
        )
        return {
            "all_sheets": True,
            "approval_token": _create_import_token(content, prefix, ALL_SHEETS),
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
):
    content = await _read_import_file(file)
    if sheet_name == ALL_SHEETS:
        prefix, items, _, _ = _all_sheets_import(
            file.filename,
            content,
            table_name,
        )
        _verify_import_token(approval_token, content, prefix, ALL_SHEETS)
        try:
            created = create_tables_from_worksheets(items, bind=engine)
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
    )

    try:
        inserted_rows = create_table_from_dataframe(
            dataframe,
            table_name,
            bind=engine,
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
        combined_context = "\n".join(
            value
            for value in (without_sql(request.context).strip(), stored_context)
            if value
        )
        last_tables = conversation_memory.last_tables(thread_key)
        if last_tables:
            combined_context += "\nTables currently being discussed: " + ", ".join(last_tables)
        result = workflow.invoke(
            {
                "last_tables": last_tables,
                "question": question if blocked else _follow_up_question(
                    question, conversation_memory.list_turns(thread_key)),
                "conversation_context": combined_context,
                "conversation_id": thread_key,
                "user_id": request.user_id,
                "skip_confirm": request.skip_confirm,
            },
            config=_workflow_config(thread_id),
        )
        # Blocked text is not kept, so it can never reach a later AI prompt.
        if blocked:
            question = BLOCKED_PLACEHOLDER
        serialized = _serialize_workflow_result(
            result,
            thread_id,
            question,
        )
        intent = result.get("intent", {})
        operation_ref = (
            intent.get("action")
            if intent.get("action") != "read"
            else ""
        )
        safe_response = _safe_memory_response(result)
        conversation_memory.add_turn(
            thread_id=thread_key,
            question=question,
            answer=safe_response,
            intent=intent.get("intent", ""),
            operation_ref=operation_ref,
            database_backed=_is_database_backed_result(result),
            tables=_tables_used(result),
        )
        _keep_result(thread_key, serialized)
    except Exception as error:
        logger.exception("Agent failed to process a question")
        raise HTTPException(status_code=500, detail=_failure_detail(error))

    return serialized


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