from pathlib import Path


def test_settings_dialog_has_exactly_three_on_off_switches():
    html = (Path(__file__).resolve().parents[1] / "templates" / "index.html").read_text(
        encoding="utf-8"
    )
    assert html.count('role="switch"') == 3
    assert 'id="dark-mode-toggle"' in html
    assert 'id="skip-confirm"' in html
    assert 'id="ai-analysis-toggle"' in html
    assert "screen-mode-choice" not in html
    assert "save-settings" not in html


def test_ai_analysis_setting_requires_admin_for_non_local_requests():
    import auth

    assert auth.required_role("POST", "/settings/ai-analysis") == "admin"


def test_ai_analysis_setting_updates_runtime_and_persists(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    import web

    monkeypatch.setattr(web, "BASE_DIR", tmp_path)
    monkeypatch.delenv("DATAMIND_USERS", raising=False)
    monkeypatch.delenv("DATAMIND_ALLOW_AI_ANALYSIS", raising=False)

    client = TestClient(web.app)
    enabled = client.post("/settings/ai-analysis", json={"enabled": True})
    assert enabled.status_code == 200
    assert enabled.json()["allow_ai_analysis"] is True
    assert web._ai_analysis_enabled() is True
    assert (tmp_path / "datamind_runtime_settings.json").exists()

    disabled = client.post("/settings/ai-analysis", json={"enabled": False})
    assert disabled.status_code == 200
    assert disabled.json()["allow_ai_analysis"] is False
    assert web._ai_analysis_enabled() is False
