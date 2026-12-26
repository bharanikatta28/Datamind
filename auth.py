"""HTTP Basic login with roles.

Accounts come from the admin page (PostgreSQL, hashed) and, as a fallback, from
DATAMIND_USERS="asha:long-password:admin,ravi:other-password:viewer"
A name in both places is checked against the database only.
With no users configured, only direct requests from this computer are allowed.
"""
import base64
import binascii
import hashlib
import hmac
import logging
import os
import secrets
import time
from urllib.parse import urlsplit

from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from database import user_store

logger = logging.getLogger(__name__)
RANK = {"viewer": 1, "analyst": 2, "manager": 3, "admin": 4}


def required_role(method: str, path: str) -> str:
    path = path.rstrip("/") or "/"
    if path == "/admin" or path.startswith("/admin/"):
        return "admin"
    if path == "/settings/ai-analysis":
        return "admin"
    if path == "/tables/delete" or (method == "DELETE" and path.startswith("/tables")):
        return "admin"
    if path.startswith("/import/"):
        return "manager"
    # Advanced endpoints expose query workload details, schema snapshots, or
    # broad analytics. Do not leave them at the default viewer privilege.
    if path in ("/advanced/performance", "/advanced/schema/snapshot", "/advanced/schema/changes"):
        return "admin"
    if path.startswith("/advanced/"):
        return "analyst"
    if path == "/insights/employees":
        return "manager"
    # Analytics reports, breakdowns and exports may expose business-sensitive
    # figures; require an analyst role across the entire insights API.
    if path.startswith("/insights/"):
        return "analyst"
    return "viewer"


def env_users() -> dict:
    users = {}
    for entry in os.getenv("DATAMIND_USERS", "").split(","):
        parts = entry.strip().split(":")
        if (
            len(parts) == 3
            and user_store.USERNAME.fullmatch(parts[0])
            and user_store.MIN_PASSWORD <= len(parts[1]) <= user_store.MAX_PASSWORD
            and parts[2] in RANK
        ):
            users[parts[0]] = (parts[1], parts[2])
    return users


_CACHE_KEY = secrets.token_bytes(32)
_verified = set()
_DUMMY_HASH = user_store.hash_password(secrets.token_hex(16))
_seen_database_users = False


def _password_matches(password: str, stored: str) -> bool:
    key = (stored, hmac.new(_CACHE_KEY, password.encode(), hashlib.sha256).digest())
    if key in _verified:
        return True
    if not user_store.verify_password(password, stored):
        return False
    if len(_verified) >= 1000:
        _verified.clear()
    _verified.add(key)
    return True


def _credentials(header: str):
    """Parse a bounded, strictly encoded HTTP Basic credential header."""
    if not isinstance(header, str) or len(header) > 8192:
        return None, None
    try:
        scheme, encoded = header.split(" ", 1)
        if scheme.casefold() != "basic" or not encoded or len(encoded) > 8000:
            return None, None
        decoded = base64.b64decode(encoded, validate=True).decode("utf-8", errors="strict")
        name, password = decoded.split(":", 1)
        if not name or len(name) > 64 or not password or len(password) > 128:
            return None, None
    except (ValueError, UnicodeDecodeError, binascii.Error):
        return None, None
    return name, password


def _authenticate(header: str):
    """Returns (role or None, whether login is required)."""
    global _seen_database_users
    name, password = _credentials(header)
    env = env_users()
    required = bool(os.getenv("DATAMIND_USERS", "").strip())
    account = None
    try:
        account, any_accounts = user_store.store.lookup(name or "")
        _seen_database_users = any_accounts
    except Exception as error:
        logger.warning("Could not read database users (%s)", type(error).__name__)
    required = required or _seen_database_users

    if name is None:
        return None, required
    if account:
        return (account[1] if _password_matches(password, account[0]) else None), required
    stored = env.get(name)
    if stored:
        return (stored[1] if hmac.compare_digest(password.encode(), stored[0].encode()) else None), required
    user_store.verify_password(password, _DUMMY_HASH)
    return None, required


SESSION_SECONDS = 8 * 3600
_sessions = {}  # token -> (name, stored secret, expires at, last used)
_name_failures = {}
_header_failures = {}  # (address, name) -> times
_requests = {}
MAX_SESSIONS_PER_USER = 5
MAX_SESSIONS = 5000
MAX_NAME_FAILURES = 10  # per account, from any address, in 10 minutes


def _setting(name, default):
    try:
        return int(os.getenv(name, str(default)))
    except ValueError:
        return default


def _prune(now=None):
    """Keeps the in-memory tables from growing without limit."""
    now = now or time.time()
    idle = _setting("DATAMIND_SESSION_IDLE_SECONDS", 3600)
    for token, entry in list(_sessions.items()):
        if entry[2] < now or entry[3] + idle < now:
            _sessions.pop(token, None)
    for table, window in ((_failures, 600), (_name_failures, 600), (_header_failures, 600), (_requests, 60)):
        for key, times in list(table.items()):
            if not times or times[-1] < now - window:
                table.pop(key, None)
    for key, until in list(_locked.items()):
        if until < now:
            _locked.pop(key, None)



def _is_loopback_host_header(value: str) -> bool:
    """Accept only literal loopback hostnames in local-only mode.

    Checking the socket peer alone is insufficient: DNS rebinding can make an
    attacker-controlled hostname resolve to 127.0.0.1 while retaining that
    hostname in the HTTP Host and Origin headers.
    """
    if not isinstance(value, str) or not value or len(value) > 255:
        return False
    try:
        hostname = urlsplit("//" + value).hostname
    except ValueError:
        return False
    return (hostname or "").casefold().rstrip(".") in {"localhost", "127.0.0.1", "::1"}

def _client_wait(client):
    return _locked.get(client, 0) - time.time()


def _record_failure(client, name):
    """Counts a wrong password. Returns attempts left for this address (0 = locked)."""
    now = time.time()
    _name_failures[name] = [t for t in _name_failures.get(name, []) if t > now - 600][-MAX_NAME_FAILURES:] + [now]
    recent = [t for t in _failures.get(client, []) if t > now - 600] + [now]
    if len(recent) >= MAX_FAILURES:
        _failures.pop(client, None)
        _locked[client] = now + LOCK_SECONDS
        return 0
    _failures[client] = recent
    return MAX_FAILURES - len(recent)


def _name_blocked(name):
    return len([t for t in _name_failures.get(name, []) if t > time.time() - 600]) >= MAX_NAME_FAILURES


def _rate_limited(user, path):
    """Seconds to wait if this user sends expensive requests too quickly, else 0."""
    if path not in ("/ask", "/chat", "/ask/jobs", "/approve", "/chat/confirm") \
            and not path.startswith(("/import/", "/advanced/", "/insights/")):
        return 0
    now, limit = time.time(), _setting("DATAMIND_RATE_LIMIT_PER_MINUTE", 60)
    recent = [t for t in _requests.get(user, []) if t > now - 60]
    if len(recent) >= limit:
        return int(recent[0] + 60 - now) + 1
    _requests[user] = recent + [now]
    return 0
_failures = {}
_locked = {}
MAX_FAILURES = 3  # the third wrong password locks sign-in
LOCK_SECONDS = 30


def _locked_response(seconds):
    return JSONResponse(
        {"detail": f"Too many attempts. Wait {seconds} seconds.", "retry_after": seconds},
        status_code=429,
    )
LOGIN_PAGE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "templates", "login.html")


def _fingerprint(name):
    """Returns (stored secret, role) for an account, or None if it no longer exists."""
    try:
        account, _ = user_store.store.lookup(name)
    except Exception:
        account = None
    return account or env_users().get(name)


def _session(token):
    _prune()
    entry = _sessions.get(token)
    if not entry:
        return None, None
    account = _fingerprint(entry[0])
    if not account or account[0] != entry[1]:
        _sessions.pop(token, None)
        return None, None
    _sessions[token] = (*entry[:3], time.time())
    return entry[0], account[1]


async def _sign_in(request):
    client = request.client.host if request.client else ""
    _prune()
    wait = _client_wait(client)
    if wait > 0:
        return _locked_response(int(wait) + 1)
    try:
        content_length = request.headers.get("content-length")
        if content_length and int(content_length) > 4096:
            return JSONResponse({"detail": "Login request is too large."}, status_code=413)
        data = await request.json()
        raw_name, password = data.get("username"), data.get("password")
        if not isinstance(raw_name, str) or not isinstance(password, str):
            raise ValueError("Invalid credentials")
        name = raw_name.strip()
        if not name or len(name) > 64 or not password or len(password) > 128:
            raise ValueError("Invalid credentials")
        pair = f"{name}:{password}"
    except Exception:
        return JSONResponse({"detail": "Enter a valid username and password."}, status_code=400)
    if _name_blocked(name):
        return _locked_response(600)
    header = "Basic " + base64.b64encode(pair.encode()).decode()
    role, _ = await run_in_threadpool(_authenticate, header)
    if role is None:
        # Counted after the await, so parallel guesses are all included.
        left = _record_failure(client, name)
        if not left:
            return _locked_response(LOCK_SECONDS)
        return JSONResponse({"detail": "Wrong username or password.", "attempts_left": left},
                            status_code=401)
    account = await run_in_threadpool(_fingerprint, name)
    token = secrets.token_urlsafe(32)
    mine = sorted((t for t, e in _sessions.items() if e[0] == name), key=lambda t: _sessions[t][3])
    for old in mine[:max(0, len(mine) - MAX_SESSIONS_PER_USER + 1)]:
        _sessions.pop(old, None)
    while len(_sessions) >= MAX_SESSIONS:
        _sessions.pop(min(_sessions, key=lambda t: _sessions[t][3]), None)
    _sessions[token] = (name, account[0], time.time() + SESSION_SECONDS, time.time())
    response = JSONResponse({"ok": True})
    response.set_cookie("dm_session", token, max_age=SESSION_SECONDS, httponly=True,
                        samesite="strict",
                        secure=request.url.scheme == "https"
                        or os.getenv("DATAMIND_SECURE_COOKIES", "").casefold() == "true")
    return response


async def require_login(request, call_next):
    path = request.url.path
    if path in ("/health", "/static/theme.css", "/static/theme.js", "/static/login.js"):
        return await call_next(request)
    origin = request.headers.get("origin")
    if origin and urlsplit(origin).netloc.casefold() != request.headers.get("host", "").casefold():
        return JSONResponse({"detail": "Cross-site request blocked."}, status_code=403)
    unsafe_request = request.method.upper() not in {"GET", "HEAD", "OPTIONS"} or path == "/logout"
    if unsafe_request and request.headers.get("sec-fetch-site", "").casefold() == "cross-site":
        return JSONResponse({"detail": "Cross-site request blocked."}, status_code=403)
    if path == "/login":
        if request.method == "POST":
            return await _sign_in(request)
        with open(LOGIN_PAGE, encoding="utf-8") as page:
            return HTMLResponse(page.read())
    if path == "/logout":
        token = request.cookies.get("dm_session")
        _sessions.pop(token, None)
        response = RedirectResponse("/login", status_code=303)
        response.delete_cookie("dm_session")
        return response
    header = request.headers.get("authorization", "")
    name = _credentials(header)[0]
    client = request.client.host if request.client else ""
    if name is not None and (_name_blocked(name) or len(
            [t for t in _header_failures.get((client, name), []) if t > time.time() - 600]) >= MAX_NAME_FAILURES):
        return _locked_response(600)
    role, required = await run_in_threadpool(_authenticate, header)
    if name is not None and role is None and required:
        now = time.time()  # Basic auth guesses are limited too
        for table, key in ((_header_failures, (client, name)), (_name_failures, name)):
            table[key] = table.get(key, [])[-MAX_NAME_FAILURES:] + [now]
    if role is None and request.cookies.get("dm_session"):
        name, role = await run_in_threadpool(_session, request.cookies["dm_session"])
    if not required:
        local_peer = request.client and request.client.host in ("127.0.0.1", "::1")
        local_host = _is_loopback_host_header(request.headers.get("host", ""))
        no_forwarded_identity = not any(
            header in request.headers
            for header in ("x-forwarded-for", "x-real-ip", "forwarded")
        )
        if local_peer and local_host and no_forwarded_identity:
            return await call_next(request)
        return JSONResponse({"detail": "Set DATAMIND_USERS to allow remote access."}, status_code=403)
    if role is None:
        if request.method == "GET" and "text/html" in request.headers.get("accept", ""):
            return RedirectResponse("/login", status_code=303)
        challenge = {} if "sec-fetch-mode" in request.headers else {"WWW-Authenticate": "Basic"}
        return JSONResponse({"detail": "Login required."}, status_code=401, headers=challenge)
    wait = _rate_limited(name, path)
    if wait:
        return JSONResponse({"detail": f"Too many requests. Wait {wait} seconds.", "retry_after": wait},
                            status_code=429, headers={"Retry-After": str(wait)})
    request.state.role = role
    request.state.user = name
    needed = required_role(request.method, path)
    if RANK[role] < RANK[needed]:
        return JSONResponse({"detail": f"This action needs the {needed} role."}, status_code=403)
    return await call_next(request)
