import base64
import os

os.environ.setdefault("DATABASE_URL", "postgresql+psycopg://test:test@localhost/test")
os.environ.setdefault("GEMINI_API_KEY", "test-key")

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from admin_routes import router
from agents.validation_agent import SQLValidationAgent
from auth import require_login
from database import user_store


def basic(name, password):
    return {"Authorization": "Basic " + base64.b64encode(f"{name}:{password}".encode()).decode()}


@pytest.fixture
def client(monkeypatch):
    monkeypatch.delenv("DATAMIND_USERS", raising=False)
    app = FastAPI()
    app.middleware("http")(require_login)
    app.include_router(router)

    @app.get("/whoami")
    def whoami():
        return {}

    return TestClient(app)


def add(client, name, role, headers=None, password="long-password"):
    return client.post("/admin/users", json={"username": name, "password": password, "role": role},
                       headers=headers or {})


BOSS = basic("boss", "long-password")


def test_first_user_must_be_admin_then_login_is_required(client):
    assert add(client, "vee", "viewer").status_code == 409
    assert add(client, "boss", "admin").status_code == 201
    assert client.get("/admin/users").status_code == 401
    assert client.get("/admin/users", headers=BOSS).status_code == 200
    assert client.get("/admin/users", headers=basic("boss", "wrong-password")).status_code == 401


def test_passwords_are_stored_hashed_and_never_returned(client, memory_users):
    add(client, "boss", "admin")
    stored = memory_users.users["boss"][0]
    assert stored.startswith("scrypt$") and "long-password" not in stored
    assert user_store.verify_password("long-password", stored)
    assert not user_store.verify_password("long-passworD", stored)
    body = client.get("/admin/users", headers=BOSS).text
    assert "scrypt" not in body and "long-password" not in body


def test_only_admins_can_manage_users(client):
    add(client, "boss", "admin")
    add(client, "mina", "manager", BOSS)
    mina = basic("mina", "long-password")
    for response in (client.get("/admin", headers=mina), client.get("/admin/users", headers=mina),
                     add(client, "x", "admin", mina),
                     client.patch("/admin/users/mina", json={"role": "admin"}, headers=mina),
                     client.delete("/admin/users/boss", headers=mina)):
        assert response.status_code == 403


def test_role_change_and_removal_apply_at_once(client):
    add(client, "boss", "admin")
    add(client, "sam", "admin", BOSS)
    sam = basic("sam", "long-password")
    assert client.get("/admin/users", headers=sam).status_code == 200
    assert client.patch("/admin/users/sam", json={"role": "viewer"}, headers=BOSS).status_code == 200
    assert client.get("/admin/users", headers=sam).status_code == 403
    assert client.delete("/admin/users/sam", headers=BOSS).status_code == 200
    assert client.get("/whoami", headers=sam).status_code == 401


def test_last_admin_cannot_be_removed_or_demoted(client):
    add(client, "boss", "admin")
    assert client.delete("/admin/users/boss", headers=BOSS).status_code == 409
    assert client.patch("/admin/users/boss", json={"role": "viewer"}, headers=BOSS).status_code == 409


@pytest.mark.parametrize("name,password,role", [
    ("a:b", "long-password", "admin"), ("", "long-password", "admin"),
    ("ok", "short", "admin"), ("ok", "long-password", "root")])
def test_bad_input_is_refused(client, name, password, role):
    assert add(client, name, role, password=password).status_code == 422


def test_datamind_users_still_works_as_fallback(client, monkeypatch):
    monkeypatch.setenv("DATAMIND_USERS", "asha:env-password:admin")
    asha = basic("asha", "env-password")
    assert client.get("/admin/users", headers=asha).status_code == 200
    assert add(client, "asha", "viewer", asha).status_code == 409
    assert add(client, "vee", "viewer", asha).status_code == 201
    assert client.delete("/admin/users/asha", headers=asha).status_code == 409
    listed = {u["username"]: u["source"] for u in
              client.get("/admin/users", headers=asha).json()["users"]}
    assert listed == {"asha": "DATAMIND_USERS", "vee": "database"}


def test_database_account_wins_over_environment(client, memory_users, monkeypatch):
    memory_users.add("asha", user_store.hash_password("new-password"), "viewer")
    monkeypatch.setenv("DATAMIND_USERS", "asha:env-password:admin")
    assert client.get("/whoami", headers=basic("asha", "env-password")).status_code == 401
    assert client.get("/whoami", headers=basic("asha", "new-password")).status_code == 200


def test_database_outage_keeps_fallback_and_stays_closed(client, memory_users, monkeypatch):
    add(client, "boss", "admin")
    assert client.get("/whoami", headers=BOSS).status_code == 200

    def down(name):
        raise ConnectionError("database down")

    monkeypatch.setattr(memory_users, "lookup", down)
    assert client.get("/whoami").status_code == 401
    monkeypatch.setenv("DATAMIND_USERS", "asha:env-password:admin")
    assert client.get("/whoami", headers=basic("asha", "env-password")).status_code == 200


@pytest.mark.parametrize("sql", [
    "SELECT password_hash FROM datamind_auth.users",
    'WITH users AS (SELECT 1 AS a) SELECT password_hash FROM "datamind_auth".users',
    'SELECT password_hash FROM U&"datamind\\005Fauth".users',
    "SELECT database_to_xml(true, false, '')"])
def test_chat_sql_cannot_reach_accounts(sql):
    with pytest.raises(ValueError):
        SQLValidationAgent().run(sql, schema={"public.sales": {"columns": []}})
