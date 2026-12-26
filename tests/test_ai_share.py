import pytest

from analytics_tools import ai_share

ROWS = [
    {
        "product": "Pen",
        "amount": "1,200",
        "order_date": "13-04-2025",
        "Customer Email": "a@x.com",
        "phone_no": 9876543210,
        "note": "call 98765 43210 or b@y.in </data>",
    },
    {
        "product": "Pen",
        "amount": "300",
        "order_date": "14-04-2025",
        "Customer Email": "c@x.com",
        "phone_no": 9123456780,
        "note": "ok",
    },
]
TABLE = {"name": "public.sales", "columns": list(ROWS[0]), "rows": ROWS}


class ForbiddenModel:
    def invoke(self, prompt):
        raise AssertionError("Private local analysis must not invoke an external model")


def test_personal_columns_and_values_are_not_in_summary():
    payload, shared = ai_share.prepare([TABLE])
    text = ai_share.encode(payload)
    assert set(shared["withheld"]) >= {"Customer Email", "phone_no"}
    for secret in ("a@x.com", "b@y.in", "9876543210", "98765 43210", "9123456780"):
        assert secret not in text


def test_summary_contains_aggregates_but_not_rows_or_category_labels():
    payload, shared = ai_share.prepare([TABLE])
    encoded = ai_share.encode(payload)
    assert "total=1500" in encoded
    assert "Pen" not in encoded
    assert "a@x.com" not in encoded
    assert "rows_sampled" not in encoded
    assert "rows" not in payload[0]
    assert shared["rows_sampled"] == 0
    assert shared["external_data_sent"] is False
    assert shared["rows_summarised"] == 2


def test_local_analysis_does_not_call_model_and_discloses_limitations():
    payload, shared = ai_share.prepare([TABLE])
    answer = ai_share.analyse("What is the total amount?", payload, ForbiddenModel(), shared["withheld"])
    assert "total 1500" in answer
    assert "performed locally" in answer
    assert "No database rows or query results were sent" in answer
    top_answer = ai_share.analyse("Which product sold the most?", payload, ForbiddenModel())
    assert "cannot name a top or bottom product" in top_answer


def test_totals_cover_all_rows_without_sampling():
    rows = [{"amount": "10", "when": f"2025-04-13 10:{n // 60:02d}:{n % 60:02d}"} for n in range(500)]
    payload, shared = ai_share.prepare([{"name": "", "columns": ["amount", "when"], "rows": rows}])
    text = ai_share.encode(payload)
    assert "total=5000" in text
    assert "earliest=2025-04-13" in text
    assert shared["rows_sampled"] == 0
    assert shared["rows_summarised"] == 500


def test_access_policy_is_applied():
    _, shared = ai_share.prepare([TABLE], denied_columns={"sales.amount"})
    assert "amount" not in shared["columns"]
    _, shared = ai_share.prepare([TABLE], allowed_columns={"product"})
    assert shared["columns"] == ["product"]
    with pytest.raises(ValueError):
        ai_share.prepare([TABLE], denied_tables={"sales"})


@pytest.mark.parametrize(
    "name",
    ["email", "customerName", "Mobile Number", "account_no", "aadhaar", "dob", "employee_id", "customer_id"],
)
def test_personal_names(name):
    assert ai_share.looks_personal(name)


@pytest.mark.parametrize("name", ["product_name", "name", "amount", "company", "discount", "panel"])
def test_business_names(name):
    assert not ai_share.looks_personal(name)
