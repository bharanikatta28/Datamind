import os
import unittest

os.environ.setdefault("DATABASE_URL", "postgresql+psycopg://test:test@localhost/test")
os.environ.setdefault("GEMINI_API_KEY", "test-key")


class Reply:
    def __init__(self, content):
        self.content = content


class CapturingModel:
    def __init__(self, content="Working capital is current assets minus current liabilities."):
        self.prompts, self.content = [], content

    def invoke(self, prompt):
        self.prompts.append(prompt)
        return Reply(self.content)


class BusinessChatTests(unittest.TestCase):
    def test_agent_answers_with_honesty_rules_and_no_data(self):
        from agents.business_chat_agent import BusinessChatAgent

        model = CapturingModel()
        answer = BusinessChatAgent(model=model).run("What is working capital?", context="Earlier: hello")
        self.assertIn("Working capital", answer)
        prompt = " ".join(model.prompts[0].split())
        self.assertIn("What is working capital?", prompt)
        self.assertIn("Earlier: hello", prompt)
        self.assertIn("not a verified fact about the user's company", prompt)
        self.assertIn("offering to check them", prompt)
        self.assertNotIn("schema", prompt.lower())

    def test_agent_joins_list_content_blocks(self):
        from agents.business_chat_agent import BusinessChatAgent

        model = CapturingModel([{"text": "Part one. "}, {"text": "Part two."}])
        self.assertEqual(BusinessChatAgent(model=model).run("hi"), "Part one. Part two.")

    def test_business_chat_routes_without_schema_lookup(self):
        from orchestration import workflow

        state = {"unsupported_request": "", "clarification": "", "intent": {"action": "business_chat"}}
        self.assertEqual(workflow.route_after_query(state), "business_chat")
        self.assertEqual(workflow.route_after_schema(state), "business_chat")

    def test_advice_with_no_matching_table_falls_back_to_business_chat(self):
        from unittest.mock import patch
        from orchestration import workflow

        state = {"question": "How can I improve employee morale?",
                 "intent": {"action": "schema_advice", "intent": "advice"}}
        with patch.object(workflow.permission_service, "filter_schema", return_value={}), \
             patch.object(workflow, "discover_schema", return_value={}), \
             patch.object(workflow.schema_agent, "run", return_value={}):
            update = workflow.schema_node(state)
        self.assertEqual(update["intent"]["action"], "business_chat")
        self.assertEqual(update["unsupported_request"], "")
        self.assertEqual(update["schema"], {})

    def test_business_node_never_reads_the_database(self):
        from unittest.mock import patch
        from orchestration import workflow

        model = CapturingModel("General advice.")
        with patch.object(workflow, "business_chat_agent", workflow.BusinessChatAgent(model=model)), \
             patch.object(workflow, "discover_schema") as discover, \
             patch.object(workflow, "database_node") as database:
            out = workflow.business_chat_node({"question": "How do I price my products?"})
        self.assertEqual(out["response"], "General advice.")
        discover.assert_not_called()
        database.assert_not_called()


if __name__ == "__main__":
    unittest.main()
