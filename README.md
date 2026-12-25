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
- Database rows are processed locally. They reach the LLM only when a user clicks
  **Allow** under a result (see "AI reading of data" below).
- All table schemas are indexed locally; only schema metadata relevant to a
  question may be sent to the LLM for SQL generation or schema-grounded advice.
- Schema matching uses a local sentence-transformer model. The model is
  downloaded to the local model cache on first use; table and column metadata
  are embedded locally and are not sent to an embedding service.
- Schema-grounded answers may use the LLM's general knowledge, but do not
  claim database trends or values without locally computed results.
- Chat memory is stored locally in SQLite and retrieved only within the same
  chat thread. Relevant prior questions and safe assistant replies are used
  as model context; database-backed answers and result rows are never stored
  in SQLite or sent to the model as memory context.
- To restore complete recent chats, the browser keeps a local IndexedDB display
  cache on that device. Cached database results are sent back to the server
  and model only through the **Allow** button. Deleting an individual chat or using Delete All Chats removes its
  browser cache, SQLite memory, and chart files; clearing browser site data
  also removes the local cache.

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

## API

- `POST /chat` - Send a conversational question.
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

## AI reading of data

Asking to analyse or summarise a table (for example "analyse the sales table")
reads up to 5,000 rows and sends up to 50 sample rows, up to 30 columns and
column summaries to the configured LLM provider. There is no extra permission
prompt and no SQL confirmation for this. Other requests do not send records.
Columns whose names look personal (email, phone, address, ids, account numbers,
salary, person names) and columns blocked by the access policy are removed
first; email addresses and long numbers inside other text are hidden. This is
matching on names and patterns, so it can miss personal data stored under an
unusual column name. AI Analysis is OFF by default. An administrator (or the
local unauthenticated owner when running on localhost) can switch it ON or OFF
in Settings. The switch updates `DATAMIND_ALLOW_AI_ANALYSIS` at runtime and
persists the choice in the ignored `datamind_runtime_settings.json` file. When
OFF, the table-analysis workflow refuses to send table rows to the AI provider.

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


## Steps 13–29 consolidation

See [FINAL_ACCEPTANCE_STATUS.md](FINAL_ACCEPTANCE_STATUS.md) for the exact implementation scope, test results, and outstanding live-environment acceptance work.
