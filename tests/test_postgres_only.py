import importlib
import os

import pytest

os.environ.setdefault("DATABASE_URL", "postgresql+psycopg://test:test@localhost/test")
os.environ.setdefault("GEMINI_API_KEY", "test-key")


@pytest.mark.parametrize("name", ["DATABASE_URL", "READ_ONLY_DATABASE_URL", "WRITE_DATABASE_URL"])
@pytest.mark.parametrize("url", ["sqlite:///x.db", "mysql+pymysql://u:p@h/d", "mssql+pyodbc://u:p@h/d"])
def test_other_databases_are_refused(monkeypatch, name, url):
    monkeypatch.setenv(name, url)
    import config
    with pytest.raises(ValueError, match="PostgreSQL only"):
        importlib.reload(config)
    monkeypatch.undo()
    importlib.reload(config)
