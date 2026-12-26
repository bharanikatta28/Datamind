# DataMind

DataMind is a FastAPI and LangGraph conversational database assistant for
PostgreSQL. It combines structured intent understanding, dynamic SQL,
local analytics, interactive Plotly charts, and explicit approval for
database mutations.

## Security and privacy

- Database credentials are read only from environment variables.
- Generated SQL is parsed and validated with SQLGlot before execution.
- Read queries run through read-only transactions with a 30-second timeout
  and return all requested rows without an arbitrary row-count cap.
- Inserts, updates, deletes, and table drops through chat require explicit
  confirmation before execution.
- Database rows and query results stay inside the application. They are never
  sent to Gemini, Groq, or another external LLM, including when Private Data
  Analysis is enabled.
- All table schemas are indexed locally; only schema metadata relevant to a
  question may be sent to the LLM for SQL generation or schema-grounded advice.
- Schema matching uses a local sentence-transformer model. The model is
  downloaded to the local model cache on first use; table and column metadata
  are embedded locally and are not sent to an embedding service.
- Schema-grounded answers may use the LLM's general knowledge, but do not
  claim database trends or values without locally computed results.
- Conversation history is stored locally in SQLite and retrieved only within
  the same chat thread. Context sent to an LLM is limited to the current
  question, relevant prior questions, safe non-database replies and analytical
  metadata. Database-backed result values and SQL result rows are not included.
- The browser keeps a local IndexedDB display cache for recent chats on that
  device. Cached database results are restored for display only; they are not
  sent to an LLM. Deleting a chat removes its browser cache, SQLite memory and
  chart files; clearing browser site data also removes the local cache.
- Chat requests are stored as durable jobs in the local SQLite conversation
  database before the analysis starts. The analysis continues on the server if
  the user navigates to the Users page or closes the chat view. When the chat is
  reopened, the browser reconnects to the existing job and restores its loading
  indicator or completed answer. Queued/running jobs are re-queued after a
  single-process server restart.

## Users and roles

Roles: viewer, analyst, manager, admin. An admin manages accounts on the **Users**
page (`/admin`; API: `GET|POST /admin/users`, `PATCH|DELETE /admin/users/{username}`).
Accounts are stored in PostgreSQL (`datamind_auth.users`) with salted scrypt hashes.
`DATAMIND_USERS="name:password:role,..."` still works as a fallback; it is plain text in
your environment, so remove entries once database accounts exist. A name present in both
is checked against the database only.

With no accounts at all, only requests from the same computer are allowed. Open
`/admin` there and add an admin first. At least one admin must always remain.

The `DATABASE_URL` role needs `CREATE` on the database the first time a user is added.
The app hides `datamind_auth` from chat, reports and exports. For a second barrier, set
`READ_ONLY_DATABASE_URL` and `WRITE_DATABASE_URL` to roles with no access to that schema.
Use HTTPS for any remote access: HTTP Basic sends the password with every request.

To test against a disposable real database, set `DATAMIND_TEST_PG_URL` and run `pytest`.

## LLM providers

Gemini is the default. Set `LLM_PROVIDER=groq` to use Groq instead, and
`LLM_FALLBACK_PROVIDER` to name a second provider that is tried only when the
first one raises an error (quota, network, bad key). Each provider needs its own
key (`GEMINI_API_KEY`, `GROQ_API_KEY`). The default Groq model is `openai/gpt-oss-120b`. The choice does not change what is sent:
questions and schema metadata only, never database rows.

## Database support

PostgreSQL only. The app refuses to start if `DATABASE_URL`, `READ_ONLY_DATABASE_URL`
or `WRITE_DATABASE_URL` points to any other database type. (SQLite is used only for
local chat memory, never for business data.)

## Setup

1. Create an environment file:

   ```powershell
   Copy-Item .env.example .env
   ```

2. Fill in `DATABASE_URL`, `GEMINI_API_KEY`, and `IMPORT_TOKEN_SECRET`.
   `SCHEMA_EMBEDDING_MODEL` selects the local schema-matching model, and
   `SCHEMA_SIMILARITY_THRESHOLD` controls the minimum cosine similarity for
   matching a table. The default model is downloaded and cached on first use.
3. Install dependencies:

   ```powershell
   python -m pip install -r requirements.txt
   ```

4. Start the API:

   ```powershell
   python -m uvicorn web:app --reload
   ```

Chat jobs use one background worker by default to avoid concurrent access
to a local SQLite LangGraph checkpointer. Set `DATAMIND_CHAT_WORKERS` to a
value up to `16` only after validating concurrency with your configured
checkpoint backend. Run a single Uvicorn worker when using the built-in
SQLite-backed job recovery; multiple application processes need a shared
external job queue/worker for distributed execution.

## API

- `POST /chat` - Send a conversational question (synchronous compatibility endpoint).
- `POST /ask/jobs` - Start a durable background chat request and return a job ID.
- `GET /ask/jobs/{job_id}` - Poll a background request and retrieve its result.
- `GET /chat/threads/{session_id}/latest-job` - Restore the latest request state when reopening a chat.
- `GET /chat/history/{session_id}` - Retrieve metadata-only conversation history.
- `POST /chat/confirm` - Confirm a pending database operation.
- `POST /chat/cancel` - Cancel a pending database operation.
- `DELETE /chat/threads` - Delete all saved chat threads and generated chat charts.
- `DELETE /chat/memory/{session_id}` - Delete saved memory for one chat thread.
- `DELETE /chat/memory/{session_id}/from/{turn_number}` - Remove an edited prompt and later turns.
- `GET /database/schema` - Retrieve database table metadata.
- `GET /health` - Check application and database health.
- `POST /import/preview` - Preview a CSV or Excel import.
- `POST /import/approve` - Confirm a validated file import.
- `GET /insights/summary`, `/insights/report.xlsx` and `/insights/report.pdf` - Build a local business report for `table`, `date_column`, `amount_column`, and optional `period` (`daily`, `weekly`, `monthly`, `quarterly`, or `annual`; defaults to `monthly`). Reports need at least 7 days, 6 weeks, 6 months, 4 quarters, or 2 years respectively. PostgreSQL performs the period bucketing and aggregation (dates or amounts saved as text are grouped in PostgreSQL and then read inside this app, without changing the table); generated Excel/PDF files include an executive summary, KPIs, trends, chart, observations, risks and recommendations. Analyst role or higher is required. The **Reports** button in the sidebar calls these.
- `GET /insights/export.csv` and `GET /insights/export.xlsx` - Export every record of one `table` (only columns the access policy allows; analyst role or higher). CSV is streamed in batches; Excel is limited to 1,048,575 rows. Records never go to the LLM.
- `GET /advanced/performance` - Read PostgreSQL `pg_stat_statements` when the DBA has enabled it; otherwise returns setup instructions.
- `GET /advanced/index-recommendations` - Find foreign-key columns without a matching leading index and suggest (not execute) index DDL.
- `GET /advanced/query-plan?sql=...` - Run plain PostgreSQL `EXPLAIN` for one permitted SELECT; the query itself is not executed.
- `GET /advanced/lineage?sql=...` - Extract source tables and referenced columns from one permitted SELECT.
- `GET /advanced/anomalies?table=...&date_column=...&amount_column=...` - Detect period outliers using median absolute deviation over PostgreSQL aggregates.
- `GET /advanced/compare?table=...&group_column=...&amount_column=...` - Compare grouped business segments using PostgreSQL aggregation.
- `GET /advanced/recommendations?...` and `GET /advanced/alerts/check?...` - Return rule-based observations and on-demand alerts from aggregate trends.
- `POST /advanced/what-if` - Calculate a hypothetical revenue/cost/expense scenario from user-supplied assumptions; does not change database data.
- `POST /advanced/schema/snapshot` and `GET /advanced/schema/changes` - Save a local schema metadata snapshot and compare it with the current PostgreSQL schema.

Advanced analytics operate on aggregates or metadata and do not send database rows to an LLM. Alerts are on-demand; scheduled notifications require a scheduler or notification integration. Index suggestions are heuristic and must be reviewed before applying.

The existing `/ask` and `/approve` endpoints remain available for compatibility.

## Production workflow

Read requests pass through intent classification, relevant schema discovery,
complexity planning, SQL generation, deterministic SQLGlot validation,
application permission checks, PostgreSQL read-only execution, local analytics,
deterministic result verification, optional visualization, and local answer
formatting. This flow does not send database rows or query results to the LLM.

## Private local table analysis

Asking to analyse a table (for example "analyse the sales table") reads up to
5,000 rows inside the application and calculates summary statistics locally.
It does not send sample rows, raw categorical values, complete query results,
or database records to Gemini, Groq, or another external LLM. Only aggregate
metadata such as row counts, numeric summaries, date ranges and distinct-value
counts are used to write the local summary. Personal-looking columns and
columns blocked by the access policy are excluded from the summary. Name-based
personal-data detection is a defence-in-depth measure and cannot guarantee that
all sensitive columns are identified, so configure `DATAMIND_DENIED_COLUMNS`
for your schema. Private Data Analysis is OFF by default. An administrator (or
the local unauthenticated owner when running on localhost) can switch it ON or
OFF in Settings. The switch updates `DATAMIND_ALLOW_AI_ANALYSIS` at runtime and
persists the choice in `datamind_runtime_settings.json`. The historical
setting name is retained for compatibility; it controls local analysis only
and does not enable external AI access to database rows.

Write requests pass through the write plan, SQL/type validation, permission
checks, explicit human approval, approval-to-operation binding, transaction
execution, and audit logging. Cancelled operations do not execute.
Charts are generated only when explicitly requested.

Ambiguous requests trigger a clarification turn before execution. If the
agent still cannot resolve the request after the user refines it, the chat
offers a guided template for the goal, data/fields, filters, and preferred
output. The user must submit the refined request before the workflow continues.

Configure restricted roles and optional application restrictions:

```sql
CREATE ROLE datamind_readonly LOGIN PASSWORD 'replace-me';
GRANT CONNECT ON DATABASE datamind TO datamind_readonly;
GRANT USAGE ON SCHEMA public TO datamind_readonly;
GRANT SELECT ON ALL TABLES IN SCHEMA public TO datamind_readonly;
ALTER DEFAULT PRIVILEGES IN SCHEMA public
GRANT SELECT ON TABLES TO datamind_readonly;

CREATE ROLE datamind_writer LOGIN PASSWORD 'replace-me';
GRANT CONNECT ON DATABASE datamind TO datamind_writer;
GRANT USAGE ON SCHEMA public TO datamind_writer;
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public
TO datamind_writer;
```

Column restrictions are checked in the application. For a second barrier, grant
`SELECT` on only the permitted columns to the read-only role.

Bulk "delete all data" and "drop all tables" run on `WRITE_DATABASE_URL` without
`CASCADE`, so they stop if anything outside the list depends on those tables.
`TRUNCATE ... RESTART IDENTITY` needs the write role to own the tables.

Table deletion is enabled by default and requires explicit in-app confirmation
for every table. Set `DATAMIND_ALLOW_DROP_TABLE=false` to disable it. PostgreSQL
does not provide a grantable `DROP` table privilege: the configured write
database role must own each table it drops (or otherwise have equivalent
administrative authority). Do not use a superuser account for routine writes.

Additional environment settings:

- `READ_ONLY_DATABASE_URL`: read-only PostgreSQL role used for query execution.
- `WRITE_DATABASE_URL`: write PostgreSQL role used only for approved mutations.
- `DATAMIND_ALLOWED_TABLES`: optional comma-separated read/write table allowlist.
- `DATAMIND_DENIED_TABLES`: optional comma-separated table denylist.
- `DATAMIND_ALLOWED_COLUMNS`: optional comma-separated column or
  `table.column` allowlist.
- `DATAMIND_DENIED_COLUMNS`: optional comma-separated restricted column or
  `table.column` denylist.
- `DATAMIND_ALLOW_DROP_TABLE`: enables the application DDL policy (default
  `true`).
- `DATAMIND_CONFIRM_READS`: requires explicit human-in-the-loop confirmation
  before executing generated read-only `SELECT` queries (default `true`).
- `DATAMIND_CHECKPOINT_BACKEND`: `auto` (PostgreSQL then SQLite fallback),
  `postgres`, `sqlite`, or `memory` (tests only).
- `LANGGRAPH_CHECKPOINT_DATABASE_URL`: optional separate PostgreSQL URL for
  durable workflow checkpoints; defaults to `DATABASE_URL`.
- `DATAMIND_CHECKPOINT_SQLITE_PATH`: optional local SQLite checkpoint path.
- `DATAMIND_CHECKPOINT_SCHEMA`: isolated PostgreSQL schema for LangGraph
  checkpoints (default `datamind_internal`); it is excluded from chat schema discovery.
- `DATAMIND_ALLOW_MEMORY_CHECKPOINT_FALLBACK`: defaults to `false`; DataMind
  refuses a silent in-memory downgrade if both durable checkpoint backends fail.
  Enable only temporarily for local development/testing.
- `LANGGRAPH_STRICT_MSGPACK`: keep checkpoint deserialization restricted to
  known-safe types (default `true`).



### Checkpoint persistence troubleshooting

`PostgreSQL checkpoint setup unavailable (...); trying SQLite fallback` is a warning, not a failure by itself. If the SQLite success message follows, LangGraph checkpoints are durable in `database/datamind_checkpoints.sqlite3`; the main analytics database remains PostgreSQL. To bypass the PostgreSQL checkpoint attempt on a machine where PostgreSQL checkpoint privileges are unavailable, set `DATAMIND_CHECKPOINT_BACKEND=sqlite`. Install dependencies with `python -m pip install -r requirements.txt` so `langgraph-checkpoint-sqlite` is available.

The application no longer silently falls back to in-memory checkpointing when both durable stores fail. This prevents pending approvals and interrupted workflows from appearing durable when they would be lost on restart. `DATAMIND_CHECKPOINT_BACKEND=memory` or `DATAMIND_ALLOW_MEMORY_CHECKPOINT_FALLBACK=true` is an explicit development-only choice.


## Financial accuracy, data relationships and analytics

- Financial fields are discovered dynamically from schema semantics plus local,
  bounded value profiles. There is no preferred `sales_data` table and no
  physical-column allowlist. Multiple plausible source tables are presented for
  confirmation so preview/joined tables are not double-counted with normalized
  line-item tables.
- Discount handling compares observed extended values to unit price × quantity
  and observed discount values. It avoids deducting a discount twice, applies a
  validated adjustment when the stored amount is gross, and requests confirmation
  when the stored meaning cannot be established.
- Observed transaction/approval status values are used when available. For
  example, completed order rows and approved expense rows are kept separate.
  A date range can use an unambiguous date column on a validated related table.
- Money summaries include total, average, minimum, maximum and source-row counts
  for each discovered measure. Period reporting includes revenue growth, and
  rankings support top/bottom revenue, cost, expense, gross-profit and net-profit
  performers when a valid relationship path exists.
- Before a financial answer is shown, the application can stream the relevant
  source values locally and recompute aggregates with `Decimal` in Python. This
  second check is bounded by `DATAMIND_FINANCIAL_VERIFY_MAX_ROWS`; if it cannot
  complete, the answer reports the limitation instead of claiming verification.
- PostgreSQL schema metadata is read in four batched catalog queries. When
  spreadsheet-imported tables have no declared foreign keys, DataMind may infer
  conventional `<parent>_id` relationships only after checking parent-key
  uniqueness and that no non-null child values are orphaned. Inferred links are
  kept separate from database-declared constraints.

## Saved analyses and result paging

- The chat provides **Save analysis** and a saved-analysis list. Records are
  owner-scoped and stored in the existing local conversation-memory database.
- Large result sets can request later pages from `/results/{query_id}/page`.
  Pagination is enabled only when the SQL has a stable `ORDER BY` using selected
  output columns; otherwise the UI explains why it cannot safely page.
- Plotly charts select a measure and dimension from result semantics, aggregate
  repeated categories appropriately, keep separate currency series separate,
  and format currency/percentage axis and hover values consistently.

## Response latency tuning

- The assistant response is rendered without waiting for the recent-chat sidebar refresh.
- Non-financial read questions skip financial value profiling.
- Financial value profiles are cached for 300 seconds by default and scoped to financial source tables plus related status/date tables.
- The separate complex-query planning LLM call is off by default; turn it on with `DATAMIND_ENABLE_LLM_QUERY_PLANNING=true` if you prefer more elaborate planning over lower latency.
- Fast lexical/synonym-based schema retrieval is the default. Enable the sentence-transformer fallback with `DATAMIND_SCHEMA_EMBEDDING_FALLBACK=true` only when your schema uses terminology that the fast matcher cannot resolve.
- Workflow-stage and LLM-provider durations are written to the server log without including prompts, database records or answers.

