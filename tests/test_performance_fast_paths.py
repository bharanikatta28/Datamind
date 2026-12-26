from pathlib import Path

from database import schema_embeddings


def test_lexical_schema_search_avoids_embedding_model(monkeypatch):
    schema = {
        "public.products": {
            "columns": [
                {"name": "product_id", "type": "INTEGER"},
                {"name": "stock_quantity", "type": "INTEGER"},
            ],
            "primary_keys": ["product_id"],
            "foreign_keys": [],
        },
        "public.employees": {
            "columns": [
                {"name": "employee_id", "type": "INTEGER"},
                {"name": "first_name", "type": "TEXT"},
            ],
            "primary_keys": ["employee_id"],
            "foreign_keys": [],
        },
    }

    def unexpected_model_load():
        raise AssertionError("The fast lexical path must not load a transformer model")

    monkeypatch.setattr(schema_embeddings, "_get_embedding_model", unexpected_model_load)
    selected = schema_embeddings.find_relevant_schema(schema, "show current product stock", limit=4)

    assert list(selected) == ["public.products"]


def test_customer_feedback_uses_review_synonyms_and_related_table():
    schema = {
        "public.reviews": {
            "columns": [
                {"name": "review_id", "type": "INTEGER"},
                {"name": "restaurant_id", "type": "INTEGER"},
                {"name": "review_text", "type": "TEXT"},
            ],
            "primary_keys": ["review_id"],
            "foreign_keys": [{
                "references": "public.restaurants",
                "columns": ["restaurant_id"],
                "referred_columns": ["restaurant_id"],
            }],
        },
        "public.restaurants": {
            "columns": [
                {"name": "restaurant_id", "type": "INTEGER"},
                {"name": "average_rating", "type": "FLOAT"},
            ],
            "primary_keys": ["restaurant_id"],
            "foreign_keys": [],
        },
        "public.employees": {
            "columns": [{"name": "employee_id", "type": "INTEGER"}],
            "primary_keys": ["employee_id"],
            "foreign_keys": [],
        },
    }

    selected = schema_embeddings.find_relevant_schema(schema, "customer feedback", limit=4)
    assert "public.reviews" in selected
    assert "public.restaurants" in selected
    assert "public.employees" not in selected


def test_chat_answer_render_does_not_wait_for_recent_chat_refresh():
    source = (Path(__file__).resolve().parents[1] / "static" / "app.js").read_text(encoding="utf-8")
    start = source.index("async function sendMessage(message)")
    end = source.index("function disableClarificationTemplates", start)
    send_message = source[start:end]
    assert "void loadRecentChats();" in send_message
    assert "await loadRecentChats();" not in send_message
