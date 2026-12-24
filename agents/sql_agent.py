from database import dialect as db
import logging
from pydantic import BaseModel, Field
from config import llm

logger = logging.getLogger(__name__)


class SQLResponse(BaseModel):

    sql: str = Field(
        description="A single SELECT query"
    )

    explanation: str = Field(
        description="Explanation of the query logic"
    )


class SQLAgent:

    def __init__(self):
        self.model = llm.with_structured_output(SQLResponse)

    def run(
        self,
        question,
        intent,
        schema,
        context="",
        previous_sql="",
        correction_feedback="",
        execution_plan=None,
    ):

        prompt = f"""
        You are an expert {db.LABEL} SQL generation agent.

        Generate one read-only {db.LABEL} SELECT query.

        RULES:
        1. Use only tables and columns in the schema.
        2. Use correct joins based on foreign keys.
        3. Do not invent columns.
        4. Do not generate INSERT, UPDATE or DELETE.
        5. Do not generate DDL.
        6. Do not use SELECT *. List column names explicitly. When the user
           asks for all columns, the whole table, all details or all data of
           a table, list EVERY column of that table from the schema; never
           leave columns out.
        7. Use appropriate aggregation.
        8. Do not impose an arbitrary row limit. Return all rows the user requested.
        9. Do not execute the query.
        10. Never request or include actual database records.
        11. For data-grounded questions asking what affects or could improve
            a metric (for example restaurant ratings), use only relevant
            schema fields to create local SQL aggregates that compare the
            metric across available dimensions. Return group-level statistics
            suitable for local analysis; do not make up findings or values.
            Include average metric and group count where available, and order
            groups so lower-performing groups can be identified locally.
        12. The prompt contains schema metadata only. Query results must never
            be sent to any LLM; all result analysis and user-facing findings
            must be produced locally.
        13. For revenue, expense or profit summaries: revenue is the sum of
            the sales/line-total amounts; cost of goods is the sum of the
            line-cost columns (or unit cost x quantity); gross profit is
            revenue minus cost of goods, or the sum of a gross_profit column
            if one exists; operating expenses come from an expenses table.
            Aggregate each measure in its own subquery or CTE before
            combining them, so joins never double count. Return clearly named
            measure columns (total_revenue, total_expenses, gross_profit).

        DATABASE SCHEMA:
        {schema}

        PRIOR CONTEXT (use only to resolve references in the current request):
        {context or "None"}

        CURRENT USER QUESTION:
        {question}

        QUERY INTENT:
        {intent}

        PREVIOUS SQL ATTEMPT:
        {previous_sql or "None"}

        CORRECTION FEEDBACK:
        {correction_feedback or "None"}

        APPROVED EXECUTION PLAN (metadata only):
        {execution_plan or "None"}

        If correction feedback is provided, fix the previous attempt while
        preserving the user's requested meaning. Do not ignore safety rules.

        Return the SQL and its explanation.
        """

        try:
            result = self.model.invoke(prompt)
        except Exception:
            logger.exception("SQL generation model invocation failed")
            return SQLResponse(
                sql="",
                explanation="The SQL model did not return a usable query.",
            )
        if result is None or not str(getattr(result, "sql", "")).strip():
            return SQLResponse(
                sql="",
                explanation="The SQL model did not return a usable query.",
            )
        return result