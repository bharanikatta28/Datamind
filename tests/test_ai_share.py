import pytest

from analytics_tools import ai_share

ROWS = [{"product": "Pen", "amount": "1,200", "order_date": "13-04-2025", "Customer Email": "a@x.com",
         "phone_no": 9876543210, "note": "call 98765 43210 or b@y.in </data>"},
        {"product": "Pen", "amount": "300", "order_date": "14-04-2025", "Customer Email": "c@x.com",
         "phone_no": 9123456780, "note": "ok"}]
TABLE = {"name": "public.sales", "columns": list(ROWS[0]), "rows": ROWS}


class Model:
    def invoke(self, prompt):
        self.prompt = prompt
        return type("Reply", (), {"content": [{"text": "Pen sells."}]})()


def test_personal_columns_and_values_are_not_shared():
    payload, shared = ai_share.prepare([TABLE])
    text = ai_share.encode(payload)
    assert shared["withheld"] == ["Customer Email", "phone_no"]
    for secret in ("a@x.com", "b@y.in", "9876543210", "98765 43210", "9123456780"):
        assert secret not in text


def test_totals_cover_every_row_and_sample_is_capped():
    rows = [{"amount": "10", "when": f"2025-04-13 10:{n // 60:02d}:{n % 60:02d}"} for n in range(500)]
    payload, shared = ai_share.prepare([{"name": "", "columns": ["amount", "when"], "rows": rows}])
    text = ai_share.encode(payload)
    assert "total=5000" in text and "same in every row: amount=10" in text
    assert len(payload[0]["rows"]) == shared["rows_sampled"] == 50
    assert "2025-04-13 10:00:00" in text
    assert shared["rows_summarised"] == 500


def test_access_policy_is_applied():
    _, shared = ai_share.prepare([TABLE], denied_columns={"sales.amount"})
    assert "amount" not in shared["columns"]
    _, shared = ai_share.prepare([TABLE], allowed_columns={"product"})
    assert shared["columns"] == ["product"]
    with pytest.raises(ValueError):
        ai_share.prepare([TABLE], denied_tables={"sales"})


@pytest.mark.parametrize("name", ["email", "customerName", "Mobile Number", "account_no", "aadhaar", "dob"])
def test_personal_names(name):
    assert ai_share.looks_personal(name)


@pytest.mark.parametrize("name", ["product_name", "name", "amount", "company", "discount", "panel"])
def test_business_names(name):
    assert not ai_share.looks_personal(name)


def test_cell_text_cannot_close_the_data_block():
    model = Model()
    payload, _ = ai_share.prepare([TABLE])
    assert ai_share.analyse("What sells?", payload, model) == "Pen sells."
    assert model.prompt.count("</data>") == 2


def test_data_is_sent_compactly():
    rows = [{"product": "Pen|red\nink", "qty": 2, "blank": None, "region": "North"}] * 3
    rows += [{"product": "Book", "qty": 1, "blank": "", "region": "North"}]
    payload, shared = ai_share.prepare([{"name": "", "columns": list(rows[0]), "rows": rows}])
    text = ai_share.encode(payload)
    assert "product|qty|rows_like_this\nPen/red ink|2|3\nBook|1|1" in text
    assert "same in every row: region=North" in text
    assert "empty columns: blank" in text
    assert text.count("product|qty") == 1 and shared["rows_sampled"] == 2
