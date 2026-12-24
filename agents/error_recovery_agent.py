_SQLSTATE_HINTS = {
    "42601": "SQL syntax error",
    "42703": "a column does not exist",
    "42P01": "a table does not exist",
    "42702": "a column reference is ambiguous",
    "42803": "a column must be grouped or aggregated",
    "42804": "data types do not match",
    "42883": "no function or operator fits these data types",
    "22P02": "a value could not be converted to the requested type",
    "22007": "invalid date or time format",
    "22012": "division by zero",
    "57014": "the query timed out",
}


def safe_feedback(error):
    seen = error
    while seen is not None:
        code = getattr(getattr(seen, "orig", seen), "sqlstate", None)
        if code:
            hint = _SQLSTATE_HINTS.get(code, "the database rejected the query")
            return f"Query failed: {hint} (PostgreSQL code {code})."
        seen = seen.__cause__ or seen.__context__
    return "Query failed: the database rejected the query."


class ErrorRecoveryAgent:
    def recover(self, error, sql_attempts=0, max_attempts=3):
        message = str(error)
        normalized = message.casefold()
        category = "database_error"
        guidance = "Please refine the request and try again."

        if "syntax" in normalized or "invalid sql" in normalized:
            category = "sql_syntax"
            guidance = "The generated SQL was invalid; the query will be corrected if retries remain."
        elif "does not exist" in normalized or "missing" in normalized:
            category = "missing_schema"
            guidance = "Check the table or column name and connected database schema."
        elif "permission" in normalized or "denied" in normalized:
            category = "permission"
            guidance = "Your database role or DataMind policy does not allow this operation."
        elif "timeout" in normalized or "statement_timeout" in normalized:
            category = "timeout"
            guidance = "Add a narrower filter or aggregation and try again."
        elif "connection" in normalized or "unavailable" in normalized:
            category = "connection"
            guidance = "The database connection is unavailable."
        elif "no rows" in normalized or "no records" in normalized:
            category = "empty_result"
            guidance = "Try adjusting the filters or time period."

        recoverable = sql_attempts < max_attempts and category in {
            "sql_syntax",
            "missing_schema",
            "timeout",
        }
        return {
            "category": category,
            "message": message,
            "guidance": guidance,
            "recoverable": recoverable,
            "attempt": sql_attempts,
        }
