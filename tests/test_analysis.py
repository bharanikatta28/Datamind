from sqlalchemy import create_engine, text

from analytics_tools import chat


def test_analysis_commands():
    engine = create_engine("sqlite://")

    def cols(*pairs):
        return {"columns": [{"name": n, "type": t} for n, t in pairs]}

    schema = {
        "staff": cols(("employee_id", "INTEGER"), ("department", "TEXT")),
        "shipments": cols(("order_date", "DATE"), ("delivery_date", "DATE"), ("due_date", "DATE")),
        "sales": cols(("customer_id", "INTEGER"), ("product", "TEXT"), ("quantity", "INTEGER"),
                      ("total_amount", "NUMERIC"), ("sold_on", "DATE")),
    }
    with engine.begin() as conn:
        for name, details in schema.items():
            conn.execute(text(f"CREATE TABLE {name} ({', '.join(c['name'] + ' ' + c['type'] for c in details['columns'])})"))
        conn.execute(text("INSERT INTO staff VALUES (1, 'IT'), (2, 'IT')"))
        conn.execute(text("INSERT INTO shipments VALUES ('2025-01-01', '2025-01-05', '2025-01-03')"))
        for month in range(1, 8):
            conn.execute(text(f"INSERT INTO sales VALUES (1, 'pen', {month}, 10, '2025-0{month}-01')"))

    def ask(question):
        return chat.answer(engine, schema, chat.match(question, schema))

    assert "IT: 2" in ask("show headcount by department")
    assert "delivered late: 1" in ask("delivery performance")
    assert ask("churn risk").startswith("1 of 1")
    assert "pen: 8" in ask("forecast demand")
    assert "rose 0.0%" in ask("business insights")
