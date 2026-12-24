import os
import unittest
from unittest.mock import patch
from uuid import uuid4

os.environ.setdefault(
    "DATABASE_URL",
    "postgresql+psycopg://test:test@localhost/test",
)
os.environ.setdefault("GEMINI_API_KEY", "test-key")

from agents.validation_agent import SQLValidationAgent
from database.schema_discovery import get_relevant_schema
from database import schema_embeddings


class FixtureEmbeddingModel:
    def encode(self, texts, **_):
        vectors = []
        for text in texts:
            normalized = text.casefold()
            if any(
                term in normalized
                for term in ("restaurant", "rating", "review", "star", "feedback")
            ):
                vectors.append([1.0, 0.0, 0.0])
            elif "stock" in normalized:
                vectors.append([0.0, 1.0, 0.0])
            elif "product" in normalized:
                vectors.append([0.0, 0.5, 0.8660254037844386])
            else:
                vectors.append([0.0, 0.0, 1.0])
        return vectors


class SecurityPrivacyTests(unittest.TestCase):

    def setUp(self):
        self.index_patch = patch.multiple(
            schema_embeddings,
            _INDEX=None,
            _INDEX_SCHEMA_KEY=None,
        )
        self.index_patch.start()
        self.addCleanup(self.index_patch.stop)
        self.model_patch = patch.object(
            schema_embeddings,
            "_get_embedding_model",
            return_value=FixtureEmbeddingModel(),
        )
        self.model_patch.start()
        self.addCleanup(self.model_patch.stop)
        self.validator = SQLValidationAgent()
        self.schema = {
            "public.products": {
                "columns": [
                    {"name": "id", "type": "INTEGER", "nullable": False},
                    {"name": "name", "type": "TEXT", "nullable": False},
                    {"name": "stock", "type": "INTEGER", "nullable": False},
                ],
            },
            "public.orders": {
                "columns": [
                    {"name": "id", "type": "INTEGER", "nullable": False},
                    {"name": "product_id", "type": "INTEGER", "nullable": False},
                ],
            },
        }

    def test_blocks_write_and_schema_operations(self):
        for sql in (
            "DELETE FROM public.products",
            "DROP TABLE public.products",
            "UPDATE public.products SET stock = 0",
            "INSERT INTO public.products(name) VALUES ('test')",
            "SELECT name FROM public.products; DELETE FROM public.products",
        ):
            with self.subTest(sql=sql):
                with self.assertRaises(ValueError):
                    self.validator.run(sql, schema=self.schema)

    def test_rejects_unknown_table_and_column(self):
        with self.assertRaisesRegex(ValueError, "missing or ambiguous"):
            self.validator.run(
                "SELECT id FROM public.customers",
                schema=self.schema,
            )
        with self.assertRaisesRegex(ValueError, "not available"):
            self.validator.run(
                "SELECT password FROM public.products",
                schema=self.schema,
            )

    def test_validates_columns_in_join_queries(self):
        valid_sql = (
            "SELECT p.name, o.product_id "
            "FROM public.products AS p "
            "JOIN public.orders AS o ON p.id = o.product_id"
        )
        self.assertTrue(
            self.validator.run(valid_sql, schema=self.schema)["valid"]
        )

        with self.assertRaisesRegex(ValueError, "not available"):
            self.validator.run(
                "SELECT p.secret FROM public.products AS p "
                "JOIN public.orders AS o ON p.id = o.product_id",
                schema=self.schema,
            )

    def test_rejects_ambiguous_unqualified_join_column(self):
        with self.assertRaisesRegex(ValueError, "ambiguous"):
            self.validator.run(
                "SELECT id FROM public.products p "
                "JOIN public.orders o ON p.id = o.product_id",
                schema=self.schema,
            )

    def test_rejects_select_star_but_allows_count_star(self):
        with self.assertRaisesRegex(ValueError, "SELECT \\* is not allowed"):
            self.validator.run(
                "SELECT * FROM public.products",
                schema=self.schema,
            )
        with self.assertRaisesRegex(ValueError, "SELECT \\* is not allowed"):
            self.validator.run(
                "SELECT public.products.* FROM public.products",
                schema=self.schema,
            )
        result = self.validator.run(
            "SELECT COUNT(*) AS total FROM public.products",
            schema=self.schema,
        )
        self.assertTrue(result["valid"])

    def test_valid_select_is_not_given_an_arbitrary_row_limit(self):
        result = self.validator.run(
            "SELECT id, name FROM public.products",
            schema=self.schema,
        )
        self.assertTrue(result["valid"])
        self.assertNotIn("LIMIT", result["sql"].upper())

    def test_relevant_schema_does_not_return_unrelated_tables(self):
        selected = get_relevant_schema(
            question="show current product stock",
            full_schema=self.schema,
            max_tables=1,
        )
        self.assertIn("public.products", selected)

    def test_schema_embeddings_find_restaurant_rating_schema(self):
        schema = {
            "public.restaurants": {
                "columns": [
                    {"name": "restaurant_id", "type": "INTEGER"},
                    {"name": "average_rating", "type": "FLOAT"},
                    {"name": "cuisine_type", "type": "TEXT"},
                    {"name": "location", "type": "TEXT"},
                ],
                "primary_keys": ["restaurant_id"],
                "foreign_keys": [],
            },
            "public.reviews": {
                "columns": [
                    {"name": "restaurant_id", "type": "INTEGER"},
                    {"name": "rating", "type": "FLOAT"},
                    {"name": "review_text", "type": "TEXT"},
                ],
                "primary_keys": [],
                "foreign_keys": [
                    {
                        "references": "public.restaurants",
                        "columns": ["restaurant_id"],
                        "referred_columns": ["restaurant_id"],
                    }
                ],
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

        selected = get_relevant_schema(
            question="What should I do to increase restaurant rating?",
            full_schema=schema,
            max_tables=8,
        )

        self.assertIn("public.restaurants", selected)
        self.assertIn("public.reviews", selected)
        self.assertNotIn("public.employees", selected)

        plural_match = get_relevant_schema(
            question="restaurant stars",
            full_schema=schema,
            max_tables=8,
        )
        self.assertIn("public.restaurants", plural_match)

    def test_embedding_index_matches_semantically_related_schema(self):
        index = schema_embeddings.SchemaEmbeddingIndex(
            {
                "public.reviews": {
                    "columns": [{"name": "review_text", "type": "TEXT"}],
                },
                "public.employees": {
                    "columns": [{"name": "employee_id", "type": "INTEGER"}],
                },
            },
            embedding_model=FixtureEmbeddingModel(),
        )

        self.assertEqual(
            index.search("customer feedback", limit=1),
            [(1.0, "public.reviews")],
        )

    def test_embedding_index_refreshes_when_database_schema_changes(self):
        question = "show current product stock"
        initial_schema = get_relevant_schema(
            question=question,
            full_schema=self.schema,
            max_tables=1,
        )
        updated_schema = get_relevant_schema(
            question=question,
            full_schema={
                "public.inventory": {
                    "columns": [
                        {"name": "stock", "type": "INTEGER"},
                    ],
                    "primary_keys": [],
                    "foreign_keys": [],
                },
            },
            max_tables=1,
        )

        self.assertIn("public.products", initial_schema)
        self.assertIn("public.inventory", updated_schema)

    def test_context_metadata_is_not_database_rows(self):
        from agents.conversation_context_agent import ConversationContextAgent

        context = ConversationContextAgent().build_context(
            "11111111-1111-1111-1111-111111111111",
            [
                {
                    "question": "show products",
                    "answer": "I found matching products.",
                    "intent": "read products",
                    "operation_ref": "",
                }
            ],
        )
        rendered = ConversationContextAgent().format_context(context)
        self.assertIn("show products", rendered)
        self.assertNotIn("customer_name", rendered)
        self.assertNotIn("salary", rendered)

    def test_database_results_are_never_added_to_conversation_memory(self):
        from agents.conversation_context_agent import ConversationContextAgent

        history = [
            {
                "question": "show employees",
                "answer": "Employee name is Alice and salary is 50000",
                "memory_response": "",
                "intent": "read employees",
                "operation_ref": "",
            }
        ]
        metadata = ConversationContextAgent().build_context(
            "11111111-1111-1111-1111-111111111111",
            history,
        )
        rendered = ConversationContextAgent().format_context(metadata)

        self.assertNotIn("Alice", rendered)
        self.assertNotIn("50000", rendered)

    def test_safe_assistant_replies_are_available_for_follow_up_context(self):
        from agents.conversation_context_agent import ConversationContextAgent

        history = [
            {
                "question": "What does this table contain?",
                "intent": "schema advice",
                "memory_response": (
                    "The products table contains product and stock fields."
                ),
            }
        ]

        metadata = ConversationContextAgent().build_context("thread", history)
        rendered = ConversationContextAgent().format_context(metadata)

        self.assertIn(
            "Assistant reply: The products table contains product and stock fields.",
            rendered,
        )
        self.assertEqual(len(metadata.recent_responses), 1)

    def test_only_non_data_assistant_replies_are_saved_to_session_memory(self):
        from web import _safe_memory_response

        self.assertEqual(
            _safe_memory_response(
                {"response": "The products table has stock fields."}
            ),
            "The products table has stock fields.",
        )
        self.assertEqual(
            _safe_memory_response(
                {
                    "response": "Revenue is 1250000.",
                    "sql": "SELECT revenue FROM sales",
                    "database_result": {
                        "rows": [{"revenue": 1250000}],
                    },
                }
            ),
            "",
        )

    def test_context_summarizes_the_last_ten_prompts_in_order(self):
        from agents.conversation_context_agent import ConversationContextAgent

        history = [
            {
                "question": f"prompt {index}",
                "intent": f"intent {index}",
                "operation_ref": "",
                "answer": "private database result",
            }
            for index in range(12)
        ]
        context_agent = ConversationContextAgent()
        metadata = context_agent.build_context("thread", history)
        rendered = context_agent.format_context(metadata)

        self.assertEqual(len(metadata.recent_questions), 10)
        self.assertNotIn("prompt 1\n", rendered)
        self.assertIn("intent 2: prompt 2", rendered)
        self.assertIn("intent 11: prompt 11", rendered)
        self.assertLess(
            rendered.index("intent 2: prompt 2"),
            rendered.index("intent 11: prompt 11"),
        )
        self.assertNotIn("private database result", rendered)

    def test_conversational_question_routes_to_llm_answer(self):
        from orchestration import workflow as workflow_module

        self.assertEqual(
            workflow_module.route_after_query(
                {
                    "unsupported_request": "",
                    "clarification": "",
                    "intent": {
                        "action": "conversational",
                    },
                }
            ),
            "conversational",
        )

    def test_matched_schema_advice_flow_returns_llm_without_querying_data(self):
        from uuid import uuid4

        from agents.query_agent import QueryIntent
        from orchestration import workflow as workflow_module

        schema = {
            "public.restaurants": {
                "columns": [
                    {"name": "restaurant_id", "type": "INTEGER"},
                    {"name": "average_rating", "type": "FLOAT"},
                ],
                "primary_keys": ["restaurant_id"],
                "foreign_keys": [],
            }
        }
        with patch.object(
            workflow_module.schema_agent,
            "run",
            return_value=schema,
        ), patch.object(
            workflow_module.query_agent,
            "run",
            return_value=QueryIntent(
                intent="restaurant rating advice",
                action="schema_advice",
                operation="explain rating improvement",
            ),
        ), patch.object(
            workflow_module.schema_response_agent,
            "run",
            return_value="General advice grounded in the available schema.",
        ) as respond, patch.object(
            workflow_module.database_agent,
            "run",
        ) as execute:
            result = workflow_module.build_workflow().invoke(
                {
                    "question": "How can I improve restaurant ratings?",
                },
                config={
                    "configurable": {"thread_id": str(uuid4())},
                },
            )

        self.assertEqual(
            result["response"],
            "General advice grounded in the available schema.",
        )
        respond.assert_called_once_with(
            question="How can I improve restaurant ratings?",
            schema=schema,
        )
        execute.assert_not_called()

    def test_out_of_scope_question_is_rejected_without_llm_answer(self):
        from orchestration import workflow as workflow_module

        state = {
            "unsupported_request": "",
            "clarification": "",
            "intent": {"action": "out_of_scope"},
        }
        self.assertEqual(
            workflow_module.route_after_query(state),
            "unsupported",
        )
        response = workflow_module.unsupported_request_node(
            {
                "unsupported_request": (
                    "I can only help with your connected data and "
                    "DataMind's data-handling features."
                )
            }
        )
        self.assertIn("only help with your connected data", response["response"])

    def test_hi_routes_without_database_schema_discovery(self):
        from orchestration import workflow as workflow_module

        self.assertEqual(
            workflow_module.route_question(
                {"question": "hi"}
            ),
            "greeting",
        )

    def test_named_table_data_questions_do_not_list_all_tables(self):
        from orchestration import workflow as workflow_module

        self.assertEqual(
            workflow_module.route_question(
                {"question": "show the products table"}
            ),
            "query",
        )
        self.assertEqual(
            workflow_module.route_question(
                {"question": "what is in the orders table"}
            ),
            "query",
        )
        self.assertEqual(
            workflow_module.route_question(
                {"question": "List the table names"}
            ),
            "table_names",
        )

    def test_table_name_question_routes_to_table_list_and_reports_names(self):
        from orchestration import workflow as workflow_module

        self.assertEqual(
            workflow_module.route_question(
                {"question": "What tables are available?"}
            ),
            "table_names",
        )

        with patch.object(
            workflow_module,
            "discover_schema",
            return_value={
                "public.products": {"columns": []},
                "public.orders": {"columns": []},
            },
        ):
            result = workflow_module.build_workflow().invoke(
                {"question": "List the table names"},
                config={"configurable": {"thread_id": str(uuid4())}},
            )

        self.assertEqual(
            result["response"],
            "Your database has 2 tables: public.orders, public.products. "
            "The table below lists the columns of each one.",
        )
        self.assertEqual(
            result["database_result"]["columns"],
            ["schema", "table", "column_count", "columns"],
        )
        self.assertEqual(result["database_result"]["row_count"], 2)
        self.assertEqual(result["database_result"]["rows"][0]["table"], "orders")
        self.assertEqual(result["database_result"]["rows"][1]["table"], "products")
        self.assertTrue(
            workflow_module.is_table_list_question("Show all the tables")
        )

    def test_only_datamind_related_conversation_is_allowed(self):
        from orchestration import workflow as workflow_module

        self.assertTrue(
            workflow_module.is_in_scope_conversation(
                "What can DataMind do?"
            )
        )
        self.assertFalse(
            workflow_module.is_in_scope_conversation(
                "Explain Python decorators"
            )
        )
        self.assertFalse(
            workflow_module.is_in_scope_conversation(
                "DataMind, explain Python decorators"
            )
        )

    def test_conversational_agent_returns_llm_text_only(self):
        from agents.conversational_agent import ConversationalAgent

        model = type(
            "MockModel",
            (),
            {
                "invoke": lambda self, prompt: type(
                    "Response",
                    (),
                    {"content": "Paris is the capital of France."},
                )()
            },
        )()
        answer = ConversationalAgent(model=model).run(
            "What is the capital of France?"
        )

        self.assertEqual(answer, "Paris is the capital of France.")

    def test_conversational_agent_uses_data_mind_manager_tone(self):
        from agents.conversational_agent import ConversationalAgent

        captured = {}

        class CapturingModel:
            def invoke(self, prompt):
                captured["prompt"] = prompt
                return type(
                    "Response",
                    (),
                    {"content": "Hello. How can I assist you?"},
                )()

        answer = ConversationalAgent(model=CapturingModel()).run(
            "hi",
            context="",
        )

        self.assertIn("You are DataMind", captured["prompt"])
        self.assertIn("never invent", captured["prompt"])
        self.assertEqual(answer, "Hello. How can I assist you?")

    def test_schema_advice_response_uses_matching_schema_only(self):
        from agents.schema_response_agent import SchemaResponseAgent

        captured = {}

        class CapturingModel:
            def invoke(self, prompt):
                captured["prompt"] = prompt
                return type(
                    "Response",
                    (),
                    {"content": "Review rating patterns by cuisine."},
                )()

        answer = SchemaResponseAgent(model=CapturingModel()).run(
            question="How can I improve restaurant ratings?",
            schema={
                "public.restaurants": {
                    "columns": [
                        {"name": "average_rating", "type": "FLOAT"},
                        {"name": "cuisine", "type": "TEXT"},
                    ],
                    "rows": [{"average_rating": 1.0}],
                },
            },
        )

        self.assertIn("public.restaurants", captured["prompt"])
        self.assertIn("average_rating", captured["prompt"])
        self.assertNotIn("'rows':", captured["prompt"])
        self.assertIn("have not", captured["prompt"])
        self.assertIn("Do not pad", captured["prompt"])
        self.assertIn("Do not claim", captured["prompt"])
        self.assertIn("your general knowledge", captured["prompt"])
        self.assertIn("Clearly distinguish general guidance", captured["prompt"])
        self.assertEqual(answer, "Review rating patterns by cuisine.")

    def test_schema_advice_routes_to_schema_grounded_llm(self):
        from orchestration import workflow as workflow_module

        intent = {"action": "schema_advice"}
        self.assertEqual(
            workflow_module.route_after_query(
                {
                    "unsupported_request": "",
                    "clarification": "",
                    "intent": intent,
                }
            ),
            "schema",
        )
        self.assertEqual(
            workflow_module.route_after_schema(
                {
                    "unsupported_request": "",
                    "intent": intent,
                }
            ),
            "schema_response",
        )

    def test_schema_qualified_table_is_not_falsely_ambiguous(self):
        schema = {
            "public.users": {
                "columns": [{"name": "id", "type": "INTEGER", "nullable": False}],
            },
            "analytics.users": {
                "columns": [{"name": "id", "type": "INTEGER", "nullable": False}],
            },
        }
        result = self.validator.run("SELECT id FROM public.users", schema=schema)
        self.assertTrue(result["valid"])
        with self.assertRaisesRegex(ValueError, "missing or ambiguous"):
            self.validator.run("SELECT id FROM users", schema=schema)

    def test_blocks_additional_postgres_admin_functions(self):
        for sql in (
            "SELECT pg_ls_dir('.') FROM public.products",
            "SELECT current_setting('data_directory') FROM public.products",
            "SELECT set_config('work_mem', '1MB', false) FROM public.products",
        ):
            with self.subTest(sql=sql):
                with self.assertRaisesRegex(ValueError, "Restricted SQL function"):
                    self.validator.run(sql, schema=self.schema)

    def test_table_list_question_handles_whats_contraction(self):
        from orchestration import workflow as workflow_module

        self.assertTrue(workflow_module.is_table_list_question("What's in the database?"))

    def test_filter_schema_strips_denied_tables_columns_and_fks(self):
        from agents.permission_service import PermissionService

        schema = {
            "public.orders": {
                "columns": [
                    {"name": "id", "type": "INTEGER", "nullable": False},
                    {"name": "secret", "type": "TEXT", "nullable": True},
                ],
                "primary_keys": ["id"],
                "foreign_keys": [
                    {
                        "columns": ["id"],
                        "references": "public.employees",
                        "referred_columns": ["id"],
                    }
                ],
            },
            "public.employees": {
                "columns": [{"name": "id", "type": "INTEGER", "nullable": False}],
            },
        }
        with patch.dict(
            os.environ,
            {
                "DATAMIND_DENIED_TABLES": "public.employees",
                "DATAMIND_DENIED_COLUMNS": "public.orders.secret",
            },
        ):
            filtered = PermissionService().filter_schema(schema)

        self.assertEqual(list(filtered.keys()), ["public.orders"])
        self.assertEqual(
            [col["name"] for col in filtered["public.orders"]["columns"]],
            ["id"],
        )
        self.assertEqual(filtered["public.orders"]["foreign_keys"], [])

    def test_all_tables_data_routes_separately_and_uses_hitl(self):
        from langgraph.types import Command
        from orchestration import workflow as workflow_module

        for prompt in (
            "show all tables data",
            "display all tables data",
            "show data from all tables",
        ):
            with self.subTest(prompt=prompt):
                self.assertEqual(
                    workflow_module.route_question({"question": prompt}),
                    "all_tables_data",
                )
        self.assertEqual(
            workflow_module.route_question({"question": "show all tables"}),
            "table_names",
        )

        schema = {
            "public.orders": {
                "columns": [{"name": "id", "type": "INTEGER", "nullable": False}],
            },
            "public.products": {
                "columns": [{"name": "name", "type": "TEXT", "nullable": False}],
            },
        }
        with patch.object(
            workflow_module,
            "discover_schema",
            return_value=schema,
        ), patch.object(
            workflow_module.database_agent,
            "run",
            side_effect=[
                {"columns": ["id"], "rows": [{"id": 1}], "row_count": 1},
                {"columns": ["name"], "rows": [{"name": "Tea"}], "row_count": 1},
            ],
        ) as execute:
            graph = workflow_module.build_workflow()
            config = {"configurable": {"thread_id": str(uuid4())}}
            pending = graph.invoke(
                {"question": "show all tables data"},
                config=config,
            )
            self.assertIn("__interrupt__", pending)
            approval = pending["__interrupt__"][0].value
            self.assertEqual(approval["type"], "read_approval")
            self.assertNotIn("SELECT *", approval["sql"])
            execute.assert_not_called()

            completed = graph.invoke(
                Command(resume={"approved": True}),
                config=config,
            )

        self.assertEqual(execute.call_count, 2)
        tables_data = completed["database_result"]["tables_data"]
        self.assertEqual(len(tables_data), 2)
        self.assertEqual(tables_data[0]["table"], "public.orders")
        self.assertEqual(tables_data[0]["rows"], [{"id": 1}])
        self.assertEqual(tables_data[1]["table"], "public.products")
        self.assertEqual(tables_data[1]["rows"], [{"name": "Tea"}])

    def test_all_tables_data_cancel_skips_database_queries(self):
        from langgraph.types import Command
        from orchestration import workflow as workflow_module

        with patch.object(
            workflow_module,
            "discover_schema",
            return_value={
                "public.orders": {
                    "columns": [{"name": "id", "type": "INTEGER", "nullable": False}],
                },
            },
        ), patch.object(
            workflow_module.database_agent,
            "run",
        ) as execute:
            graph = workflow_module.build_workflow()
            config = {"configurable": {"thread_id": str(uuid4())}}
            pending = graph.invoke(
                {"question": "display all tables data"},
                config=config,
            )
            self.assertIn("__interrupt__", pending)
            cancelled = graph.invoke(
                Command(resume={"approved": False}),
                config=config,
            )

        self.assertIn("cancelled that", cancelled["response"])
        execute.assert_not_called()


if __name__ == "__main__":
    unittest.main()
