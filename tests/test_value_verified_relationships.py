from sqlalchemy import create_engine, text

from database.relationships import infer_value_verified_relationships


def test_spreadsheet_import_relationship_is_inferred_only_after_value_validation():
    engine = create_engine("sqlite+pysqlite:///:memory:")
    with engine.begin() as connection:
        connection.execute(text("CREATE TABLE orders (order_id INTEGER, customer_id INTEGER)"))
        connection.execute(text("CREATE TABLE order_items (order_id INTEGER, product_id INTEGER)"))
        connection.execute(text("CREATE TABLE products (product_id INTEGER)"))
        connection.execute(text("INSERT INTO orders VALUES (1, 10), (2, 20)"))
        connection.execute(text("INSERT INTO order_items VALUES (1, 101), (1, 102), (2, 101)"))
        connection.execute(text("INSERT INTO products VALUES (101), (102)"))
    schema = {
        "main.orders": {"columns": [
            {"name": "order_id", "type": "INTEGER"},
            {"name": "customer_id", "type": "INTEGER"},
        ], "primary_keys": [], "foreign_keys": []},
        "main.order_items": {"columns": [
            {"name": "order_id", "type": "INTEGER"},
            {"name": "product_id", "type": "INTEGER"},
        ], "primary_keys": [], "foreign_keys": []},
        "main.products": {"columns": [{"name": "product_id", "type": "INTEGER"}],
                           "primary_keys": [], "foreign_keys": []},
    }
    with engine.connect() as connection:
        infer_value_verified_relationships(schema, connection)
    inferred = schema["main.order_items"]["inferred_foreign_keys"]
    assert {item["references"] for item in inferred} == {"main.orders", "main.products"}
    assert all(item["validation"] == "unique_parent_and_zero_orphans" for item in inferred)
    engine.dispose()


def test_orphan_child_values_prevent_inferred_relationship():
    engine = create_engine("sqlite+pysqlite:///:memory:")
    with engine.begin() as connection:
        connection.execute(text("CREATE TABLE customers (customer_id INTEGER)"))
        connection.execute(text("CREATE TABLE orders (order_id INTEGER, customer_id INTEGER)"))
        connection.execute(text("INSERT INTO customers VALUES (10)"))
        connection.execute(text("INSERT INTO orders VALUES (1, 10), (2, 999)"))
    schema = {
        "main.customers": {"columns": [{"name": "customer_id", "type": "INTEGER"}],
                           "primary_keys": [], "foreign_keys": []},
        "main.orders": {"columns": [
            {"name": "order_id", "type": "INTEGER"},
            {"name": "customer_id", "type": "INTEGER"},
        ], "primary_keys": [], "foreign_keys": []},
    }
    with engine.connect() as connection:
        infer_value_verified_relationships(schema, connection)
    assert schema["main.orders"]["inferred_foreign_keys"] == []
    engine.dispose()
