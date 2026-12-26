# Hotfix: `plan_financial_query` import error

The workflow imports two public helpers from `analytics_tools.semantic_finance`:

```python
from analytics_tools.semantic_finance import plan_financial_query, sql_violations
```

A previous packaged build accidentally omitted the definitions of these two functions (and the private overview-intent helper they use). This caused Python to raise `ImportError` while importing `orchestration.workflow`.

The current build restores the original planner and SQL validation implementation while retaining the newer currency-aware and NULL-safe financial SQL builders. A regression test now checks that the workflow-facing exports exist and that ambiguous revenue mappings still request user confirmation.

No change to `web.py` or the import line in `orchestration/workflow.py` is needed. Replace the project folder with this corrected build, or replace only `analytics_tools/semantic_finance.py` with the supplied corrected module.
