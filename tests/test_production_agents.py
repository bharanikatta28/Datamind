import os
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

os.environ.setdefault(
    "DATABASE_URL",
    "postgresql+psycopg://test:test@localhost/test",
)
os.environ.setdefault("GEMINI_API_KEY", "test-key")

import pandas as pd

from agents.permission_service import PermissionService
from agents.result_verification_agent import ResultVerificationAgent
from agents.planning_agent import QueryPlanningAgent
from agents.answer_agent import AnswerAgent


class ProductionAgentTests(unittest.TestCase):
    def test_query_agent_answers_common_help_deterministically(self):
        from agents.query_agent import QueryAgent

        agent = QueryAgent()
        agent.model = Mock(
            invoke=Mock(
                side_effect=AssertionError("LLM should not be invoked")
            )
        )
        result = agent.run("What can DataMind do?")

        self.assertEqual(result.action, "conversational")
        self.assertEqual(result.intent, "product_help")
        self.assertFalse(result.wants_summary)
    def test_simple_query_uses_minimal_deterministic_plan(self):
        plan = QueryPlanningAgent().run(
            question="What is the total sales?",
            intent={
                "operation": "Calculate total sales",
                "metric": "total",
                "dimensions": [],
                "wants_visualization": False,
            },
        )
        self.assertTrue(plan.simple)
        self.assertEqual(plan.steps[-1].agent, "answer")
        self.assertFalse(plan.steps[-1].visualization_required)

    def test_permission_service_denies_restricted_table_and_column(self):
        with patch.dict(
            os.environ,
            {
                "DATAMIND_DENIED_TABLES": "public.employees",
                "DATAMIND_DENIED_COLUMNS": "public.employees.salary",
            },
        ):
            denied_table = PermissionService().validate_read(
                "SELECT id FROM public.employees",
            )
            denied_column = PermissionService().validate_read(
                "SELECT salary FROM public.employees",
            )
        self.assertFalse(denied_table["allowed"])
        self.assertFalse(denied_column["allowed"])

    def test_permission_service_write_can_disable_drop_policy(self):
        with patch.dict(
            os.environ,
            {"DATAMIND_ALLOW_DROP_TABLE": "false"},
        ):
            status = PermissionService().validate_write(
                {"action": "drop_table", "table": "public.products"}
            )
        self.assertFalse(status["allowed"])

    def test_permission_service_allows_drop_by_default(self):
        with patch.dict(os.environ, {}, clear=True):
            status = PermissionService().validate_write(
                {"action": "drop_table", "table": "public.products"}
            )
        self.assertTrue(status["allowed"])

    def test_denied_read_returns_the_policy_reason(self):
        from orchestration import workflow as workflow_module
        from agents.query_agent import QueryIntent

        with patch.object(
            workflow_module.query_agent,
            "run",
            return_value=QueryIntent(
                intent="read employees",
                action="read",
                operation="show employees",
            ),
        ), patch.object(
            workflow_module.schema_agent,
            "run",
            return_value={
                "public.employees": {
                    "columns": [
                        {"name": "id", "type": "INTEGER", "nullable": False},
                    ],
                }
            },
        ), patch.object(
            workflow_module.sql_agent,
            "run",
            return_value=Mock(
                sql="SELECT id FROM public.employees",
                explanation="Employee ids.",
            ),
        ), patch.object(
            workflow_module.validation_agent,
            "run",
            return_value={"sql": "SELECT id FROM public.employees"},
        ), patch.object(
            workflow_module.permission_service,
            "validate_read",
            return_value={
                "allowed": False,
                "reason": "Access to table 'public.employees' is denied.",
            },
        ), patch.object(
            workflow_module.database_agent,
            "run",
        ) as execute:
            result = workflow_module.build_workflow().invoke(
                {"question": "show employees"},
                config={"configurable": {"thread_id": str(uuid4())}},
            )

        self.assertEqual(
            result["response"],
            "Access to table 'public.employees' is denied.",
        )
        execute.assert_not_called()

    def test_query_plan_clarification_skips_sql(self):
        from orchestration import workflow as workflow_module
        from agents.planning_agent import ExecutionPlan
        from agents.query_agent import QueryIntent

        with patch.object(
            workflow_module.query_agent,
            "run",
            return_value=QueryIntent(
                intent="compare sales",
                action="read",
                operation="compare sales",
            ),
        ), patch.object(
            workflow_module.schema_agent,
            "run",
            return_value={
                "public.sales": {
                    "columns": [{"name": "amount", "type": "INTEGER"}],
                }
            },
        ), patch.object(
            workflow_module.query_planning_agent,
            "run",
            return_value=ExecutionPlan(
                needs_clarification=True,
                clarification_question="Which years should I compare?",
            ),
        ), patch.object(
            workflow_module.sql_agent,
            "run",
        ) as generate_sql:
            result = workflow_module.build_workflow().invoke(
                {"question": "compare monthly yearly sales growth"},
                config={"configurable": {"thread_id": str(uuid4())}},
            )

        self.assertEqual(
            result["clarification"],
            "Which years should I compare?",
        )
        generate_sql.assert_not_called()

    def test_failed_verification_omits_unverified_metrics(self):
        from orchestration import workflow as workflow_module

        cleaned = workflow_module.verification_node(
            {
                "database_result": {
                    "columns": ["revenue"],
                    "rows": [{"revenue": 10.0}],
                    "row_count": 1,
                },
                "analytics_result": {
                    "metrics": {"growth": float("inf")},
                    "message": "Revenue summary calculated.",
                },
                "intent": {"wants_summary": True},
            }
        )

        self.assertFalse(cleaned["verification_status"]["verified"])
        self.assertEqual(cleaned["analytics_result"]["metrics"], {})
        self.assertIn("could not be verified", cleaned["analytics_result"]["message"])

    def test_result_verification_rejects_nan_and_infinite_metrics(self):
        status = ResultVerificationAgent().run(
            database_result={
                "columns": ["revenue"],
                "rows": [{"revenue": 10.0}],
                "row_count": 1,
            },
            analytics_result={
                "metrics": {"growth": float("inf")},
                "data": pd.DataFrame([{"revenue": 10.0}]),
            },
        )
        self.assertFalse(status["verified"])
        self.assertTrue(
            any("infinite" in error for error in status["errors"])
        )

    def test_answer_formatter_uses_only_local_metrics(self):
        answer = AnswerAgent().run(
            row_count=1,
            rows=[{"revenue": 1250000}],
            metrics={"total_revenue": 1250000},
            analytics_message="Revenue summary calculated.",
        )
        self.assertIn("Revenue summary calculated.", answer)
        self.assertIn("total revenue", answer)
        self.assertIn("1,250,000", answer)

    def test_permission_service_write_enforces_allowed_columns(self):
        with patch.dict(
            os.environ,
            {"DATAMIND_ALLOWED_COLUMNS": "public.products.name"},
            clear=True,
        ):
            allowed = PermissionService().validate_write(
                {
                    "action": "insert",
                    "table": "public.products",
                    "values": {"name": "Desk"},
                }
            )
            denied = PermissionService().validate_write(
                {
                    "action": "insert",
                    "table": "public.products",
                    "values": {"price": 100},
                }
            )
        self.assertTrue(allowed["allowed"])
        self.assertFalse(denied["allowed"])

    def test_analytics_agent_matches_expanded_financial_aliases(self):
        from agents.analytics_agent import AnalyticsAgent

        rev = AnalyticsAgent().run(
            {"rows": [{"sales_amount": 100}, {"sales_amount": 50}]},
            metric="revenue",
            include_summary=True,
        )
        exp = AnalyticsAgent().run(
            {"rows": [{"unit_cost": 20}, {"unit_cost": 30}]},
            metric="expenses",
            include_summary=True,
        )
        self.assertEqual(rev["metrics"]["total_revenue"], 150.0)
        self.assertNotIn("total_expenses", exp["metrics"])  # unit costs are never summed


if __name__ == "__main__":
    unittest.main()
