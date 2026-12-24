import os
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4
from unittest.mock import patch

import pandas as pd
from fastapi.testclient import TestClient

os.environ.setdefault(
    "DATABASE_URL",
    "postgresql+psycopg://test:test@localhost/test",
)
os.environ.setdefault("GEMINI_API_KEY", "test-key")

from langgraph.types import Command

from agents.query_agent import QueryIntent
from agents.visualization_agent import VisualizationAgent
from database.write_operations import WritePlan
from orchestration import workflow as workflow_module
import web


class WriteApprovalTests(unittest.TestCase):

    def setUp(self):
        self.drop_policy = patch.dict(
            os.environ,
            {"DATAMIND_ALLOW_DROP_TABLE": "true"},
        )
        self.drop_policy.start()
        self.addCleanup(self.drop_policy.stop)

    def test_api_serializes_all_query_rows(self):
        rows = [{"id": row_id} for row_id in range(1000)]

        payload = web._serialize_workflow_result(
            {
                "database_result": {
                    "columns": ["id"],
                    "rows": rows,
                    "row_count": len(rows),
                },
                "analytics_result": {},
            },
            uuid4(),
        )

        self.assertEqual(len(payload["rows"]), 1000)
        self.assertEqual(payload["rows"][-1]["id"], 999)

    def test_api_serializes_unique_chart_url_for_generated_chart(self):
        thread_id = uuid4()
        with tempfile.TemporaryDirectory() as directory:
            output_directory = Path(directory)
            chart_directory = output_directory / "chat_charts"
            chart_directory.mkdir()
            chart_path = chart_directory / f"{thread_id}-chart.html"
            chart_path.write_text("<html></html>", encoding="utf-8")

            with patch.object(web, "OUTPUT_DIR", output_directory):
                payload = web._serialize_workflow_result(
                    {
                        "chart_path": str(chart_path),
                        "intent": {"wants_visualization": True},
                    },
                    thread_id,
                )

        self.assertEqual(
            payload["chart_url"],
            f"/charts/chat_charts/{chart_path.name}",
        )
        self.assertTrue(payload["chart_requested"])

    def test_visualization_agent_writes_an_independent_chart_file(self):
        with tempfile.TemporaryDirectory() as directory:
            chart_path = Path(directory) / "chat_charts" / "thread-chart.html"
            agent = VisualizationAgent()
            generated_path = agent.run(
                pd.DataFrame(
                    {
                        "region": ["North", "South"],
                        "revenue": [20, 10],
                    }
                ),
                x="region",
                y="revenue",
                output_path=chart_path,
            )

            generated_chart = Path(generated_path)
            self.assertTrue(generated_chart.is_file())
            chart_html = generated_chart.read_text(encoding="utf-8")

        self.assertIn("North", chart_html)
        self.assertIn("South", chart_html)

    def test_graph_is_created_only_when_explicitly_requested(self):
        self.assertEqual(
            workflow_module.route_after_analytics(
                {
                    "intent": {"wants_visualization": False},
                    "analytics_result": {
                        "data": pd.DataFrame(
                            {
                                "department": ["A", "B"],
                                "revenue": [10, 20],
                            }
                        ),
                    },
                }
            ),
            "answer",
        )
        self.assertEqual(
            workflow_module.route_after_analytics(
                {
                    "intent": {"wants_visualization": True},
                    "analytics_result": {"data": pd.DataFrame()},
                }
            ),
            "visualization",
        )

    def _invoke_until_approval(self, graph, config):
        return graph.invoke(
            {"question": "Delete the product with id 1"},
            config=config,
        )

    def _patch_workflow(self):
        return (
            patch.object(
                workflow_module.schema_agent,
                "run",
                return_value={
                    "public.products": {
                        "columns": [
                            {"name": "id", "type": "INTEGER", "nullable": False},
                        ],
                    },
                },
            ),
            patch.object(
                workflow_module.query_agent,
                "run",
                return_value=QueryIntent(
                    intent="delete a product",
                    action="delete",
                    operation="delete the matching row",
                ),
            ),
            patch.object(
                workflow_module.write_agent,
                "run",
                return_value=WritePlan(
                    action="delete",
                    table="public.products",
                    filters=[
                        {"column": "id", "operator": "eq", "value": 1},
                    ],
                ),
            ),
            patch.object(
                workflow_module,
                "prepare_write_operation",
                return_value={
                    "action": "delete",
                    "table": "public.products",
                    "sql": 'DELETE FROM "public"."products" WHERE "id" = 1',
                    "estimated_rows": 1,
                },
            ),
        )

    def test_invalid_delete_plan_asks_for_filter_not_replacement_values(self):
        with ExitStack() as stack:
            stack.enter_context(
                patch.object(
                    workflow_module.schema_agent,
                    "run",
                    return_value={
                        "public.products": {
                            "columns": [
                                {"name": "id", "type": "INTEGER", "nullable": False},
                            ],
                        },
                    },
                )
            )
            stack.enter_context(
                patch.object(
                    workflow_module.query_agent,
                    "run",
                    return_value=QueryIntent(
                        intent="delete a product",
                        action="delete",
                        operation="delete a product",
                    ),
                )
            )
            stack.enter_context(
                patch.object(
                    workflow_module.write_agent,
                    "run",
                    return_value=WritePlan(
                        action="delete",
                        table="public.products",
                        values={"id": 1},
                    ),
                )
            )
            stack.enter_context(
                patch.object(
                    workflow_module,
                    "prepare_write_operation",
                    side_effect=ValueError(
                        "Delete needs at least one row filter and cannot have values."
                    ),
                )
            )
            execute = stack.enter_context(
                patch.object(workflow_module, "execute_write_operation")
            )

            result = workflow_module.build_workflow().invoke(
                {"question": "Delete a product"},
                config={
                    "configurable": {"thread_id": str(uuid4())},
                },
            )

        clarification = result["clarification"]
        self.assertIn("Specify a filter", clarification)
        self.assertIn("does not need replacement values", clarification)
        self.assertIn("No changes were made", clarification)
        execute.assert_not_called()

    def test_operation_waits_for_explicit_approval(self):
        patches = self._patch_workflow()
        with patches[0], patches[1], patches[2], patches[3]:
            with patch.object(
                workflow_module,
                "execute_write_operation",
                return_value={
                    "action": "delete",
                    "table": "public.products",
                    "affected_rows": 1,
                },
            ) as execute:
                graph = workflow_module.build_workflow()
                config = {
                    "configurable": {"thread_id": str(uuid4())},
                }

                pending = self._invoke_until_approval(graph, config)
                self.assertEqual(
                    pending["__interrupt__"][0].value["type"],
                    "write_approval",
                )
                execute.assert_not_called()

                completed = graph.invoke(
                    Command(resume={"approved": True}),
                    config=config,
                )

                execute.assert_called_once()
                self.assertIn("deleted the matching records", completed["response"])

                next_request = self._invoke_until_approval(graph, config)
                self.assertNotEqual(
                    next_request.get("response"),
                    completed["response"],
                )
                execute.assert_called_once()

    @patch.object(
        workflow_module,
        "discover_schema",
        return_value={"public.products": {"columns": [{"name": "id", "type": "INTEGER", "nullable": False}]}},
    )
    def test_dropping_table_requires_confirmation_and_can_be_cancelled(self, _schema):
        patches = (
            patch.object(
                workflow_module.schema_agent,
                "run",
                return_value={
                    "public.products": {
                        "columns": [
                            {"name": "id", "type": "INTEGER", "nullable": False},
                        ],
                    },
                },
            ),
            patch.object(
                workflow_module.query_agent,
                "run",
                return_value=QueryIntent(
                    intent="drop the products table",
                    action="drop_table",
                    operation="drop the entire table",
                ),
            ),
            patch.object(
                workflow_module.write_agent,
                "run",
                return_value=WritePlan(
                    action="drop_table",
                    table="public.products",
                ),
            ),
            patch.object(
                workflow_module,
                "prepare_write_operation",
                return_value={
                    "action": "drop_table",
                    "table": "public.products",
                    "sql": 'DROP TABLE "public"."products"',
                    "estimated_rows": None,
                },
            ),
        )
        with patches[0], patches[1], patches[2], patches[3]:
            with patch.object(
                workflow_module.schema_cleanup_agent,
                "drop_tables",
                return_value={"dropped": ["public.products"], "skipped": [], "tables": []},
            ) as execute:
                graph = workflow_module.build_workflow()
                config = {
                    "configurable": {"thread_id": str(uuid4())},
                }

                pending = graph.invoke(
                    {"question": "Drop the products table"},
                    config=config,
                )
                approval = pending["__interrupt__"][0].value
                self.assertEqual(approval["action"], "drop_table")
                self.assertEqual(approval["table"], "public.products")
                execute.assert_not_called()

                cancelled = graph.invoke(
                    Command(resume={"approved": False}),
                    config=config,
                )

                self.assertEqual(
                    cancelled["response"],
                    "Cancelled. No tables were deleted.",
                )
                execute.assert_not_called()

                confirmed_config = {
                    "configurable": {"thread_id": str(uuid4())},
                }
                confirmed_pending = graph.invoke(
                    {"question": "Drop the products table"},
                    config=confirmed_config,
                )
                self.assertEqual(
                    confirmed_pending["__interrupt__"][0].value["action"],
                    "drop_table",
                )
                completed = graph.invoke(
                    Command(resume={"approved": True}),
                    config=confirmed_config,
                )
                execute.assert_called_once()
                self.assertIn("Permanently dropped 1 table", completed["response"])

    def test_cancelling_never_executes_the_write(self):
        patches = self._patch_workflow()
        with patches[0], patches[1], patches[2], patches[3]:
            with patch.object(
                workflow_module,
                "execute_write_operation",
            ) as execute:
                graph = workflow_module.build_workflow()
                config = {
                    "configurable": {"thread_id": str(uuid4())},
                }

                self._invoke_until_approval(graph, config)
                cancelled = graph.invoke(
                    Command(resume={"approved": False}),
                    config=config,
                )

                execute.assert_not_called()
                self.assertEqual(
                    cancelled["response"],
                    "No problem, I cancelled that. Nothing in your database was changed.",
                )

    def test_api_shows_pending_operation_and_accepts_cancellation(self):
        patches = self._patch_workflow()
        with ExitStack() as stack:
            for workflow_patch in patches:
                stack.enter_context(workflow_patch)
            execute = stack.enter_context(
                patch.object(workflow_module, "execute_write_operation")
            )
            graph = workflow_module.build_workflow()
            stack.enter_context(patch.object(web, "workflow", graph))
            client = TestClient(web.app)
            thread_id = str(uuid4())

            pending = client.post(
                "/ask",
                json={
                    "question": "Delete the product with id 1",
                    "thread_id": thread_id,
                },
            )
            self.assertEqual(pending.status_code, 200)
            self.assertEqual(
                pending.json()["pending_approval"]["type"],
                "write_approval",
            )
            self.assertIn(
                "DELETE FROM",
                pending.json()["pending_approval"]["sql"],
            )
            execute.assert_not_called()

            cancelled = client.post(
                "/approve",
                json={"thread_id": thread_id, "approved": False},
            )
            self.assertEqual(cancelled.status_code, 200)
            self.assertEqual(
                cancelled.json()["response"],
                "No problem, I cancelled that. Nothing in your database was changed.",
            )
            execute.assert_not_called()

            repeated = client.post(
                "/approve",
                json={"thread_id": thread_id, "approved": True},
            )
            self.assertEqual(repeated.status_code, 409)
            execute.assert_not_called()

    def test_chat_insert_requires_and_accepts_explicit_approval(self):
        from agents.query_agent import QueryIntent

        with ExitStack() as stack:
            stack.enter_context(patch.object(
                workflow_module.query_agent,
                "run",
                return_value=QueryIntent(
                    intent="add a product",
                    action="insert",
                    operation="insert a product",
                ),
            ))
            stack.enter_context(patch.object(
                workflow_module.schema_agent,
                "run",
                return_value={
                    "public.products": {
                        "columns": [
                            {"name": "name", "type": "TEXT", "nullable": False},
                        ],
                    },
                },
            ))
            stack.enter_context(patch.object(
                workflow_module.write_agent,
                "run",
                return_value=WritePlan(
                    action="insert",
                    table="public.products",
                    values={"name": "Tea"},
                ),
            ))
            stack.enter_context(patch.object(
                workflow_module,
                "prepare_write_operation",
                return_value={
                    "action": "insert",
                    "table": "public.products",
                    "sql": "INSERT INTO \"public\".\"products\" (\"name\") VALUES ('Tea')",
                    "estimated_rows": 1,
                },
            ))
            execute = stack.enter_context(patch.object(
                workflow_module,
                "execute_write_operation",
                return_value={
                    "action": "insert",
                    "table": "public.products",
                    "affected_rows": 1,
                },
            ))
            graph = workflow_module.build_workflow()
            stack.enter_context(patch.object(web, "workflow", graph))
            stack.enter_context(patch.object(
                web.conversation_memory,
                "retrieve",
                return_value=[],
            ))
            stack.enter_context(patch.object(web.conversation_memory, "add_turn"))

            client = TestClient(web.app)
            thread_id = str(uuid4())
            pending = client.post(
                "/ask",
                json={
                    "question": "Add a product named tea",
                    "thread_id": thread_id,
                },
            )

            self.assertEqual(pending.status_code, 200)
            self.assertEqual(
                pending.json()["pending_approval"]["action"],
                "insert",
            )
            self.assertIn("INSERT INTO", pending.json()["pending_approval"]["sql"])
            execute.assert_not_called()

            approved = client.post(
                "/approve",
                json={"thread_id": thread_id, "approved": True},
            )

        self.assertEqual(approved.status_code, 200)
        self.assertIn("added the new row", approved.json()["response"])
        execute.assert_called_once()

    def test_chat_update_requires_approval_before_execution(self):
        with ExitStack() as stack:
            stack.enter_context(patch.object(
                workflow_module.query_agent,
                "run",
                return_value=QueryIntent(
                    intent="update a product",
                    action="update",
                    operation="update product name",
                ),
            ))
            stack.enter_context(patch.object(
                workflow_module.schema_agent,
                "run",
                return_value={
                    "public.products": {
                        "columns": [
                            {"name": "id", "type": "INTEGER", "nullable": False},
                            {"name": "name", "type": "TEXT", "nullable": False},
                        ],
                    },
                },
            ))
            stack.enter_context(patch.object(
                workflow_module.write_agent,
                "run",
                return_value=WritePlan(
                    action="update",
                    table="public.products",
                    values={"name": "Tea"},
                    filters=[
                        {"column": "id", "operator": "eq", "value": 1},
                    ],
                ),
            ))
            stack.enter_context(patch.object(
                workflow_module,
                "prepare_write_operation",
                return_value={
                    "action": "update",
                    "table": "public.products",
                    "sql": "UPDATE \"public\".\"products\" SET \"name\"='Tea' WHERE \"id\" = 1",
                    "estimated_rows": 1,
                },
            ))
            execute = stack.enter_context(patch.object(
                workflow_module,
                "execute_write_operation",
                return_value={
                    "action": "update",
                    "table": "public.products",
                    "affected_rows": 1,
                },
            ))
            graph = workflow_module.build_workflow()
            config = {"configurable": {"thread_id": str(uuid4())}}

            pending = graph.invoke(
                {"question": "Update product 1 name to tea"},
                config=config,
            )
            self.assertEqual(
                pending["__interrupt__"][0].value["action"],
                "update",
            )
            execute.assert_not_called()

            completed = graph.invoke(
                Command(resume={"approved": True}),
                config=config,
            )

        self.assertIn("updated the records", completed["response"])
        execute.assert_called_once()

    def test_read_graph_checkpoints_analytics_dataframe(self):
        with ExitStack() as stack:
            stack.enter_context(
                patch.object(
                    workflow_module.schema_agent,
                    "run",
                    return_value={
                        "public.products": {
                            "columns": [
                                {"name": "name", "type": "TEXT", "nullable": False},
                            ],
                        },
                    },
                )
            )
            stack.enter_context(
                patch.object(
                    workflow_module.query_agent,
                    "run",
                    return_value=QueryIntent(
                        intent="read products",
                        action="read",
                        operation="show products",
                    ),
                )
            )
            stack.enter_context(
                patch.object(
                    workflow_module.sql_agent,
                    "run",
                    return_value=SimpleNamespace(
                        sql="SELECT name FROM public.products LIMIT 1",
                        explanation="Products are listed.",
                    ),
                )
            )
            stack.enter_context(
                patch.object(
                    workflow_module.validation_agent,
                    "run",
                    return_value={"sql": "SELECT name FROM public.products LIMIT 1"},
                )
            )
            stack.enter_context(
                patch.object(
                    workflow_module.database_agent,
                    "run",
                    return_value={
                        "columns": ["name"],
                        "rows": [{"name": "Keyboard"}],
                        "row_count": 1,
                    },
                )
            )
            stack.enter_context(
                patch.object(
                    workflow_module.analytics_agent,
                    "run",
                    return_value={
                        "message": "No summary metric was requested.",
                        "metrics": {},
                        "data": pd.DataFrame(
                            {
                                "category": ["A", "B"],
                                "count": [1, 2],
                            }
                        ),
                    },
                )
            )
            stack.enter_context(
                patch.object(
                    workflow_module.answer_agent,
                    "run",
                    return_value="I found 1 matching result. Here are the products.",
                )
            )
            stack.enter_context(
                patch.object(
                    workflow_module.visualization_agent,
                    "run",
                    return_value="output/data_chart.html",
                )
            )

            graph = workflow_module.build_workflow()
            config = {"configurable": {"thread_id": str(uuid4())}}
            result = graph.invoke(
                {"question": "show products"},
                config=config,
            )
            while result.get("__interrupt__"):
                result = graph.invoke(
                    Command(resume={"approved": True}),
                    config=config,
                )

        self.assertIn("1 matching result", result["answer"])

    def test_sql_is_retried_after_validation_and_database_errors(self):
        sql_responses = [
            SimpleNamespace(
                sql="SELECT * FROM products",
                explanation="Initial attempt.",
            ),
            SimpleNamespace(
                sql="SELECT name FROM public.products LIMIT 1",
                explanation="Corrected attempt.",
            ),
            SimpleNamespace(
                sql="SELECT name FROM public.products LIMIT 1",
                explanation="Final attempt.",
            ),
        ]
        with ExitStack() as stack:
            stack.enter_context(
                patch.object(
                    workflow_module.schema_agent,
                    "run",
                    return_value={
                        "public.products": {
                            "columns": [
                                {"name": "name", "type": "TEXT", "nullable": False},
                            ],
                        },
                    },
                )
            )
            stack.enter_context(
                patch.object(
                    workflow_module.query_agent,
                    "run",
                    return_value=QueryIntent(
                        intent="read products",
                        action="read",
                        operation="show products",
                    ),
                )
            )
            sql_run = stack.enter_context(
                patch.object(
                    workflow_module.sql_agent,
                    "run",
                    side_effect=sql_responses,
                )
            )
            stack.enter_context(
                patch.object(
                    workflow_module.validation_agent,
                    "run",
                    side_effect=[
                        ValueError("SELECT * is not allowed"),
                        {"valid": True, "sql": sql_responses[1].sql},
                        {"valid": True, "sql": sql_responses[2].sql},
                    ],
                )
            )
            database_run = stack.enter_context(
                patch.object(
                    workflow_module.database_agent,
                    "run",
                    side_effect=[
                        type("BadColumn", (RuntimeError,), {"sqlstate": "42703"})("Unknown column in query"),
                        {
                            "columns": ["name"],
                            "rows": [{"name": "Keyboard"}],
                            "row_count": 1,
                        },
                    ],
                )
            )
            stack.enter_context(
                patch.object(
                    workflow_module.analytics_agent,
                    "run",
                    return_value={
                        "message": "No summary metric was requested.",
                        "metrics": {},
                        "data": pd.DataFrame(),
                    },
                )
            )
            stack.enter_context(
                patch.object(
                    workflow_module.answer_agent,
                    "run",
                    return_value="I found 1 matching result. Here are the products.",
                )
            )

            graph = workflow_module.build_workflow()
            config = {"configurable": {"thread_id": str(uuid4())}}
            result = graph.invoke(
                {"question": "show products"},
                config=config,
            )
            while result.get("__interrupt__"):
                result = graph.invoke(
                    Command(resume={"approved": True}),
                    config=config,
                )

        self.assertEqual(sql_run.call_count, 3)
        self.assertEqual(database_run.call_count, 2)
        self.assertEqual(
            sql_run.call_args_list[1].kwargs["correction_feedback"],
            "SELECT * is not allowed",
        )
        self.assertEqual(
            sql_run.call_args_list[1].kwargs["previous_sql"],
            sql_responses[0].sql,
        )
        self.assertEqual(
            sql_run.call_args_list[2].kwargs["correction_feedback"],
            "Query failed: a column does not exist (PostgreSQL code 42703).",
        )
        self.assertIn("1 matching result", result["answer"])

    def test_sql_correction_stops_after_maximum_attempts(self):
        with ExitStack() as stack:
            stack.enter_context(
                patch.object(
                    workflow_module.schema_agent,
                    "run",
                    return_value={"public.products": {"columns": []}},
                )
            )
            stack.enter_context(
                patch.object(
                    workflow_module.query_agent,
                    "run",
                    return_value=QueryIntent(
                        intent="read products",
                        action="read",
                        operation="show products",
                    ),
                )
            )
            sql_run = stack.enter_context(
                patch.object(
                    workflow_module.sql_agent,
                    "run",
                    return_value=SimpleNamespace(
                        sql="SELECT * FROM products",
                        explanation="",
                    ),
                )
            )
            stack.enter_context(
                patch.object(
                    workflow_module.validation_agent,
                    "run",
                    side_effect=ValueError("Invalid generated SQL"),
                )
            )
            database_run = stack.enter_context(
                patch.object(workflow_module.database_agent, "run")
            )

            result = workflow_module.build_workflow().invoke(
                {"question": "show products"},
                config={
                    "configurable": {"thread_id": str(uuid4())},
                },
            )

        self.assertEqual(sql_run.call_count, workflow_module.MAX_SQL_ATTEMPTS)
        database_run.assert_not_called()
        self.assertIn("tried 3 times", result["answer"])

    def test_read_requires_approval_and_skips_upstream_agents_on_resume(self):
        with ExitStack() as stack:
            schema_run = stack.enter_context(
                patch.object(
                    workflow_module.schema_agent,
                    "run",
                    return_value={
                        "public.products": {
                            "columns": [
                                {"name": "name", "type": "TEXT", "nullable": False},
                            ],
                        },
                    },
                )
            )
            query_run = stack.enter_context(
                patch.object(
                    workflow_module.query_agent,
                    "run",
                    return_value=QueryIntent(
                        intent="read products",
                        action="read",
                        operation="show products",
                    ),
                )
            )
            sql_run = stack.enter_context(
                patch.object(
                    workflow_module.sql_agent,
                    "run",
                    return_value=SimpleNamespace(
                        sql="SELECT name FROM public.products",
                        explanation="Lists product names.",
                    ),
                )
            )
            stack.enter_context(
                patch.object(
                    workflow_module.validation_agent,
                    "run",
                    return_value={"sql": "SELECT name FROM public.products"},
                )
            )
            database_run = stack.enter_context(
                patch.object(
                    workflow_module.database_agent,
                    "run",
                    return_value={
                        "columns": ["name"],
                        "rows": [{"name": "Keyboard"}],
                        "row_count": 1,
                    },
                )
            )
            stack.enter_context(
                patch.object(
                    workflow_module.answer_agent,
                    "run",
                    return_value="I found 1 matching result.",
                )
            )

            graph = workflow_module.build_workflow()
            stack.enter_context(patch.object(web, "workflow", graph))
            stack.enter_context(
                patch.object(web.conversation_memory, "retrieve", return_value=[])
            )
            stack.enter_context(
                patch.object(web.conversation_memory, "add_turn")
            )

            client = TestClient(web.app)
            thread_id = str(uuid4())
            pending = client.post(
                "/ask",
                json={"question": "show products", "thread_id": thread_id},
            )

            self.assertEqual(pending.status_code, 200)
            approval = pending.json()["pending_approval"]
            self.assertEqual(approval["type"], "read_approval")
            self.assertEqual(approval["action"], "read")
            self.assertEqual(approval["sql"], "SELECT name FROM public.products")
            self.assertTrue(approval["sql_hash"])
            database_run.assert_not_called()

            approved = client.post(
                "/approve",
                json={"thread_id": thread_id, "approved": True},
            )

            self.assertEqual(approved.status_code, 200)
            self.assertEqual(approved.json()["rows"], [{"name": "Keyboard"}])
            database_run.assert_called_once_with("SELECT name FROM public.products")
            self.assertEqual(schema_run.call_count, 1)
            self.assertEqual(query_run.call_count, 1)
            self.assertEqual(sql_run.call_count, 1)

    def test_cancelling_read_never_executes_database_query(self):
        with ExitStack() as stack:
            stack.enter_context(
                patch.object(
                    workflow_module.schema_agent,
                    "run",
                    return_value={
                        "public.products": {
                            "columns": [
                                {"name": "name", "type": "TEXT", "nullable": False},
                            ],
                        },
                    },
                )
            )
            stack.enter_context(
                patch.object(
                    workflow_module.query_agent,
                    "run",
                    return_value=QueryIntent(
                        intent="read products",
                        action="read",
                        operation="show products",
                    ),
                )
            )
            stack.enter_context(
                patch.object(
                    workflow_module.sql_agent,
                    "run",
                    return_value=SimpleNamespace(
                        sql="SELECT name FROM public.products",
                        explanation="Lists product names.",
                    ),
                )
            )
            stack.enter_context(
                patch.object(
                    workflow_module.validation_agent,
                    "run",
                    return_value={"sql": "SELECT name FROM public.products"},
                )
            )
            database_run = stack.enter_context(
                patch.object(workflow_module.database_agent, "run")
            )

            graph = workflow_module.build_workflow()
            stack.enter_context(patch.object(web, "workflow", graph))
            stack.enter_context(
                patch.object(web.conversation_memory, "retrieve", return_value=[])
            )
            stack.enter_context(
                patch.object(web.conversation_memory, "add_turn")
            )

            client = TestClient(web.app)
            thread_id = str(uuid4())
            pending = client.post(
                "/chat",
                json={"question": "show products", "thread_id": thread_id},
            )
            self.assertEqual(
                pending.json()["pending_approval"]["type"],
                "read_approval",
            )

            cancelled = client.post(
                "/chat/cancel",
                json={"thread_id": thread_id, "approved": False},
            )
            self.assertEqual(cancelled.status_code, 200)
            self.assertIn("cancelled that", cancelled.json()["response"])
            database_run.assert_not_called()

    def test_read_confirmation_can_be_disabled_via_env(self):
        with ExitStack() as stack:
            stack.enter_context(
                patch.dict(os.environ, {"DATAMIND_CONFIRM_READS": "false"})
            )
            stack.enter_context(
                patch.object(
                    workflow_module.schema_agent,
                    "run",
                    return_value={
                        "public.products": {
                            "columns": [
                                {"name": "name", "type": "TEXT", "nullable": False},
                            ],
                        },
                    },
                )
            )
            stack.enter_context(
                patch.object(
                    workflow_module.query_agent,
                    "run",
                    return_value=QueryIntent(
                        intent="read products",
                        action="read",
                        operation="show products",
                    ),
                )
            )
            stack.enter_context(
                patch.object(
                    workflow_module.sql_agent,
                    "run",
                    return_value=SimpleNamespace(
                        sql="SELECT name FROM public.products",
                        explanation="Lists product names.",
                    ),
                )
            )
            stack.enter_context(
                patch.object(
                    workflow_module.validation_agent,
                    "run",
                    return_value={"sql": "SELECT name FROM public.products"},
                )
            )
            database_run = stack.enter_context(
                patch.object(
                    workflow_module.database_agent,
                    "run",
                    return_value={
                        "columns": ["name"],
                        "rows": [{"name": "Keyboard"}],
                        "row_count": 1,
                    },
                )
            )
            stack.enter_context(
                patch.object(
                    workflow_module.answer_agent,
                    "run",
                    return_value="I found 1 matching result.",
                )
            )

            result = workflow_module.build_workflow().invoke(
                {"question": "show products"},
                config={"configurable": {"thread_id": str(uuid4())}},
            )

            self.assertNotIn("__interrupt__", result)
            database_run.assert_called_once()

    def test_execute_write_operation_rejects_mismatched_sql_hash(self):
        from sqlalchemy import Column, Integer, MetaData, String, Table, create_engine
        from database.write_operations import execute_write_operation

        bind = create_engine("sqlite:///:memory:")
        meta = MetaData()
        Table(
            "products",
            meta,
            Column("id", Integer, primary_key=True),
            Column("name", String, nullable=False),
        )
        meta.create_all(bind)
        schema = {
            "products": {
                "columns": [
                    {"name": "id", "type": "INTEGER", "nullable": False},
                    {"name": "name", "type": "VARCHAR", "nullable": False},
                ]
            }
        }
        with self.assertRaisesRegex(RuntimeError, "changed after approval"):
            execute_write_operation(
                {
                    "action": "insert",
                    "table": "products",
                    "values": {"id": 1, "name": "Tea"},
                },
                schema,
                bind=bind,
                expected_sql_hash="0" * 64,
            )


if __name__ == "__main__":
    unittest.main()
