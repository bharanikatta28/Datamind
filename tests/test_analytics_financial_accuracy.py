from agents.analytics_agent import AnalyticsAgent


def analyse(rows, metric):
    return AnalyticsAgent().run({"rows": rows}, metric, include_summary=True)


def test_profit_loss_requires_separate_revenue_and_cogs():
    result = analyse([{"revenue": 100, "expenses": 40}], "profit_loss")
    assert result["metrics"] == {"total_revenue": 100.0}
    assert "gross_profit" not in result["metrics"]
    assert "net_profit" not in result["metrics"]
    assert "validated COGS" in result["message"]


def test_profit_loss_does_not_treat_cogs_as_operating_expenses():
    result = analyse([{"revenue": 100, "cogs": 40}], "profit_loss")
    assert result["metrics"]["gross_profit"] == 60
    assert "net_profit" not in result["metrics"]
    assert "operating expenses" in result["message"]


def test_net_profit_requires_all_three_complete_measures():
    result = analyse(
        [{"revenue": 100, "cogs": 40, "operating_expenses": 10},
         {"revenue": 200, "cogs": 80, "operating_expenses": 20}],
        "profit_loss",
    )
    assert result["metrics"]["gross_profit"] == 180
    assert result["metrics"]["net_profit"] == 150


def test_any_missing_financial_component_blocks_profit_calculation():
    result = analyse(
        [{"revenue": 100, "cogs": 40, "operating_expenses": 10},
         {"revenue": 200, "cogs": None, "operating_expenses": 20}],
        "profit_loss",
    )
    assert "gross_profit" not in result["metrics"]
    assert "net_profit" not in result["metrics"]


def test_multiple_currencies_are_never_summed_together():
    result = analyse(
        [{"revenue": 100, "currency_code": "INR"},
         {"revenue": 20, "currency_code": "USD"}],
        "revenue",
    )
    assert result["metrics"] == {}
    assert "multiple currencies" in result["message"]


def test_single_currency_can_be_summarized():
    result = analyse(
        [{"revenue": 100, "currency_code": "INR"},
         {"revenue": 20, "currency_code": "INR"}],
        "revenue",
    )
    assert result["metrics"]["total_revenue"] == 120
