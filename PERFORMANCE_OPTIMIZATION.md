# DataMind performance improvements

## What changed

- The chat now renders the answer without waiting for the separate recent-chat sidebar refresh.
- Ordinary non-financial read questions bypass financial column profiling entirely.
- Financial profiling is limited to candidate financial tables and directly related status/date tables; its local cache TTL defaults to 300 seconds.
- The extra complex-query planning LLM call is disabled by default because SQL generation already receives the question, intent, schema and execution metadata. It can be enabled with `DATAMIND_ENABLE_LLM_QUERY_PLANNING=true`.
- Schema retrieval uses fast lexical/token/synonym matching first. Sentence-transformer embedding fallback is opt-in with `DATAMIND_SCHEMA_EMBEDDING_FALLBACK=true`.
- Workflow-stage and provider latency are logged without logging prompts, answers or database records.

## Recommended `.env` settings

```env
DATAMIND_ENABLE_LLM_QUERY_PLANNING=false
DATAMIND_SCHEMA_EMBEDDING_FALLBACK=false
DATAMIND_FINANCIAL_PROFILE_TTL_SECONDS=300
```

## How to locate a remaining delay

Start DataMind and ask one simple question, then one financial question. The server log reports durations for `query`, `schema`, `query_plan`, `financial`, `sql`, `database`, `analytics`, `verification`, `visualization`, and `answer`, plus each LLM provider call. The slowest logged stage identifies whether the delay is model latency, schema lookup, database execution or local verification.

## Notes

- The SQL-generation and intent-understanding calls remain because they perform different safety/accuracy responsibilities.
- Independent financial verification remains enabled; it is not disabled as a shortcut.
- Embedding-based schema matching remains available as an explicit fallback.
