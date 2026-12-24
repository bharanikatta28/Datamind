from uuid import uuid4

import pandas as pd
from langgraph.types import Command

from orchestration.workflow import build_workflow
from database.connection import test_connection


def _confirm_pending_operation(pending):
    action = str(pending.get("action", "operation")).upper()
    print(f"\n--- CONFIRM {action} ---")
    if pending.get("table"):
        print(f"Table: {pending['table']}")
    elif pending.get("tables"):
        print(f"Tables: {', '.join(pending['tables'])}")
    if pending.get("explanation"):
        print(f"Summary: {pending['explanation']}")
    if pending.get("estimated_rows") is not None:
        print(f"Estimated rows: {pending['estimated_rows']}")
    if pending.get("sql"):
        print(f"SQL:\n{pending['sql']}")
    answer = input("Approve execution? (y/N): ").strip().casefold()
    return answer in {"y", "yes"}


def main():

    test_connection()

    app = build_workflow()
    thread_id = str(uuid4())
    config = {"configurable": {"thread_id": thread_id}}

    while True:

        question = input(
            "\nAsk your data question (exit to quit): "
        ).strip()

        if question.lower() in ["exit", "quit"]:

            break

        try:

            result = app.invoke(
                {"question": question},
                config=config,
            )

            while result.get("__interrupt__"):
                pending = result["__interrupt__"][0].value
                approved = _confirm_pending_operation(pending)
                result = app.invoke(
                    Command(resume={"approved": approved}),
                    config=config,
                )

            if result.get("response"):
                print(f"\n{result['response']}")
                db_result = result.get("database_result", {})
                tables_data = db_result.get("tables_data", [])
                if tables_data:
                    for table_entry in tables_data:
                        print(f"\n=== {table_entry['table']} ({table_entry['row_count']} rows) ===")
                        if table_entry.get("rows"):
                            print(pd.DataFrame(table_entry["rows"]).to_string(index=False))
                        else:
                            print("  No rows returned.")
                elif db_result.get("rows"):
                    print(pd.DataFrame(db_result["rows"]).to_string(index=False))
                continue

            clarification = result.get("clarification")
            if clarification:
                print(f"\nPlease clarify: {clarification}")
                continue

            analytics = result.get("analytics_result", {})
            metrics = analytics.get("metrics", {})
            database_result = result.get("database_result", {})
            rows = database_result.get("rows", [])

            print("\n========== RESULT ==========")

            if result.get("answer"):
                print(f"\n{result['answer']}")

            print("\nSummary:")
            if metrics:
                for name, value in metrics.items():
                    if isinstance(value, (int, float)):
                        value = f"{value:,.2f}"
                    print(f"  {name.replace('_', ' ').title()}: {value}")
            else:
                print(f"  {analytics.get('message', 'No summary available.')}")

            print(
                f"\nResults ({database_result.get('row_count', len(rows))} rows):"
            )
            if rows:
                print(pd.DataFrame(rows).head(20).to_string(index=False))
                if len(rows) > 20:
                    print(f"... showing 20 of {len(rows)} returned rows")
            else:
                print("  No rows returned.")

            if result.get("sql"):
                print("\nGenerated SQL:")
                print(result["sql"])

            if result.get("chart_path"):
                print(f"\nChart: {result['chart_path']}")

            print("\n============================")

        except Exception as e:

            print("Agent error:", str(e))


if __name__ == "__main__":

    main()