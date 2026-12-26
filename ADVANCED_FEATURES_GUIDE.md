# DataMind Advanced Features

The new routes are registered under `/advanced`. They use the existing PostgreSQL connection, schema access policy and login middleware. They do not send result rows to Gemini/Groq.

## Endpoints

| Method | Endpoint | Purpose |
|---|---|---|
| GET | `/advanced/performance` | Reads `pg_stat_statements` when enabled by the PostgreSQL administrator. |
| GET | `/advanced/index-recommendations` | Finds foreign-key columns without a matching leading index. Suggestions are not executed. |
| GET | `/advanced/query-plan?sql=...` | Uses plain `EXPLAIN (FORMAT JSON)` for one permitted SELECT; it does not execute the SELECT. |
| GET | `/advanced/lineage?sql=...` | Lists source tables and referenced columns in a permitted SELECT. |
| GET | `/advanced/anomalies?table=public.sales&date_column=order_date&amount_column=total&period=monthly` | Finds unusual period totals using median absolute deviation. |
| GET | `/advanced/compare?table=public.sales&group_column=region&amount_column=total&top=20` | Compares grouped totals in PostgreSQL. |
| GET | `/advanced/recommendations?table=public.sales&date_column=order_date&amount_column=total&period=monthly` | Produces rule-based observations from period aggregates. |
| GET | `/advanced/alerts/check?table=public.sales&date_column=order_date&amount_column=total&period=monthly` | Checks for on-demand warning conditions. |
| POST | `/advanced/what-if` | Calculates a hypothetical scenario without changing database data. |
| POST | `/advanced/schema/snapshot` | Saves the current allowed schema metadata locally. |
| GET | `/advanced/schema/changes` | Compares the live schema with the saved snapshot. |

## What-if request example

```json
{
  "revenue": 100000,
  "cost_of_goods": 40000,
  "operating_expenses": 25000,
  "revenue_change_pct": 10,
  "cost_change_pct": 5,
  "expense_change_pct": 0
}
```

## Important limitations

- `pg_stat_statements` requires DBA setup: enable it in `shared_preload_libraries`, restart PostgreSQL, then run `CREATE EXTENSION pg_stat_statements` in the database. DataMind does not change PostgreSQL server configuration.
- Index suggestions are heuristic. Review query plans and workload impact before applying them. DataMind never creates indexes automatically.
- Alerts currently run when the endpoint is requested. Scheduled delivery needs a scheduler/notification integration.
- Schema change tracking starts after the first successful `POST /advanced/schema/snapshot`. The snapshot is local to this application instance.
- Forecasting was already present in the project and was not duplicated.
- Existing Plotly visualization, reports, imports/exports, data-quality checks and chat memory were retained.


## Related improvements in the main application

- Saved analytical results are available through `POST /analyses/saved`,
  `GET /analyses/saved`, `GET /analyses/saved/{analysis_id}` and
  `DELETE /analyses/saved/{analysis_id}`. Access is owner-scoped.
- Large result sets use `GET /results/{query_id}/page?page=N`. Only stable
  ordered SELECT statements are paged.
- Financial discovery uses locally profiled values, discount treatment checks,
  transaction/approval status filters, and a bounded independent Python
  verification pass.
- Spreadsheet-imported relationships can be inferred only when naming is
  conventional, the parent key is unique, and there are no child orphans.
- Plotly chart outputs format currency and percentage values consistently in
  axes and hover labels.
