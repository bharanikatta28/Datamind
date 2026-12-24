import os
import unittest
from io import BytesIO
from unittest.mock import patch

os.environ.setdefault(
    "DATABASE_URL",
    "postgresql+psycopg://test:test@localhost/test",
)
os.environ.setdefault("GEMINI_API_KEY", "test-key")

import pandas as pd
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.pool import StaticPool

from database.import_operations import (
    create_table_from_dataframe,
    read_upload_file,
)
import web


class FileImportTests(unittest.TestCase):

    def setUp(self):
        self.engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )

    def tearDown(self):
        self.engine.dispose()

    def test_csv_preview_normalizes_headers_and_creates_new_table(self):
        dataframe, sheets, selected_sheet = read_upload_file(
            "sales.csv",
            b"Product Name,Units Sold\nKeyboard,4\nMouse,7\n",
        )

        self.assertEqual(list(dataframe.columns), ["product_name", "units_sold"])
        self.assertEqual(sheets, [])
        self.assertEqual(selected_sheet, "")

        inserted = create_table_from_dataframe(
            dataframe,
            "sales",
            bind=self.engine,
        )
        self.assertEqual(inserted, 2)
        self.assertTrue(inspect(self.engine).has_table("sales"))
        with self.engine.connect() as connection:
            names = connection.execute(
                text("SELECT product_name FROM sales ORDER BY units_sold")
            ).scalars().all()
        self.assertEqual(names, ["Keyboard", "Mouse"])

    def test_xlsx_selects_requested_worksheet(self):
        workbook = BytesIO()
        with pd.ExcelWriter(workbook, engine="openpyxl") as writer:
            pd.DataFrame({"Amount": [12]}).to_excel(
                writer,
                sheet_name="Summary",
                index=False,
            )
            pd.DataFrame({"Amount": [25]}).to_excel(
                writer,
                sheet_name="Details",
                index=False,
            )

        dataframe, sheets, selected_sheet = read_upload_file(
            "report.xlsx",
            workbook.getvalue(),
            "Details",
        )

        self.assertEqual(sheets, ["Summary", "Details"])
        self.assertEqual(selected_sheet, "Details")
        self.assertEqual(dataframe["amount"].tolist(), [25])

    def test_table_name_is_validated_and_existing_tables_are_not_replaced(self):
        dataframe = pd.DataFrame({"value": [1]})
        create_table_from_dataframe(
            dataframe,
            "existing",
            bind=self.engine,
        )

        with self.assertRaisesRegex(ValueError, "already exists"):
            create_table_from_dataframe(
                dataframe,
                "existing",
                bind=self.engine,
            )
        with self.assertRaisesRegex(ValueError, "Table name must start"):
            create_table_from_dataframe(
                dataframe,
                "bad-name",
                bind=self.engine,
            )

    def test_api_requires_matching_preview_before_import(self):
        csv_content = b"Item,Quantity\nNotebook,3\n"
        client = TestClient(web.app)

        with patch.object(web, "engine", self.engine):
            preview = client.post(
                "/import/preview",
                files={"file": ("inventory.csv", csv_content, "text/csv")},
                data={"table_name": "inventory"},
            )
            self.assertEqual(preview.status_code, 200, preview.text)
            self.assertFalse(inspect(self.engine).has_table("inventory"))

            payload = preview.json()
            changed_file = client.post(
                "/import/approve",
                files={
                    "file": (
                        "inventory.csv",
                        b"Item,Quantity\nNotebook,4\n",
                        "text/csv",
                    ),
                },
                data={
                    "table_name": "inventory",
                    "approval_token": payload["approval_token"],
                },
            )
            self.assertEqual(changed_file.status_code, 400)
            self.assertFalse(inspect(self.engine).has_table("inventory"))

            approved = client.post(
                "/import/approve",
                files={"file": ("inventory.csv", csv_content, "text/csv")},
                data={
                    "table_name": "inventory",
                    "approval_token": payload["approval_token"],
                },
            )
            self.assertEqual(approved.status_code, 200, approved.text)
            self.assertEqual(approved.json()["row_count"], 1)
            self.assertTrue(inspect(self.engine).has_table("inventory"))

    def test_creating_a_table_invalidates_the_schema_cache(self):
        dataframe = pd.DataFrame({"name": ["Keyboard"]})
        with patch(
            "database.schema_discovery.invalidate_schema_cache"
        ) as invalidate:
            create_table_from_dataframe(
                dataframe,
                "keyboards",
                bind=self.engine,
            )

        invalidate.assert_called_once()


if __name__ == "__main__":
    unittest.main()
