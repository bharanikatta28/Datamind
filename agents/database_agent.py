from database.executor import execute_query, page_result_rows
from agents.validation_agent import SQLValidationAgent


class DatabaseAgent:
    def __init__(self, validator=None):
        self.validator = validator or SQLValidationAgent()

    def run(self, sql):
        # The workflow already validates schema and permissions. Repeat the
        # syntax/operation/function checks immediately before execution so a
        # future caller cannot bypass the read-only SQL boundary accidentally.
        validated = self.validator.run(sql)
        if not validated.get("valid") or not validated.get("sql"):
            raise ValueError("The query failed DataMind's SQL safety policy.")
        return execute_query(validated["sql"], limit=page_result_rows())
