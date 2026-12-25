"""Additional PostgreSQL intelligence endpoints. All analysis stays local.

These helpers deliberately avoid EXPLAIN ANALYZE and never execute user SQL
for the purpose of estimating cost. SQL plans use plain EXPLAIN only.
"""
from __future__ import annotations

import json
import math
import statistics
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import sqlglot
from sqlglot import exp
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import text

from agents.permission_service import PermissionService
from analytics_tools import insights
from database.executor import read_only_engine
from database.schema_discovery import discover_schema, refresh_schema

router = APIRouter(prefix="/advanced", tags=["advanced-intelligence"])
BASE_DIR = Path(__file__).resolve().parent.parent
SNAPSHOT_FILE = BASE_DIR / "output" / ".datamind_schema_snapshot.json"


def _schema():
    return PermissionService().filter_schema(discover_schema())


def _safe_table_column(schema, table_name, column_name):
    target = insights._table(schema, table_name)
    if column_name not in target.c:
        raise ValueError("Unknown or restricted column")
    return target


def _validated_select(sql):
    statements = sqlglot.parse(sql, read="postgres")
    if len(statements) != 1 or statements[0] is None:
        raise ValueError("Provide exactly one SQL statement.")
    tree = statements[0]
    if not isinstance(tree, (exp.Select, exp.Union, exp.Intersect, exp.Except)):
        raise ValueError("Only read-only SELECT statements are supported.")
    forbidden = tuple(getattr(exp, name) for name in
                      ("Insert", "Update", "Delete", "Drop", "Create", "Alter"))
    if any(tree.find(kind) for kind in forbidden):
        raise ValueError("Data-changing SQL is not allowed.")
    into_node = getattr(exp, "Into", None)
    lock_node = getattr(exp, "Lock", None)
    if (into_node and tree.find(into_node)) or (lock_node and tree.find(lock_node)):
        raise ValueError("SELECT INTO and locking queries are not allowed.")
    return tree


def _period_values(schema, table_name, date_column, amount_column, period="monthly"):
    _safe_table_column(schema, table_name, date_column)
    _safe_table_column(schema, table_name, amount_column)
    rows = insights.period_totals(read_only_engine, schema, table_name,
                                  date_column, amount_column, period)
    return [(str(label), float(value)) for label, value in rows]


@router.get("/performance")
def performance_monitor(limit: int = 20):
    """Read pg_stat_statements if the DBA has enabled it; otherwise explain setup."""
    limit = max(1, min(limit, 100))
    try:
        with read_only_engine.connect() as conn:
            rows = conn.execute(text("""
                SELECT queryid, calls, total_exec_time, mean_exec_time,
                       rows, left(query, 1000) AS query
                FROM pg_stat_statements
                WHERE query NOT ILIKE '%pg_stat_statements%'
                ORDER BY total_exec_time DESC
                LIMIT :limit
            """), {"limit": limit}).mappings().all()
        return {"enabled": True, "source": "pg_stat_statements",
                "queries": [dict(row) for row in rows]}
    except Exception:
        return {"enabled": False, "queries": [],
                "message": "pg_stat_statements is not available. A PostgreSQL administrator must enable it in shared_preload_libraries, restart PostgreSQL, and run CREATE EXTENSION pg_stat_statements in the target database."}


@router.get("/index-recommendations")
def index_recommendations():
    """Find foreign-key columns lacking a matching leading index; no DDL is run."""
    schema = _schema()
    recommendations = []
    try:
        with read_only_engine.connect() as conn:
            for table_name, meta in schema.items():
                if meta.get("object_type") not in ("table", "partitioned_table"):
                    continue
                owner, _, short = table_name.rpartition(".")
                existing = conn.execute(text("""
                    SELECT indexdef FROM pg_indexes
                    WHERE schemaname = :schema AND tablename = :table
                """), {"schema": owner or "public", "table": short}).scalars().all()
                normalized = [str(item).casefold() for item in existing]
                for fk in meta.get("foreign_keys", []):
                    cols = fk.get("columns") or []
                    if not cols:
                        continue
                    first = cols[0].casefold()
                    covered = any(
                        f"({first}" in definition or f"({', '.join(c.casefold() for c in cols)}" in definition
                        for definition in normalized
                    )
                    if not covered:
                        recommendations.append({
                            "table": table_name, "columns": cols,
                            "reason": "Foreign-key columns have no detected index with these columns as the leading key.",
                            "suggested_sql": ("CREATE INDEX CONCURRENTLY ON "
                                              + ".".join('"' + part.replace('"', '""') + '"' for part in (owner or "public", short))
                                              + " (" + ", ".join('"' + col.replace('"', '""') + '"' for col in cols) + ");"),
                            "impact": "May improve joins and referenced-row lookups; verify with EXPLAIN and workload measurements.",
                        })
    except Exception as exc:
        raise HTTPException(status_code=503, detail="Could not inspect PostgreSQL indexes.") from exc
    return {"recommendations": recommendations,
            "note": "Recommendations are heuristic. Review identifiers and workload impact before running any suggested DDL."}


@router.get("/anomalies")
def detect_anomalies(table: str, date_column: str, amount_column: str,
                     period: str = "monthly", sensitivity: float = 3.5):
    """Robust median/MAD outlier detection over PostgreSQL period aggregates."""
    if period not in insights.PERIODS:
        raise HTTPException(status_code=422, detail="Unsupported period")
    sensitivity = min(max(float(sensitivity), 1.5), 6.0)
    try:
        values = _period_values(_schema(), table, date_column, amount_column, period)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if len(values) < 6:
        return {"anomalies": [], "periods_analyzed": len(values),
                "message": "At least six periods are required for anomaly detection."}
    numbers = [value for _, value in values]
    median = statistics.median(numbers)
    deviations = [abs(value - median) for value in numbers]
    mad = statistics.median(deviations)
    if mad == 0:
        scale = statistics.pstdev(numbers) or 1.0
        score = lambda value: (value - median) / scale
    else:
        score = lambda value: 0.6745 * (value - median) / mad
    anomalies = [{"period": label, "actual": value, "median": median,
                  "robust_score": round(score(value), 3),
                  "direction": "high" if value > median else "low"}
                 for label, value in values if abs(score(value)) >= sensitivity]
    return {"anomalies": anomalies, "periods_analyzed": len(values),
            "method": "Median absolute deviation (MAD)",
            "note": "Statistical outliers are review candidates, not proof of an error."}


class WhatIfRequest(BaseModel):
    revenue: float = Field(ge=0)
    cost_of_goods: float = Field(default=0, ge=0)
    operating_expenses: float = Field(default=0, ge=0)
    revenue_change_pct: float = Field(default=0, ge=-100, le=1000)
    cost_change_pct: float = Field(default=0, ge=-100, le=1000)
    expense_change_pct: float = Field(default=0, ge=-100, le=1000)


@router.post("/what-if")
def what_if(request: WhatIfRequest):
    """Scenario calculator. Inputs are assumptions; no database data is modified."""
    revenue = request.revenue * (1 + request.revenue_change_pct / 100)
    cogs = request.cost_of_goods * (1 + request.cost_change_pct / 100)
    expenses = request.operating_expenses * (1 + request.expense_change_pct / 100)
    baseline_profit = request.revenue - request.cost_of_goods - request.operating_expenses
    scenario_profit = revenue - cogs - expenses
    return {"baseline": {"revenue": request.revenue, "cost_of_goods": request.cost_of_goods,
                         "operating_expenses": request.operating_expenses,
                         "estimated_profit": baseline_profit},
            "scenario": {"revenue": round(revenue, 2), "cost_of_goods": round(cogs, 2),
                         "operating_expenses": round(expenses, 2),
                         "estimated_profit": round(scenario_profit, 2)},
            "profit_change": round(scenario_profit - baseline_profit, 2),
            "note": "A simplified scenario model based on user-supplied assumptions; it does not model tax, seasonality or secondary effects."}


@router.post("/schema/snapshot")
def save_schema_snapshot():
    """Save schema metadata locally so later calls can report structural changes."""
    schema = _schema()
    payload = {"captured_at": datetime.now(timezone.utc).isoformat(), "schema": schema}
    SNAPSHOT_FILE.parent.mkdir(parents=True, exist_ok=True)
    temporary = SNAPSHOT_FILE.with_suffix(".tmp")
    temporary.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
    temporary.replace(SNAPSHOT_FILE)
    return {"saved": True, "tables": len(schema), "captured_at": payload["captured_at"]}


@router.get("/schema/changes")
def schema_changes(refresh: bool = True):
    current = PermissionService().filter_schema(refresh_schema() if refresh else discover_schema())
    if not SNAPSHOT_FILE.exists():
        return {"has_snapshot": False, "added_tables": [], "removed_tables": [],
                "changed_tables": [], "message": "Save an initial schema snapshot first."}
    try:
        previous = json.loads(SNAPSHOT_FILE.read_text(encoding="utf-8")).get("schema", {})
    except (OSError, ValueError):
        raise HTTPException(status_code=500, detail="The saved schema snapshot could not be read.")
    added = sorted(set(current) - set(previous))
    removed = sorted(set(previous) - set(current))
    changed = []
    for table_name in sorted(set(current) & set(previous)):
        old_cols = {c["name"]: c for c in previous[table_name].get("columns", [])}
        new_cols = {c["name"]: c for c in current[table_name].get("columns", [])}
        added_cols, removed_cols = sorted(set(new_cols) - set(old_cols)), sorted(set(old_cols) - set(new_cols))
        type_changes = [{"column": name, "old_type": old_cols[name].get("type"),
                         "new_type": new_cols[name].get("type")}
                        for name in sorted(set(old_cols) & set(new_cols))
                        if old_cols[name].get("type") != new_cols[name].get("type")]
        if added_cols or removed_cols or type_changes:
            changed.append({"table": table_name, "added_columns": added_cols,
                            "removed_columns": removed_cols, "type_changes": type_changes})
    return {"has_snapshot": True, "added_tables": added, "removed_tables": removed,
            "changed_tables": changed}


@router.get("/query-plan")
def query_plan(sql: str):
    """Return a non-executing EXPLAIN plan for a single permitted SELECT."""
    if len(sql) > 12000:
        raise HTTPException(status_code=422, detail="SQL is too long.")
    try:
        tree = _validated_select(sql)
        safe_sql = tree.sql(dialect="postgres")
        permission = PermissionService().validate_read(safe_sql, _schema())
        if not permission.get("allowed"):
            raise ValueError(permission.get("reason") or "Query is not permitted.")
        with read_only_engine.connect() as conn:
            conn.exec_driver_sql("SET TRANSACTION READ ONLY")
            conn.exec_driver_sql("SET LOCAL statement_timeout = '10s'")
            plan = conn.execute(text("EXPLAIN (FORMAT JSON, COSTS TRUE) " + safe_sql)).scalar()
            conn.rollback()
        if isinstance(plan, str):
            plan = json.loads(plan)
        return {"plan": plan, "note": "Plain EXPLAIN only: the query was planned, not executed. Cost values are estimates."}
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=422, detail=f"Could not explain this query: {exc}") from exc


@router.get("/lineage")
def query_lineage(sql: str):
    """Extract source tables and referenced columns from a read-only SQL statement."""
    try:
        tree = _validated_select(sql)
        permission = PermissionService().validate_read(tree.sql(dialect="postgres"), _schema())
        if not permission.get("allowed"):
            raise ValueError(permission.get("reason") or "Query is not permitted.")
        ctes = {cte.alias_or_name for cte in tree.find_all(exp.CTE)}
        tables = sorted({(f"{t.db}.{t.name}" if t.db else t.name)
                         for t in tree.find_all(exp.Table) if t.name not in ctes})
        columns = sorted({(f"{c.table}.{c.name}" if c.table else c.name)
                          for c in tree.find_all(exp.Column)})
        return {"tables": tables, "columns": columns,
                "note": "Static SQL lineage. Dynamic SQL and indirect view dependencies may not be represented."}
    except Exception as exc:
        raise HTTPException(status_code=422, detail=f"Could not determine query lineage: {exc}") from exc


@router.get("/compare")
def compare_business_segments(table: str, group_column: str, amount_column: str,
                              top: int = 20):
    """Compare grouped business performance using database-side aggregation."""
    try:
        schema = _schema()
        target = _safe_table_column(schema, table, group_column)
        _safe_table_column(schema, table, amount_column)
        from sqlalchemy import func, select
        group = target.c[group_column]
        amount = target.c[amount_column]
        query = (select(group.label("segment"), func.sum(amount).label("total"),
                        func.count().label("records"))
                 .select_from(target).group_by(group)
                 .order_by(func.sum(amount).desc()).limit(max(1, min(top, 100))))
        with read_only_engine.connect() as conn:
            rows = conn.execute(query).mappings().all()
        return {"table": table, "group_column": group_column,
                "amount_column": amount_column,
                "segments": [{"segment": str(row["segment"]),
                              "total": float(row["total"] or 0),
                              "records": int(row["records"])} for row in rows],
                "note": "Totals are calculated in PostgreSQL; only grouped aggregates are returned."}
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.get("/recommendations")
def business_recommendations(table: str, date_column: str, amount_column: str,
                             period: str = "monthly"):
    """Rule-based suggestions derived from period aggregates; no LLM receives records."""
    try:
        values = _period_values(_schema(), table, date_column, amount_column, period)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if len(values) < 2:
        return {"recommendations": [], "message": "At least two periods are required."}
    previous, latest = values[-2][1], values[-1][1]
    delta = latest - previous
    pct = (delta / abs(previous) * 100) if previous else None
    items = []
    if delta < 0:
        items.append({"priority": "review", "finding": f"{period.title()} value declined by {abs(delta):,.2f} compared with the prior period.",
                      "suggestion": "Review product, customer, region and expense breakdowns to locate the largest contributors."})
    elif delta > 0:
        items.append({"priority": "positive", "finding": f"{period.title()} value increased by {delta:,.2f} compared with the prior period.",
                      "suggestion": "Check whether the increase is broad-based or concentrated in a small number of segments."})
    if pct is not None and abs(pct) >= 20:
        items.append({"priority": "attention", "finding": f"The period-over-period change is {pct:+.1f}%.",
                      "suggestion": "Validate the underlying transactions and compare against seasonality before acting."})
    return {"latest_period": values[-1][0], "previous_period": values[-2][0],
            "latest_value": latest, "previous_value": previous,
            "recommendations": items,
            "note": "Rule-based observations from aggregates, not causal conclusions."}


@router.get("/alerts/check")
def check_business_alerts(table: str, date_column: str, amount_column: str,
                          period: str = "monthly"):
    """On-demand alerts from recent aggregate changes; no background scheduler."""
    result = business_recommendations(table, date_column, amount_column, period)
    alerts = []
    for item in result.get("recommendations", []):
        if item["priority"] in ("review", "attention"):
            alerts.append({"severity": "warning", **item})
    return {"alerts": alerts, "checked_at": datetime.now(timezone.utc).isoformat(),
            "note": "This endpoint checks on demand. Scheduled delivery requires a scheduler or notification integration."}
