"""Append-only audit log of who ran what. Never records rows or typed values."""
import hashlib
import json
import logging
import os
from datetime import datetime, timezone
from pathlib import Path
from threading import Lock

logger = logging.getLogger("datamind.audit")
_LOCK = Lock()
_SAFE_DETAILS = {"action", "table", "outcome", "rows", "query_id", "client", "reason_code"}


def log_path() -> Path:
    return Path(os.getenv("DATAMIND_AUDIT_LOG") or Path(__file__).with_name("audit_log.jsonl"))


def record(event, user=None, role=None, sql=None, **details):
    entry = {"time": datetime.now(timezone.utc).isoformat(), "event": event,
             "user": user or "local", "role": role or ""}
    if sql:
        # A fingerprint, not the text: the text can contain values the user typed.
        entry["sql_sha256"] = hashlib.sha256(sql.encode()).hexdigest()
    # Do not let callers accidentally persist request bodies, SQL text, result rows,
    # credentials, or arbitrary user-controlled metadata in the audit log.
    entry.update({
        k: str(v)[:200]
        for k, v in details.items()
        if k in _SAFE_DETAILS and v is not None
    })
    try:
        path = log_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        flags = os.O_APPEND | os.O_CREAT | os.O_WRONLY
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        with _LOCK:
            descriptor = os.open(str(path), flags, 0o600)
            try:
                if hasattr(os, "fchmod"):
                    os.fchmod(descriptor, 0o600)
                with os.fdopen(descriptor, "a", encoding="utf-8", closefd=True) as handle:
                    descriptor = -1
                    handle.write(json.dumps(entry, default=str) + "\n")
            finally:
                if descriptor >= 0:
                    os.close(descriptor)
    except OSError:
        logger.error("Could not write the audit log")


def recent(limit=200) -> list:
    try:
        with open(log_path(), encoding="utf-8") as handle:
            lines = handle.readlines()[-max(1, min(limit, 1000)):]
    except OSError:
        return []
    entries = []
    for line in lines:
        try:
            entries.append(json.loads(line))
        except ValueError:
            continue
    return entries[::-1]
