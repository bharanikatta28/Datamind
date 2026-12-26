import os

os.environ.setdefault("DATABASE_URL", "postgresql+psycopg://test:test@localhost/test")
os.environ.setdefault("GEMINI_API_KEY", "test-key")

import base64
from datetime import date

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.pool import StaticPool

from analytics_tools import routes
from auth import require_login

SCHEMA = {"main.sales": {"columns": [
    {"name": "id", "type": "INTEGER", "nullable": False},
    {"name": "sold_on", "type": "DATE", "nullable": True},
    {"name": "amount", "type": "NUMERIC(10, 2)", "nullable": True}], "primary_keys": ["id"]}}


@pytest.fixture
def client(monkeypatch):
    engine = create_engine("sqlite://", poolclass=StaticPool,
                           connect_args={"check_same_thread": False})
    today = date.today()
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE sales (id INTEGER PRIMARY KEY, sold_on DATE, amount NUMERIC)"))
        for i in range(1, 10):
            month = today.month - i
            year = today.year + (month - 1) // 12
            month = (month - 1) % 12 + 1
            conn.execute(text("INSERT INTO sales (sold_on, amount) VALUES (:d, :a)"),
                         {"d": date(year, month, 5), "a": 100 + i * 10})
    schema = {"sales": SCHEMA["main.sales"]}
    monkeypatch.setattr(routes, "read_only_engine", engine)
    monkeypatch.setattr(routes, "_schema", lambda: schema)
    app = FastAPI()
    app.middleware("http")(require_login)
    app.include_router(routes.router)
    return TestClient(app)


PARAMS = {"table": "sales", "date_column": "sold_on", "amount_column": "amount"}


def test_excel_and_pdf_download(client):
    xlsx = client.get("/insights/report.xlsx", params=PARAMS)
    assert xlsx.status_code == 200
    assert xlsx.content[:2] == b"PK"
    assert "attachment" in xlsx.headers["content-disposition"]
    pdf = client.get("/insights/report.pdf", params=PARAMS)
    assert pdf.status_code == 200
    assert pdf.content.startswith(b"%PDF")


def test_summary_endpoint_and_role(client, monkeypatch):
    body = client.get("/insights/summary", params=PARAMS).json()
    assert body["highlights"] and body["recommendations"]
    assert {r["priority"] for r in body["recommendations"]} <= {"high", "medium", "low"}
    monkeypatch.setenv("DATAMIND_USERS", "v:strong-password:viewer")
    token = base64.b64encode(b"v:strong-password").decode()
    assert client.get("/insights/summary", params=PARAMS,
                      headers={"Authorization": f"Basic {token}"}).status_code == 403


def test_error_is_json_detail_the_page_can_show(client):
    bad = client.get("/insights/report.pdf", params={**PARAMS, "amount_column": "nope"})
    assert bad.status_code == 422
    assert "detail" in bad.json()


def test_viewer_cannot_download_but_analyst_can(client, monkeypatch):
    monkeypatch.setenv("DATAMIND_USERS", "v:strong-password:viewer,a:strong-password:analyst")

    def get(name):
        token = base64.b64encode(f"{name}:strong-password".encode()).decode()
        return client.get("/insights/report.xlsx", params=PARAMS, headers={"Authorization": f"Basic {token}"})

    viewer = get("v")
    assert viewer.status_code == 403
    assert "analyst" in viewer.json()["detail"]
    assert get("a").status_code == 200


def test_export_csv_and_excel(client):
    csv_response = client.get("/insights/export.csv", params={"table": "sales"})
    assert csv_response.status_code == 200
    assert csv_response.headers["content-type"].startswith("text/csv")
    assert 'filename="sales.csv"' in csv_response.headers["content-disposition"]
    lines = csv_response.text.lstrip("\ufeff").splitlines()
    assert lines[0] == "id,sold_on,amount" and len(lines) == 10
    xlsx = client.get("/insights/export.xlsx", params={"table": "sales"})
    assert xlsx.status_code == 200 and xlsx.content[:2] == b"PK"


def test_export_unknown_table_is_refused(client):
    assert client.get("/insights/export.csv", params={"table": "secrets"}).status_code == 422
    assert client.get("/insights/export.xlsx", params={"table": "secrets"}).status_code == 422


def test_viewer_cannot_export(client, monkeypatch):
    monkeypatch.setenv("DATAMIND_USERS", "v:strong-password:viewer")
    token = base64.b64encode(b"v:strong-password").decode()
    response = client.get("/insights/export.csv", params={"table": "sales"},
                          headers={"Authorization": f"Basic {token}"})
    assert response.status_code == 403


def test_page_has_report_buttons():
    html = open("templates/index.html", encoding="utf-8").read()
    for element_id in ("reports-button", "reports-dialog", "report-table", "report-date",
                       "report-amount", "report-period", "download-excel", "download-pdf", "export-csv", "export-xlsx", "reports-status"):
        assert f'id="{element_id}"' in html
    assert "/static/reports.js" in html
    assert os.path.exists("static/reports.js")
