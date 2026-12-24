"""Delete-table detection, follow-up replies and read error reasons."""
import ast
import re
from pathlib import Path


def load(path, *names):
    """Loads single definitions, so these tests need no database or model."""
    tree = ast.parse(Path(path).read_text(encoding="utf-8-sig"))
    def wanted(node):
        if isinstance(node, (ast.FunctionDef, ast.ClassDef)):
            return node.name in names
        return isinstance(node, ast.Assign) and getattr(node.targets[0], "id", "") in names
    scope = {"re": re}
    exec(compile(ast.Module([n for n in tree.body if wanted(n)], []), path, "exec"), scope)
    return scope


LONG = "public.datamind_fake_company_data_with_visible_rows"
flow = load("orchestration/workflow.py", "table_drop_request", "read_failure_reason", "_match_tables_by_name",
            "_DROP_VERBS", "_DROP_ROW_WORDS", "_DROP_QUESTION_STARTS", "_DROP_STOP_WORDS",
            "_DROP_EXPLICIT_WORDS", "_DROP_ALL_RE", "_DROP_DATA_SUFFIX_RE", "_DROP_NEGATION_RE")


def drop(question):
    return flow["table_drop_request"](question, lambda: {LONG: {}})


def test_table_name_containing_row_words_can_be_dropped():
    name = LONG.split(".")[1]
    assert drop(f"drop table {name}") == {"mode": "drop"}
    assert drop(f"delete the table {name}") == {"mode": "drop"}
    assert drop(f"delete {name}") == {"mode": "ambiguous"}


def test_row_deletes_are_still_not_table_drops():
    assert drop(f"delete rows from {LONG.split('.')[1]} where city is Pune") is None
    assert drop("delete all data from the table") is None


class Denied(Exception):
    sqlstate = "42501"


def test_read_failure_reason_names_the_fix_without_leaking_values():
    try:
        try:
            raise Denied("secret@example.com")
        except Denied as error:
            raise RuntimeError(f"Query execution failed: {error}")
    except RuntimeError as wrapped:
        reason = flow["read_failure_reason"](wrapped, "public.sales", "reader")
    assert "GRANT SELECT ON public.sales TO reader;" in reason and "secret" not in reason


def test_bare_table_name_answers_the_drop_question():
    web = load("web.py", "_answer_to_drop_question")
    web["discover_schema"] = lambda: {LONG: {}}
    web["permission_service"] = type("P", (), {"filter_schema": staticmethod(lambda s: s)})
    asked = [{"memory_response": "Which table should I drop? These are ..."}]
    name = LONG.split(".")[1]
    answer = web["_answer_to_drop_question"]
    assert answer(name, asked) == f"delete the {name} table"
    assert answer("cancel", asked) == "cancel"
    assert answer(name, [{"memory_response": "Hello"}]) == name


def test_display_the_data_needs_no_model():
    found = load("orchestration/workflow.py", "named_tables_data_request", "_match_tables_by_name",
                 "_ALL_TABLES_VERBS", "_ALL_TABLES_FILLER", "_NAMED_READ_EXTRA_WORDS", "_ANALYTIC_WORDS",
                 "_DROP_VERBS", "_NAMED_READ_BLOCKED_WORDS")
    ask = lambda q: found["named_tables_data_request"](q, lambda: {LONG: {}})
    assert ask("display the data") == ask("show all data") == [LONG]
    assert ask("display the data where city is Pune") is None
    assert ask("show it") is None


def test_only_sql_mistakes_are_retried():
    check = load("orchestration/workflow.py", "rewrite_can_help", "_REWRITABLE_CODES")["rewrite_can_help"]
    class Failure(Exception):
        def __init__(self, sqlstate):
            self.sqlstate = sqlstate
    assert check(Failure("42703")) and check(Failure("22P02"))
    assert not check(Failure("42501")) and not check(Failure("08006")) and not check(RuntimeError())


def test_go_ahead_after_sales_advice_asks_for_sales_by_product():
    web = load("web.py", "_follow_up_question", "_GO_AHEAD")
    web["_answer_to_drop_question"] = lambda question, turns: question
    advice = [{"question": "how to increase the sales of product ?",
               "memory_response": "... I can look at your sales data ..."}]
    assert web["_follow_up_question"]("do it", advice) == "sales by product"
    assert web["_follow_up_question"]("list tables", advice) == "list tables"
    assert web["_follow_up_question"]("do it", []) == "do it"
