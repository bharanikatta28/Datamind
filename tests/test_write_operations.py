import os
import unittest

os.environ.setdefault(
    "DATABASE_URL",
    "postgresql+psycopg://test:test@localhost/test",
)
os.environ.setdefault("GEMINI_API_KEY", "test-key")

from sqlalchemy import (
    Column,
    Integer,
    MetaData,
    String,
    Table,
    create_engine,
    inspect,
    select,
)

from database.write_operations import (
    execute_write_operation,
    prepare_write_operation,
)


class WriteOperationTests(unittest.TestCase):

    def setUp(self):
        self.engine = create_engine("sqlite://")
        metadata = MetaData()
        self.products = Table(
            "products",
            metadata,
            Column("id", Integer, primary_key=True),
            Column("name", String, nullable=False),
            Column("stock", Integer, nullable=False),
        )
        metadata.create_all(self.engine)
        self.schema = {
            "products": {
                "columns": [
                    {"name": "id", "type": "INTEGER", "nullable": False},
                    {"name": "name", "type": "TEXT", "nullable": False},
                    {"name": "stock", "type": "INTEGER", "nullable": False},
                ],
            },
        }

    def tearDown(self):
        self.engine.dispose()

    def test_insert_update_and_delete_use_typed_values(self):
        inserted = execute_write_operation(
            {
                "action": "insert",
                "table": "products",
                "values": {"name": "Keyboard", "stock": "12"},
                "filters": [],
            },
            self.schema,
            bind=self.engine,
        )
        self.assertEqual(inserted["affected_rows"], 1)

        update_plan = {
            "action": "update",
            "table": "products",
            "values": {"stock": 7},
            "filters": [
                {"column": "name", "operator": "eq", "value": "Keyboard"},
            ],
        }
        preview = prepare_write_operation(
            update_plan,
            self.schema,
            bind=self.engine,
        )
        self.assertEqual(preview["estimated_rows"], 1)
        self.assertIn("UPDATE products", preview["sql"])

        updated = execute_write_operation(
            update_plan,
            self.schema,
            bind=self.engine,
        )
        self.assertEqual(updated["affected_rows"], 1)
        with self.engine.connect() as connection:
            stock = connection.execute(
                select(self.products.c.stock)
            ).scalar_one()
        self.assertEqual(stock, 7)

        deleted = execute_write_operation(
            {
                "action": "delete",
                "table": "products",
                "values": {},
                "filters": [
                    {"column": "name", "operator": "eq", "value": "Keyboard"},
                ],
            },
            self.schema,
            bind=self.engine,
        )
        self.assertEqual(deleted["affected_rows"], 1)

    def test_updates_and_deletes_require_filters(self):
        unsafe_plans = [
            {
                "action": "update",
                "table": "products",
                "values": {"stock": 0},
                "filters": [],
            },
            {
                "action": "delete",
                "table": "products",
                "values": {},
                "filters": [],
            },
        ]
        for plan in unsafe_plans:
            with self.subTest(action=plan["action"]):
                with self.assertRaisesRegex(ValueError, "at least one row filter"):
                    prepare_write_operation(
                        plan,
                        self.schema,
                        bind=self.engine,
                    )

    def test_unknown_tables_and_columns_are_rejected(self):
        with self.assertRaisesRegex(ValueError, "missing or ambiguous"):
            prepare_write_operation(
                {
                    "action": "delete",
                    "table": "customers",
                    "values": {},
                    "filters": [
                        {"column": "id", "operator": "eq", "value": 1},
                    ],
                },
                self.schema,
                bind=self.engine,
            )

        with self.assertRaisesRegex(ValueError, "not available"):
            prepare_write_operation(
                {
                    "action": "update",
                    "table": "products",
                    "values": {"secret": "x"},
                    "filters": [
                        {"column": "id", "operator": "eq", "value": 1},
                    ],
                },
                self.schema,
                bind=self.engine,
            )

    def test_drop_table_requires_approval_at_workflow_and_drops_exact_table(self):
        plan = {
            "action": "drop_table",
            "table": "products",
            "values": {},
            "filters": [],
        }
        preview = prepare_write_operation(
            plan,
            self.schema,
            bind=self.engine,
        )
        self.assertIn("DROP TABLE products", preview["sql"])
        self.assertIsNone(preview["estimated_rows"])

        result = execute_write_operation(
            plan,
            self.schema,
            bind=self.engine,
        )

        self.assertEqual(result["action"], "drop_table")
        self.assertEqual(result["table"], "products")
        self.assertIsNone(result["affected_rows"])
        self.assertFalse(inspect(self.engine).has_table("products"))

    def test_drop_table_rejects_unknown_table_and_row_constraints(self):
        with self.assertRaisesRegex(ValueError, "missing or ambiguous"):
            prepare_write_operation(
            {
                "action": "drop_table",
                "table": "customers",
            },
            self.schema,
            bind=self.engine,
            )

        with self.assertRaisesRegex(ValueError, "not values or filters"):
            prepare_write_operation(
            {
                "action": "drop_table",
                "table": "products",
                "values": {"id": 1},
            },
            self.schema,
            bind=self.engine,
            )

    def test_rename_column_preview_and_execution_preserves_rows(self):
        execute_write_operation(
            {
                "action": "insert",
                "table": "products",
                "values": {"id": 1, "name": "Tea", "stock": 10},
            },
            self.schema,
            bind=self.engine,
        )
        preview = prepare_write_operation(
            {
                "action": "rename_column",
                "table": "products",
                "column": "stock",
                "new_column": "inventory_count",
            },
            self.schema,
            bind=self.engine,
            expected_action="rename_column",
        )
        self.assertEqual(preview["action"], "rename_column")
        self.assertEqual(preview["column"], "stock")
        self.assertEqual(preview["new_column"], "inventory_count")
        self.assertIsNone(preview["estimated_rows"])
        self.assertIn("RENAME COLUMN", preview["sql"])

        result = execute_write_operation(
            {
                "action": "rename_column",
                "table": "products",
                "column": "stock",
                "new_column": "inventory_count",
            },
            self.schema,
            bind=self.engine,
            expected_action="rename_column",
            expected_sql_hash=preview["sql_hash"],
        )
        self.assertEqual(result["action"], "rename_column")
        self.assertIsNone(result["affected_rows"])

        columns = [col["name"] for col in inspect(self.engine).get_columns("products")]
        self.assertIn("inventory_count", columns)
        self.assertNotIn("stock", columns)
        with self.engine.connect() as conn:
            row = conn.execute(select(Table("products", MetaData(), autoload_with=self.engine))).one()
        self.assertEqual(row.inventory_count, 10)

    def test_rename_column_rejects_invalid_and_duplicate_names(self):
        with self.assertRaisesRegex(ValueError, "already exists"):
            prepare_write_operation(
                {
                    "action": "rename_column",
                    "table": "products",
                    "column": "stock",
                    "new_column": "name",
                },
                self.schema,
                bind=self.engine,
            )
        with self.assertRaisesRegex(ValueError, "must start with a letter"):
            prepare_write_operation(
                {
                    "action": "rename_column",
                    "table": "products",
                    "column": "stock",
                    "new_column": "bad; DROP TABLE products;--",
                },
                self.schema,
                bind=self.engine,
            )


if __name__ == "__main__":
    unittest.main()
