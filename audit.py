"""Append-only record of who did what, one JSON object per line.

Holds names of users, actions and tables only: never passwords, SQL values or rows."""
import json
import logging
import os
import threading
from datetime import datetime, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path

ALLOWED = ("user", "role", "action", "table", "outcome", "client", "rows")
_DEFAULT = Path(__file__).resolve().parent / "datamind_audit.log"
_logger = logging.getLogger("datamind.audit.file")
_guard = threading.Lock()
_path = None


def _handler_for(path: str):
    global _path
    with _guard:
        if path == _path:
            return
        for old in list(_logger.handlers):
            _logger.removeHandler(old)
            old.close()
        # Create audit files with owner-only permissions (POSIX umask); then
        # harden existing/rotated files as well. Audit logs contain user IDs,
        # table names and operational metadata.
        old_umask = os.umask(0o077)
        try:
            handler = RotatingFileHandler(path, maxBytes=5_000_000, backupCount=5, encoding="utf-8")
        finally:
            os.umask(old_umask)
        handler.setFormatter(logging.Formatter("%(message)s"))
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
        _logger.addHandler(handler)
        _logger.setLevel(logging.INFO)
        _logger.propagate = False
        _path = path


def record(action: str, **details):
    """Never raises: a full disk must not break the request it describes."""
    try:
        entry = {"time": datetime.now(timezone.utc).isoformat(timespec="seconds"), "action": action}
        entry.update({k: str(v)[:200] for k, v in details.items() if k in ALLOWED and v is not None})
        _handler_for(os.getenv("DATAMIND_AUDIT_LOG") or str(_DEFAULT))
        _logger.info(json.dumps(entry, ensure_ascii=False))
        log_path = os.getenv("DATAMIND_AUDIT_LOG") or str(_DEFAULT)
        for candidate in [log_path, *[f"{log_path}.{index}" for index in range(1, 6)]]:
            try:
                if os.path.isfile(candidate) and not os.path.islink(candidate):
                    os.chmod(candidate, 0o600)
            except OSError:
                pass
    except Exception:
        logging.getLogger(__name__).warning("Could not write the audit log")
