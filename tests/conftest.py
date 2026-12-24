"""Make TestClient look like a request from this computer, which auth.py allows."""
from starlette.testclient import TestClient

_init = TestClient.__init__


def _local_init(self, *args, **kwargs):
    kwargs.setdefault("client", ("127.0.0.1", 50000))
    _init(self, *args, **kwargs)


TestClient.__init__ = _local_init


import contextlib
import threading

import pytest

from database import user_store


class MemoryUserStore:
    """Stand-in for PostgresUserStore with the same operations."""

    def __init__(self):
        self.users, self.lock = {}, threading.Lock()

    def lookup(self, name):
        return self.users.get(name), bool(self.users)

    def list(self):
        return dict(self.users)

    @contextlib.contextmanager
    def change(self):
        with self.lock:
            yield self

    def all(self):
        return dict(self.users)

    def add(self, name, hashed, role):
        self.users[name] = (hashed, role)

    def set_role(self, name, role):
        self.users[name] = (self.users[name][0], role)

    def remove(self, name):
        del self.users[name]


@pytest.fixture(autouse=True)
def memory_users(monkeypatch):
    import auth

    store = MemoryUserStore()
    monkeypatch.setattr(user_store, "store", store)
    monkeypatch.setattr(auth, "_seen_database_users", False)
    return store


@pytest.fixture(autouse=True)
def temporary_chat_memory(tmp_path, monkeypatch):
    """Keep tests out of the real datamind_memory.sqlite3."""
    import sys

    if "web" in sys.modules:
        from database.conversation_memory import SQLiteConversationMemory

        monkeypatch.setattr(sys.modules["web"], "conversation_memory",
                            SQLiteConversationMemory(tmp_path / "chat.db"))
