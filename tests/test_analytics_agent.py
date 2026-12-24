import unittest
from datetime import datetime

from agents.analytics_agent import AnalyticsAgent


class AnalyticsAgentTests(unittest.TestCase):

    def test_selects_few_meaningful_metrics_instead_of_every_numeric_column(self):
        result = AnalyticsAgent().run(
            {
                "rows": [
                    {
                        "product_id": 1,
                        "quantity": 2,
                        "unit_price": 10.0,
                        "discount_rate": 0.1,
                        "active": True,
                    },
                    {
                        "product_id": 2,
                        "quantity": 4,
                        "unit_price": 20.0,
                        "discount_rate": 0.2,
                        "active": False,
                    },
                ],
            },
            metric=None,
            include_summary=True,
        )

        self.assertEqual(result["metrics"]["rows_analyzed"], 2)
        self.assertEqual(result["metrics"]["quantity_total"], 6.0)
        self.assertEqual(result["metrics"]["unit_price_average"], 15.0)
        self.assertNotIn("discount_rate_average", result["metrics"])
        self.assertNotIn("quantity_minimum", result["metrics"])
        self.assertNotIn("product_id_total", result["metrics"])
        self.assertNotIn("active_total", result["metrics"])
        self.assertIn("quantity, unit_price", result["message"])

    def test_reports_row_count_when_no_numeric_measures_are_available(self):
        result = AnalyticsAgent().run(
            {
                "rows": [
                    {"name": "Keyboard"},
                    {"name": "Mouse"},
                ],
            },
            metric=None,
            include_summary=True,
        )

        self.assertEqual(result["metrics"], {"rows_analyzed": 2})
        self.assertIn("No numeric columns", result["message"])
        self.assertIn("totals and averages", result["message"])

    def test_requested_metric_name_is_prioritized(self):
        result = AnalyticsAgent().run(
            {
                "rows": [
                    {"quantity": 2, "unit_price": 10.0},
                    {"quantity": 4, "unit_price": 20.0},
                ],
            },
            metric="unit price",
            include_summary=True,
        )

        self.assertEqual(result["metrics"]["unit_price_average"], 15.0)
        self.assertNotIn("quantity_total", result["metrics"])

    def test_requested_aggregation_overrides_default_measure_summary(self):
        result = AnalyticsAgent().run(
            {
                "rows": [
                    {"quantity": 2, "unit_price": 10.0},
                    {"quantity": 4, "unit_price": 20.0},
                ],
            },
            metric="average",
            include_summary=True,
        )

        self.assertEqual(result["metrics"]["quantity_average"], 3.0)
        self.assertEqual(result["metrics"]["unit_price_average"], 15.0)
        self.assertNotIn("quantity_total", result["metrics"])

    def test_date_columns_are_not_treated_as_numeric_measures(self):
        result = AnalyticsAgent().run(
            {
                "rows": [
                    {
                        "created_at": datetime(2026, 1, 1),
                        "quantity": 2,
                    },
                    {
                        "created_at": datetime(2026, 1, 2),
                        "quantity": 4,
                    },
                ],
            },
            metric=None,
            include_summary=True,
        )

        self.assertEqual(result["metrics"]["quantity_total"], 6.0)
        self.assertNotIn("created_at_total", result["metrics"])
        self.assertNotIn("created_at_average", result["metrics"])

    def test_single_row_returns_values_without_redundant_statistics(self):
        result = AnalyticsAgent().run(
            {
                "rows": [{"unit_price": 12.5, "discount_rate": 0.1}],
            },
            metric="average",
            include_summary=True,
        )

        self.assertEqual(result["metrics"]["unit_price"], 12.5)
        self.assertNotIn("discount_rate", result["metrics"])
        self.assertNotIn("unit_price_average", result["metrics"])
        self.assertIn("returned numeric values", result["message"])

    def test_preserves_requested_revenue_summary(self):
        result = AnalyticsAgent().run(
            {
                "rows": [
                    {"revenue": 10},
                    {"revenue": 15},
                ],
            },
            metric="revenue",
            include_summary=True,
        )

        self.assertEqual(result["metrics"], {"total_revenue": 25.0})

    def test_does_not_create_summary_unless_requested(self):
        database_result = {
            "rows": [
                {"quantity": 2, "unit_price": 10.0},
                {"quantity": 4, "unit_price": 20.0},
            ],
        }

        result = AnalyticsAgent().run(database_result, metric="quantity")

        self.assertEqual(result["metrics"], {})
        self.assertEqual(result["message"], "")
        self.assertEqual(len(result["data"]), 2)


if __name__ == "__main__":
    unittest.main()
