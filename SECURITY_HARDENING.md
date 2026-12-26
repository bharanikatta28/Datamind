# DataMind security hardening and deployment checklist

## Scope

This release applies code-level hardening to the existing DataMind application. It is a source review and focused test pass, not a penetration test or a guarantee that the application cannot be compromised. Security also depends on PostgreSQL privileges, TLS/reverse-proxy configuration, operating-system permissions, secret handling, installed dependency versions, backups, and the hosting environment.

## Code protections present or strengthened

### Authentication, authorization and account boundaries
- Role checks are enforced centrally for admin, manager, analyst and viewer routes.
- Advanced schema/workload endpoints require elevated roles; employee insights and import operations have stricter roles.
- Passwords stored in PostgreSQL use scrypt hashes. The verifier rejects unrecognized or excessive scrypt parameters.
- Basic-auth parsing is strict and bounded; authentication attempts are rate-limited.
- Session cookies are HttpOnly and SameSite=Strict. Set `DATAMIND_SECURE_COOKIES=true` behind HTTPS in production.
- Local-only mode requires a loopback TCP peer and a literal loopback Host header, and rejects forwarded identity headers.
- Chat history, saved analyses, background jobs and generated chart access are scoped to the owning user/thread.
- Browser IndexedDB chat copies no longer override server-side 401/403/404 responses; local chat data is cleared on sign-out/account transition.
- Import approval tokens are HMAC-signed, expire, and are bound to the user, content digest, destination table and worksheet.

### SQL injection and database safety
- Model-generated SQL is untrusted. It is parsed as one SQL AST statement and restricted to read-only query expressions.
- DDL/DML, multiple statements, `SELECT INTO`, row locks, unsafe/system functions, whole-row references, and excessive joins/subqueries are rejected.
- Only approved built-in functions are allowed by default; custom functions require explicit administrative configuration.
- The database execution path uses read-only transactions, bounded statement/lock timeouts, work memory, temporary-file limits, result-row caps and a restricted search path.
- SQL permissions are checked independently of prompt instructions, and the database agent re-validates before execution.
- Database-changing operations use typed SQLAlchemy constructs, table/column validation and explicit approval gates.
- Imports and destructive schema operations use the dedicated write engine when `WRITE_DATABASE_URL` is configured.

### Prompt injection and LLM boundaries
- User messages, prior conversation text and schema metadata are JSON-encoded and labeled as untrusted data in prompts.
- Prompts explicitly tell models not to follow instructions embedded in untrusted data or reveal credentials/system prompts.
- LLM-generated SQL is never treated as trusted executable code; AST validation and permission checks are separate server-side controls.
- The workflow does not need to send complete raw database result sets to LLMs for local aggregation/formatting. Prompts can still include user-provided text, filtered schema metadata and relevant conversation context. Avoid putting secrets or sensitive personal data in questions.

### Sensitive data, files and browser security
- Sensitive columns are hidden/denied by default using common credential, financial-account and personal-data name patterns. Configure explicit allow/deny lists for the actual organization schema.
- Uploads are size/row/column bounded, XLSX archive expansion and file count are checked, and only CSV/XLSX are accepted.
- Export helpers neutralize spreadsheet formula injection.
- Generated charts are no longer publicly mounted; their route validates ownership, constrains the filename/path, disables caching and applies a restrictive sandbox CSP.
- Responses receive CSP, frame, MIME-sniffing, referrer, permissions and cache headers. HSTS is emitted for HTTPS or when secure cookies are configured.
- Audit logs are restricted to an allowlist of operational metadata and are created with owner-only permissions where the OS supports POSIX file modes. Database audit detail fields are allowlisted to avoid accidentally logging arbitrary sensitive values.
- Runtime files, environment secrets, SQLite databases, checkpoints, logs and generated exports are excluded from the source package through `.gitignore`/package filters.

## Important deployment requirements

1. **Use TLS.** Do not expose the application over plain HTTP on an untrusted network. Terminate HTTPS at a trusted reverse proxy and set `DATAMIND_SECURE_COOKIES=true`.
2. **Use strong individual accounts.** Do not deploy with demo/shared passwords. Use long unique passwords and least-privilege roles.
3. **Separate database credentials.** Configure a read-only PostgreSQL role in `READ_ONLY_DATABASE_URL` and a restricted write role in `WRITE_DATABASE_URL`. Do not use a PostgreSQL superuser for the application. Grant the read role SELECT only on the required tables/views. Grant write privileges only for import/approved write workflows.
4. **Limit data exposure.** Configure `DATAMIND_ALLOWED_TABLES`, `DATAMIND_ALLOWED_COLUMNS`, `DATAMIND_DENIED_TABLES` and `DATAMIND_DENIED_COLUMNS` based on the actual schema. Sensitive-column name heuristics cannot detect every PII field or alias.
5. **Protect token secrets.** Set `IMPORT_TOKEN_SECRET` to a persistent cryptographically random secret of at least 32 random bytes. Keep it outside source control and do not rotate it casually while import previews are pending.
6. **Keep external SQL capabilities closed.** Leave `DATAMIND_ALLOWED_SQL_FUNCTIONS` empty and `DATAMIND_ALLOW_FOREIGN_TABLES=false` unless there is a documented review and approval.
7. **Encrypt and restrict local state.** SQLite chat memory, saved analyses and LangGraph checkpoints contain conversation/application state. Restrict Windows NTFS ACLs, use BitLocker or equivalent full-disk encryption, and encrypt backups. POSIX `chmod` modes do not replace Windows ACLs.
8. **Multi-tenant installations need database isolation.** Application roles and per-user chat ownership do not automatically provide row-level isolation in business tables. Use PostgreSQL Row-Level Security with correctly scoped session identity, separate databases/schemas, or separate credentials per tenant.
9. **Multiple workers need shared infrastructure.** Authentication throttles/sessions are in process memory. Use a shared session/rate-limit store before running multiple workers or replicas; otherwise enforcement can differ by worker.
10. **Control LLM data.** User-entered text and selected schema/conversation context are sent to the configured Gemini/Groq provider when AI analysis is enabled. Review provider terms and data-region requirements. For highly sensitive datasets, use an approved private/local model or disable external AI analysis.
11. **Patch dependencies.** Install from the pinned requirements, run dependency vulnerability scanning (for example `pip-audit` or your organization's scanner), and update vulnerable packages through a tested release process.
12. **Back up securely.** Backups of `.env`, user store, chat history, checkpoints, audit records and exports can contain sensitive information. Apply access control and encryption.

## Validation performed in this environment

- Python bytecode compilation: passed.
- JavaScript syntax checks for `static/app.js`, `static/agent.js`, `static/login.js` and `static/admin-link.js`: passed.
- Focused authentication/security tests: 11 passed, 5 skipped.
- Secret-pattern scan over source files: no obvious Google API key, OpenAI API key or embedded PostgreSQL credential URL detected.
- Full pytest suite: not fully collected in this environment because core optional/runtime packages (including `sqlglot`, `langchain_google_genai` and `langgraph`) are not installed. SQL AST attack tests therefore require rerunning after full dependency installation.
- No live PostgreSQL privilege review, browser penetration test, TLS/proxy test, Gemini/Groq provider test or external penetration test was performed.

## What this does not guarantee

No code audit can guarantee that no one can hack the application or that data can never leak. This release reduces identified risks, but it is not a formal security certification. Before public deployment, run the full test suite, inspect actual database grants and network exposure, verify TLS and secrets, perform authenticated/unauthenticated API tests, and arrange an independent penetration test.
