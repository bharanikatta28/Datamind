# DataMind – Final Improvement and Acceptance Status

## Scope

This update improves the existing DataMind application in place. It does not
replace the FastAPI frontend, PostgreSQL integration, LangGraph agents, Gemini /
Groq providers, authentication, write approvals, exports, data-quality tools,
or existing API architecture.

## Implemented changes

### Financial discovery and correctness

- Replaced fixed physical financial-column lists and any `sales_data` preference
  with semantic candidate discovery from actual schema fields.
- Added local value profiling for numeric measure columns and complete distinct
  value retrieval for text `status` / `state` fields (bounded to 100 distinct
  values per status column). Profiles are cached briefly and are never sent to
  an external LLM.
- Added value-based discount treatment detection. When line totals already
  reflect discounts, no second deduction is made. When the source appears to be
  gross, a validated percentage/amount adjustment is used. Unclear discount
  meaning requires confirmation.
- Added value-observed order finality and expense approval filtering. The
  filter is attached only from observed matching values and verified metadata.
- Added date-column resolution through a validated related-table relationship,
  so line items can inherit an order-date filter from their Orders parent.
- Extended financial aggregation with average, minimum, maximum, and source-row
  counts for each discovered monetary source. Period analysis provides growth
  percentages. Top/bottom rankings cover revenue, COGS, operating expenses,
  gross profit and net profit when the requested dimension is joinable.
- Added an independent local Python `Decimal` verification pass. It streams
  source data from the read-only database connection and checks totals,
  averages, minima, maxima, row counts and period growth against SQL output.
  Verification is bounded by `DATAMIND_FINANCIAL_VERIFY_MAX_ROWS` (default
  250,000 rows). It is skipped and reported if the cap or another safe-read
  constraint prevents the check.
- Continued to withhold financial totals if a verification check fails.

### Spreadsheet-imported relationships

- PostgreSQL catalog metadata discovery uses four batched statements for
  relations, columns, primary keys and declared foreign keys rather than
  querying metadata separately for every table.
- For imported tables without declared foreign-key constraints, DataMind can
  infer conventional `<parent>_id` links. An inferred link is accepted only
  after validating parent-key uniqueness and checking that no non-null child
  values are orphaned. Inferred links are stored separately from declared
  foreign keys and are respected by schema filtering, schema relevance and SQL
  relationship planning.
- If a relationship is ambiguous or fails validation, it is not inferred.

### Conversation memory and restart behavior

- Thread-scoped context persists date ranges, filters, metrics, dimensions,
  financial column choices, pending financial clarifications, pending approval
  metadata and the last query reference.
- A follow-up financial question without a new date qualifier inherits the
  previous thread's date range. Explicit all-time requests clear it.
- LangGraph uses PostgreSQL checkpoints where configured and falls back to a
  durable SQLite checkpoint file. The application no longer silently downgrades
  to in-memory checkpoints when both durable stores fail. In-memory fallback
  requires explicit development-only opt-in.
- Existing chat history remains separate from LangGraph checkpoints. The
  checkpoint store is used to recover interrupted workflow state such as
  pending approvals; the conversation context database stores structured
  analytical metadata.

### Saved analyses, paging and charts

- Added owner-scoped saved-analysis storage and REST endpoints; added Save
  analysis / list / load / delete UI controls.
- Added result-query paging sessions and `/results/{query_id}/page`. The frontend
  renders a next-page control only when stable paging is possible using selected
  output columns in the SQL `ORDER BY`.
- Improved chart type/measure/dimension selection, repeated-category
  aggregation, time ordering, separate-currency series, currency axes and
  currency/percentage hover labels.
- Existing data quality, duplicate/missing-value, anomaly, query-explanation,
  summary and report-export features were preserved.

## Validation against the uploaded `fake_data.xlsx`

The workbook's separate relational sheets were loaded into an in-memory SQLite
staging database for a deterministic application-logic test. This is **not** a
live test against the user's PostgreSQL server. The staging tables intentionally
had no declared foreign-key constraints, so the relationship inference path was
exercised as it would be for ordinary spreadsheet imports.

Seven relationships were inferred and validated, including:

- `Order_Items.order_id` → `Orders.order_id`
- `Order_Items.product_id` → `Products.product_id`
- `Orders.customer_id` → `Customers.customer_id`
- `Orders.employee_id` → `Employees.employee_id`
- `Employees.department_id` → `Departments.department_id`
- `Expenses.department_id` → `Departments.department_id`
- `Expenses.employee_id` → `Employees.employee_id`

For 2025, the planner applied `Orders.status = 'Completed'` to order-item
revenue and COGS and `Expenses.approval_status = 'Approved'` to operating
expenses. The workbook states that revenue is the sum of `line_total` for
Completed orders and that gross profit is `line_total - line_cost`.

| Result | Application planner | Independent workbook-rule query |
|---|---:|---:|
| Completed-order revenue | 49,675,945.00 | 49,675,945.00 |
| Completed-order COGS | 34,982,407.12 | 34,982,407.12 |
| Completed order line rows | 457 | 457 |
| Approved expenses | 2,527,369.91 | 2,527,369.91 |
| Approved expense rows | 52 | 52 |
| Gross profit | 14,693,537.88 | 14,693,537.88 |
| Net profit (after approved expenses) | 12,166,167.97 | 12,166,167.97 |

The workbook value profile confirmed that `line_total` is already net of its
observed discount values for the selected sample, so no additional discount
subtraction was applied. The Python source verifier returned `verified` with
15 checks and no discrepancies after scanning 966 local source rows.

Top-five product gross-profit and bottom-five product-revenue rankings were
also executed against the staging data. Their Python verifier returned
`verified` (50 and 25 checks respectively, with no discrepancies).

## Tests and static checks actually executed

| Check | Result |
|---|---|
| Targeted finance, memory, formatting, chart and relationship tests | 25 passed |
| Subset not requiring SQLGlot import shim | 11 passed |
| Financial runtime tests | 14 passed using a minimal SQLGlot import stub because SQLGlot is absent here |
| Python `compileall` across project | Passed |
| JavaScript syntax (`node --check static/app.js`) | Passed |
| Full pytest collection | Blocked: 23 collection errors caused by missing runtime packages |

The SQLGlot stub was only used to allow pure planner / Decimal / persistence
unit tests to import. It does **not** test SQLGlot parsing, generated-SQL
validation, or security AST enforcement.

Missing runtime packages in this execution environment included `sqlglot`,
`langgraph`, `langchain_google_genai` and other project runtime dependencies.
Package installation could not be completed because this environment could not
reach the package index. No live PostgreSQL server or Gemini/Groq credentials
were connected, so live database and provider tests were not run.

## Local setup notes

1. Extract the ZIP into a new folder; retain the previous project folder as a
   rollback copy.
2. Copy your real `.env` values into the new folder; never use the example
   credentials. Do not copy private credentials into a shared ZIP.
3. Install the listed dependencies:

   ```bash
   python -m pip install -r requirements.txt
   ```

4. If PostgreSQL checkpoint setup prints `OperationalError` but the following
   SQLite-success message appears, the durable SQLite checkpoint fallback is
   active. To bypass the PostgreSQL checkpoint attempt directly, set:

   ```env
   DATAMIND_CHECKPOINT_BACKEND=sqlite
   DATAMIND_CHECKPOINT_SQLITE_PATH=database/datamind_checkpoints.sqlite3
   ```

5. If both durable checkpoint stores fail, the application now raises a clear
   startup error rather than silently losing pending approvals in memory. Do
   not enable `DATAMIND_ALLOW_MEMORY_CHECKPOINT_FALLBACK=true` in production.
6. Start the application and run `python -m pytest -q` in the configured local
   environment. Validate your actual database permissions and API credentials.

## Data-preservation notes

- `.env` and credentials are not included in the ZIP.
- Runtime chat history SQLite databases, LangGraph checkpoint files, audit logs,
  and transient generated chart artifacts are excluded so private local runtime
  data is not bundled. Copy the original runtime databases/logs into the new
  project only when you intentionally want to preserve them.
- `datamind_runtime_settings.json` and `.env.example` are included.

## Honest completion status

The code changes, targeted tests, static checks, and uploaded-workbook staging
validation described above were completed in this environment. **Full live
acceptance remains pending** until the ZIP is installed with the project's
actual dependencies and connected to the user's PostgreSQL database and chosen
LLM provider credentials. No claim is made that the complete test suite or live
PostgreSQL / Gemini / Groq workflows passed here.

## Performance optimisation addendum (2026-12-26)

- Removed the blocking wait for `/chat/threads` before rendering a completed assistant response. Sidebar refresh now runs in the background.
- Routed non-financial read questions directly to query planning, skipping numeric/status value profiling.
- Scoped financial profiling to candidate money tables and directly related status/date tables, increased the cache default to 300 seconds, guarded concurrent profile refreshes with a lock, and reused a single checked-out connection per table for numeric and status profiling.
- Disabled the additional complex-query planning LLM call by default (set `DATAMIND_ENABLE_LLM_QUERY_PLANNING=true` to restore it).
- Added a fast lexical/synonym schema matcher and made the heavyweight sentence-transformer fallback opt-in (`DATAMIND_SCHEMA_EMBEDDING_FALLBACK=true`).
- Removed the top-level NumPy import from schema discovery; NumPy is imported only when the optional embedding fallback runs.
- Added per-stage workflow and LLM provider latency logs (no prompt/result content is logged).
- Added `tests/test_performance_fast_paths.py`. Its three tests passed in this environment.

The targeted test command was `PYTHONPATH=. pytest -q tests/test_performance_fast_paths.py` (3 passed). Python compilation for all project `.py` files and Node syntax checks for the main frontend scripts also passed. Existing broad test files still cannot be collected in this environment because SQLGlot and LangGraph are not installed; live PostgreSQL and Gemini/Groq latency tests were not run.
