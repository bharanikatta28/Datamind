from pathlib import Path

from agents.visualization_agent import VisualizationAgent


def test_currency_chart_uses_currency_prefix_and_two_decimal_format(tmp_path):
    output = VisualizationAgent().run(
        [{"month": "2025-01", "revenue": 1234.5}],
        chart_type="bar", x="month", y="revenue",
        value_format="currency:INR", output_path=tmp_path / "revenue.html",
    )
    html = Path(output).read_text(encoding="utf-8")
    assert "₹" in html
    assert ",.2f" in html


def test_percentage_chart_uses_percentage_axis_format(tmp_path):
    output = VisualizationAgent().run(
        [{"month": "2025-01", "gross_margin_pct": 17.25}],
        chart_type="line", x="month", y="gross_margin_pct",
        value_format="percentage", output_path=tmp_path / "margin.html",
    )
    html = Path(output).read_text(encoding="utf-8")
    assert "ticksuffix" in html
    assert "%" in html


def test_pie_chart_hover_uses_currency_symbol(tmp_path):
    output = VisualizationAgent().run(
        [{"category": "A", "revenue": 1200.25}, {"category": "B", "revenue": 800.0}],
        chart_type="pie", x="category", y="revenue",
        value_format="currency:INR", output_path=tmp_path / "pie.html",
    )
    html = Path(output).read_text(encoding="utf-8")
    assert "₹%{value:,.2f}" in html
