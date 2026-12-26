import base64

from fastapi import FastAPI
from fastapi.testclient import TestClient

from auth import require_login


def test_roles(monkeypatch):
    monkeypatch.setenv("DATAMIND_USERS", "v:strong-password:viewer,a:strong-password:admin")
    app = FastAPI()
    app.middleware("http")(require_login)
    app.post("/tables/delete")(lambda: {})
    client = TestClient(app)

    def login(name, password="strong-password"):
        token = base64.b64encode(f"{name}:{password}".encode()).decode()
        return client.post("/tables/delete", headers={"Authorization": f"Basic {token}"}).status_code

    assert client.post("/tables/delete").status_code == 401
    assert login("a", "wrong") == 401
    assert login("v") == 403
    assert login("a") == 200
