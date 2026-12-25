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


def log_path() -> Path:
    return Path(os.getenv("DATAMIND_AUDIT_LOG") or Path(__file__).with_name("audit_log.jsonl"))


def record(event, user=None, role=None, sql=None, **details):
    entry = {"time": datetime.now(timezone.utc).isoformat(), "event": event,
             "user": user or "local", "role": role or ""}
    if sql:
        # A fingerprint, not the text: the text can contain values the user typed.
        entry["sql_sha256"] = hashlib.sha256(sql.encode()).hexdigest()
    entry.update({k: v for k, v in details.items() if v is not None})
    try:
        with _LOCK, open(log_path(), "a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry, default=str) + "\n")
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
