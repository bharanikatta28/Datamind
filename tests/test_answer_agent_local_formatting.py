from agents.answer_agent import AnswerAgent


def test_inr_financial_values_use_indian_grouping_and_two_decimals():
    answer = AnswerAgent().run(
        row_count=1,
        rows=[{"currency_code": "INR"}],
        metrics={"total_revenue": 14118872.5},
    )
    assert "₹1,41,18,872.50" in answer


def test_unknown_or_non_inr_currency_is_not_assumed_to_be_inr():
    answer = AnswerAgent().run(
        row_count=1,
        rows=[{"currency_code": "USD"}],
        metrics={"total_revenue": 1234.5},
    )
    assert "$1,234.50" in answer
    assert "₹" not in answer


def test_aggregate_single_row_is_not_described_as_one_source_record():
    answer = AnswerAgent().run(
        row_count=1,
        rows=[{"total_revenue": 5000}],
        question="What is total revenue?",
        aggregate_result=True,
    )
    assert "aggregated result row" in answer
    assert "not a single source record" in answer
