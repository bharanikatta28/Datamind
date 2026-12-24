import pytest

from agents.validation_agent import SQLValidationAgent

SCHEMA = {"public.sales": {"columns": [{"name": "product_name"}, {"name": "line_total"}]}}


def test_order_by_an_output_name_is_allowed():
    SQLValidationAgent().run(
        "SELECT product_name, SUM(line_total) AS total_revenue FROM public.sales "
        "GROUP BY product_name ORDER BY total_revenue DESC LIMIT 10", schema=SCHEMA)


@pytest.mark.parametrize("sql", [
    "SELECT product_name FROM public.sales ORDER BY total_revenue",
    "SELECT 1 AS hidden FROM public.sales ORDER BY hidden + 0",
    "SELECT 1 AS hidden FROM public.sales WHERE hidden > 0",
])
def test_unknown_columns_are_still_rejected(sql):
    with pytest.raises(ValueError):
        SQLValidationAgent().run(sql, schema=SCHEMA)
