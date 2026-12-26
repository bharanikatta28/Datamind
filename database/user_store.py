"""Login accounts, kept in PostgreSQL in their own schema (datamind_auth).

The schema is hidden from schema discovery and refused by SQL validation, so chat,
reports, exports and table deletion cannot reach it. Only scrypt hashes are stored.
"""
import hashlib
import hmac
import re
import secrets
from contextlib import contextmanager

from sqlalchemy import text

ROLES = ("viewer", "analyst", "manager", "admin")
USERNAME = re.compile(r"[A-Za-z0-9._-]{1,64}")
MIN_PASSWORD, MAX_PASSWORD = 8, 128
_N, _R, _P = 2 ** 14, 8, 1


def _scrypt(password: str, salt: bytes, n: int, r: int, p: int) -> bytes:
    return hashlib.scrypt(password.encode(), salt=salt, n=n, r=r, p=p, dklen=32)


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    return f"scrypt${_N}${_R}${_P}${salt.hex()}${_scrypt(password, salt, _N, _R, _P).hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        kind, n, r, p, salt, digest = stored.split("$")
        # Accept only the work factor and encoded lengths this application
        # creates. Never let a corrupted/hostile DB row request excessive
        # scrypt memory or CPU during login.
        if kind != "scrypt" or (int(n), int(r), int(p)) != (_N, _R, _P):
            return False
        salt_bytes = bytes.fromhex(salt)
        digest_bytes = bytes.fromhex(digest)
        if len(salt_bytes) != 16 or len(digest_bytes) != 32:
            return False
        actual = _scrypt(password, salt_bytes, _N, _R, _P)
        return hmac.compare_digest(actual, digest_bytes)
    except (ValueError, TypeError, OverflowError):
        return False


class _Accounts:
    """Operations inside one open transaction."""

    def __init__(self, conn):
        self.conn = conn

    def all(self) -> dict:
        rows = self.conn.execute(text("SELECT username, password_hash, role FROM datamind_auth.users"))
        return {name: (hashed, role) for name, hashed, role in rows}

    def add(self, name, hashed, role):
        self.conn.execute(text("INSERT INTO datamind_auth.users (username, password_hash, role) "
                               "VALUES (:n, :h, :r)"), {"n": name, "h": hashed, "r": role})

    def set_role(self, name, role):
        self.conn.execute(text("UPDATE datamind_auth.users SET role = :r WHERE username = :n"),
                          {"n": name, "r": role})

    def remove(self, name):
        self.conn.execute(text("DELETE FROM datamind_auth.users WHERE username = :n"), {"n": name})


class PostgresUserStore:
    def __init__(self, engine=None):
        self._engine = engine

    @property
    def engine(self):
        if self._engine is None:
            from database.connection import engine
            self._engine = engine
        return self._engine

    def _exists(self, conn) -> bool:
        return conn.scalar(text("SELECT to_regclass('datamind_auth.users')")) is not None

    def lookup(self, name: str):
        """(account or None, whether any account exists). Never creates anything."""
        with self.engine.connect() as conn:
            if not self._exists(conn):
                return None, False
            row = conn.execute(text("SELECT password_hash, role FROM datamind_auth.users "
                                    "WHERE username = :n"), {"n": name}).first()
            if row:
                return (row[0], row[1]), True
            return None, conn.scalar(text("SELECT 1 FROM datamind_auth.users LIMIT 1")) is not None

    def list(self) -> dict:
        with self.engine.connect() as conn:
            return _Accounts(conn).all() if self._exists(conn) else {}

    @contextmanager
    def change(self):
        """One locked transaction, so two admins cannot both remove 'the other' admin."""
        with self.engine.begin() as conn:
            conn.execute(text("SELECT pg_advisory_xact_lock(hashtext('datamind_auth.users'))"))
            if not self._exists(conn):
                conn.execute(text("CREATE SCHEMA IF NOT EXISTS datamind_auth"))
                conn.execute(text("REVOKE ALL ON SCHEMA datamind_auth FROM PUBLIC"))
                conn.execute(text(
                    "CREATE TABLE datamind_auth.users ("
                    "username VARCHAR(64) PRIMARY KEY, password_hash TEXT NOT NULL, "
                    "role VARCHAR(16) NOT NULL CHECK (role IN ('viewer','analyst','manager','admin')), "
                    "created_at TIMESTAMPTZ NOT NULL DEFAULT now())"))
            yield _Accounts(conn)


store = PostgresUserStore()
