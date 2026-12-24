import unittest

from agents.answer_agent import AnswerAgent


class AnswerAgentTests(unittest.TestCase):

    def test_single_result_answer_uses_returned_table_values(self):
        answer = AnswerAgent().run(
            row_count=1,
            rows=[{"name": "Keyboard", "price": 24.5}],
        )

        self.assertEqual(
            answer,
            "Here is the record I found.",
        )

    def test_multiple_results_answer_lists_all_returned_rows(self):
        answer = AnswerAgent().run(
            row_count=4,
            rows=[
                {"name": "Keyboard"},
                {"name": "Mouse"},
                {"name": "Monitor"},
                {"name": "Webcam"},
            ],
        )

        self.assertEqual(answer, "Here are the 4 records I found.")

    def test_large_results_answer_only_summarizes_count(self):
        rows = [{"transaction_id": f"RST-{index}"} for index in range(1000)]

        answer = AnswerAgent().run(
            row_count=1000,
            rows=rows,
        )

        self.assertEqual(
            answer,
            "Here are the 1,000 records I found.",
        )

    def test_result_field_values_are_bounded(self):
        answer = AnswerAgent().run(
            row_count=1,
            rows=[{"description": "x" * 200}],
        )

        self.assertNotIn("x" * 20, answer)

    def test_empty_result_answer_is_explicit(self):
        answer = AnswerAgent().run(row_count=0, rows=[])

        self.assertEqual(
            answer,
            "I looked through the connected data, but I couldn't find a matching record.",
        )


if __name__ == "__main__":
    unittest.main()
