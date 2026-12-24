import os

import pytest

os.environ.setdefault("DATABASE_URL", "postgresql+psycopg://test:test@localhost/test")
os.environ.setdefault("GEMINI_API_KEY", "test-key")

from agents.visualization_agent import VisualizationAgent
from analytics_tools import pdf_report
from orchestration.workflow import _infer_chart_type


def test_pdf_report():
    history = [(f"2025-{m:02d}", m * 10.0) for m in range(1, 7)]
    quality = {"rows": 6, "duplicate_rows": 0, "missing_values": {"a": 1}, "negative_values": {}}
    assert pdf_report.build("sales.amount", history, [("2025-07", 70.0)], quality).startswith(b"%PDF")


@pytest.mark.parametrize("kind", ["donut", "area", "scatter", "histogram", "hbar"])
def test_new_chart_types(kind, tmp_path):
    data = [{"a": 1, "b": 2}, {"a": 2, "b": 3}]
    assert VisualizationAgent().run(data, kind, "a", "b", tmp_path / "c.html")


def test_named_chart_type_wins():
    assert _infer_chart_type("donut chart of sales share", {}) == "donut"
    assert _infer_chart_type("bar chart of monthly sales", {}) == "bar"
    assert _infer_chart_type("monthly sales", {}) == "line"
