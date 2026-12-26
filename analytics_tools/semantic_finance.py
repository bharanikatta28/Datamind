"""Schema-semantic financial field discovery and PostgreSQL aggregation SQL.

This module deliberately returns schema metadata and SQL only. It never fetches
or forwards source rows to an LLM. Ambiguous mappings are surfaced for user
confirmation rather than guessed.
"""
from __future__ import annotations

import os
import re
import statistics
from decimal import Decimal, InvalidOperation
from threading import RLock
from typing import Any

import sqlglot
from sqlglot import exp

PERIODS = {"monthly": "month", "quarterly": "quarter", "yearly": "year"}
NUMERIC = re.compile(r"(int|numeric|decimal|float|double|real|money)", re.I)
DATE = re.compile(r"(date|timestamp)", re.I)

# Semantic concepts, not lists of physical database column names.  Actual
# column/table names are tokenized and value-profiled at runtime.
_ROLE_CONCEPTS = {
    "revenue": {"revenue", "sales", "sale", "income", "turnover", "earnings", "billing"},
    "cogs": {"cogs", "cost", "goods", "direct", "product", "inventory", "line"},
    "operating_expenses": {"expense", "expenses", "spend", "spending", "overhead", "opex", "payroll", "rent"},
    "tax": {"tax", "vat", "gst", "duty"},
    "receivables": {"receivable", "receivables", "ar"},
    "payables": {"payable", "payables", "ap"},
    "cash_in": {"cash", "inflow", "receipt", "received"},
    "cash_out": {"cash", "outflow", "payment", "paid"},
}
_INCOMING_CONTEXT = {"sale", "sales", "order", "orders", "invoice", "invoices", "transaction", "transactions", "billing"}
_OUTGOING_CONTEXT = {"purchase", "purchases", "expense", "expenses", "vendor", "vendors", "supplier", "suppliers", "bill", "bills", "payable", "payables", "payroll", "procurement", "disbursement", "disbursements"}
_NON_ADDITIVE = {"id", "count", "quantity", "qty", "units", "unit", "per", "stock", "percent", "pct", "rate", "ratio", "margin", "budget", "target", "forecast", "quota", "year", "month", "day", "age", "number", "num", "code", "reference", "ref", "sequence", "index", "serial"}
ROLES = ("revenue", "cogs", "operating_expenses", "tax", "receivables", "payables", "cash_in", "cash_out", "discount_rate", "discount_amount", "date")


def _norm(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", str(value).casefold()).strip("_")


def _tokens(value: str) -> set[str]:
    raw = str(value)
    # Split camelCase/PascalCase labels before case-folding (for example,
    # SalesData -> sales data) while retaining snake_case and spaced labels.
    raw = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", raw)
    return {token for token in re.findall(r"[a-z0-9]+", raw.casefold()) if token}


def _words(table: str) -> set[str]:
    return _tokens(table.rsplit(".", 1)[-1])


def is_outgoing(table: str) -> bool:
    """Detect money-out relations from semantic table tokens."""
    return bool(_words(table) & _OUTGOING_CONTEXT)


def _link(schema, child, parent):
    """Return a safe, single-column FK path from child to parent."""
    for fk in [*schema[child].get("foreign_keys", []), *schema[child].get("inferred_foreign_keys", [])]:
        if fk.get("references") == parent and len(fk.get("columns", [])) == 1:
            return fk["columns"][0], fk["referred_columns"][0]
    return None


def _candidate(table, column, multiply=None, join=None, **extra):
    label = f"{table}.{column}" + (f" x {multiply[0]}.{multiply[1]}" if multiply else "")
    result = {"table": table, "column": column, "multiply": multiply, "join": join, "label": label}
    result.update(extra)
    return result


def _foreign_key_edges(schema):
    """Yield verified one-column FK edges in both traversal directions."""
    for child, meta in schema.items():
        for fk in [*meta.get("foreign_keys", []), *meta.get("inferred_foreign_keys", [])]:
            parent = fk.get("references")
            cols = fk.get("columns") or []
            ref_cols = fk.get("referred_columns") or []
            if parent not in schema or len(cols) != 1 or len(ref_cols) != 1:
                continue
            # child -> parent
            yield child, parent, f"{_table(child)}.{_quote(cols[0])} = {_table(parent)}.{_quote(ref_cols[0])}"
            # parent -> child
            yield parent, child, f"{_table(parent)}.{_quote(ref_cols[0])} = {_table(child)}.{_quote(cols[0])}"


def _join_path(schema, start, target):
    """Find a shortest FK-validated join path from one relation to another."""
    if start == target:
        return []
    adjacency = {}
    for source, destination, condition in _foreign_key_edges(schema):
        adjacency.setdefault(source, []).append((destination, condition))
    queue = [(start, [])]
    visited = {start}
    solutions = []
    shortest = None
    while queue:
        current, path = queue.pop(0)
        if shortest is not None and len(path) >= shortest:
            continue
        for destination, condition in adjacency.get(current, []):
            if destination in visited:
                continue
            next_path = [*path, (destination, condition)]
            if destination == target:
                shortest = len(next_path) if shortest is None else shortest
                if len(next_path) == shortest:
                    solutions.append(next_path)
                continue
            visited.add(destination)
            queue.append((destination, next_path))
    if not solutions:
        return None
    # Different shortest routes can imply different joins. Refuse to guess.
    signatures = {tuple((table, condition) for table, condition in path) for path in solutions}
    if len(signatures) != 1:
        return None
    return solutions[0]


def _join_path_into(schema, base, target, joins):
    path = _join_path(schema, base, target)
    if path is None:
        return False
    existing = {name for name, _ in joins}
    for table, condition in path:
        if table not in existing:
            joins.append((table, condition))
            existing.add(table)
    return True


def _candidate_source_score(schema, candidate, role):
    """Score a candidate using relational structure, not physical table names."""
    table = (candidate.get("multiply") or (candidate["table"],))[0]
    meta = schema.get(table, {})
    fks = [*meta.get("foreign_keys", []), *meta.get("inferred_foreign_keys", [])]
    score = int(candidate.get("score", 0) or 0)
    score += min(len(fks), 4) * 2
    score += min(len(meta.get("primary_keys", [])), 1) * 2
    columns = meta.get("columns", [])
    id_columns = sum(bool(_tokens(c.get("name", "")) & {"id", "key"}) for c in columns)
    text_columns = sum(bool(re.search(r"(char|text|enum|varchar)", str(c.get("type", "")), re.I)) for c in columns)
    # Normalized transaction lines have keys to dimensions/header tables; a
    # flattened preview typically has many descriptive columns but few/no FKs.
    score += min(id_columns, 5) * 0.25
    if text_columns > id_columns + 3:
        score -= min(2, (text_columns - id_columns - 3) * 0.25)
    if role == "revenue" and is_outgoing(table):
        score -= 3
    # A linked header carrying a customer/client identity is evidence of a
    # customer-facing transaction even when the line table is named purchases.
    for fk in fks:
        parent = fk.get("references")
        if parent in schema:
            parent_tokens = _words(parent)
            parent_cols = set().union(*(_tokens(c.get("name", "")) for c in schema[parent].get("columns", []))) if schema[parent].get("columns") else set()
            if parent_cols & {"customer", "client", "buyer", "account"}:
                score += 2
            if parent_tokens & {"order", "orders", "invoice", "invoices", "transaction", "transactions"}:
                score += 1
    return score


def _customer_facing_outgoing_table(schema, table):
    """Tell customer purchases from supplier/procurement outflows by FK evidence."""
    meta = schema.get(table, {})
    own_columns = set().union(*(_tokens(c.get("name", "")) for c in meta.get("columns", []))) if meta.get("columns") else set()
    if own_columns & {"supplier", "vendor", "procurement", "payable"} and not own_columns & {"customer", "client", "buyer"}:
        return False
    if own_columns & {"customer", "client", "buyer"}:
        return True
    for fk in [*meta.get("foreign_keys", []), *meta.get("inferred_foreign_keys", [])]:
        parent = fk.get("references")
        if parent not in schema:
            continue
        parent_columns = set().union(*(_tokens(c.get("name", "")) for c in schema[parent].get("columns", []))) if schema[parent].get("columns") else set()
        parent_tokens = _words(parent)
        if (parent_columns | parent_tokens) & {"customer", "customers", "client", "clients", "buyer", "buyers"}:
            return True
    # The relationship can be two hops away (line -> order -> customer).
    reachable = _reachable_tables(schema, table)
    for owner in reachable:
        if owner == table:
            continue
        owner_columns = set().union(*(_tokens(c.get("name", "")) for c in schema[owner].get("columns", []))) if schema[owner].get("columns") else set()
        owner_tokens = _words(owner)
        if (owner_columns | owner_tokens) & {"customer", "customers", "client", "clients", "buyer", "buyers"}:
            return True
    return False


def _reachable_tables(schema, start):
    result, queue = {start}, [start]
    adjacency = {}
    for source, destination, _ in _foreign_key_edges(schema):
        adjacency.setdefault(source, []).append(destination)
    while queue:
        current = queue.pop(0)
        for destination in adjacency.get(current, []):
            if destination not in result:
                result.add(destination)
                queue.append(destination)
    return result


def _select_candidate(items, schema, role, confirmed_value=None):
    if confirmed_value:
        matched = [item for item in items if item.get("label") == confirmed_value]
        if len(matched) == 1:
            return matched[0]
    if any(item.get("suggested") for item in items):
        return None
    if len(items) == 1:
        return items[0]
    if not items:
        return None
    ranked = sorted(
        ((_candidate_source_score(schema, item, role), item) for item in items),
        key=lambda entry: entry[0], reverse=True,
    )
    if len(ranked) > 1 and ranked[0][0] - ranked[1][0] >= 2:
        return ranked[0][1]
    return None


def _profile_value(value):
    try:
        number = Decimal(str(value))
        return number if number.is_finite() else None
    except (InvalidOperation, TypeError, ValueError):
        return None


def _classify_column(table: str, column: str, kind: str, profile: dict | None = None):
    """Return (role, score) from semantic tokens and observed numeric values.

    This deliberately avoids physical-column allowlists. A value profile is
    required for automatic selection when actual rows are available.
    """
    if not NUMERIC.search(str(kind)):
        return None, 0
    name_tokens = _tokens(column)
    table_tokens = _words(table)
    all_tokens = name_tokens | table_tokens
    if not name_tokens or name_tokens & _NON_ADDITIVE:
        # Discount rates are handled explicitly below; other ratios/IDs and per-unit
        # measures are not additive money totals. Unit prices/costs are multiplied
        # by quantity later, but must never be summed as if already extended.
        if "discount" not in name_tokens:
            return None, 0
    if "price" in name_tokens and not (name_tokens & {"line", "total", "extended", "amount", "value"}):
        return None, 0
    p = profile or {}
    sample_size = int(p.get("sample_size", 0) or 0)
    non_null = int(p.get("non_null", 0) or 0)
    if sample_size and not non_null:
        return None, 0
    value_bonus = 1 if non_null else 0
    decimal_ratio = float(p.get("fractional_ratio", 0) or 0)
    null_ratio = float(p.get("null_ratio", 0) or 0)
    negative_ratio = float(p.get("negative_ratio", 0) or 0)
    zero_ratio = float(p.get("zero_ratio", 0) or 0)
    # High-null, constant-zero, identifier-like columns are not safe money measures.
    if sample_size and (null_ratio > 0.98 or zero_ratio > 0.98):
        return None, 0
    value_quality_bonus = (1 if sample_size and non_null >= max(3, sample_size * 0.5) else 0)
    has_discount = "discount" in name_tokens or "rebate" in name_tokens or "markdown" in name_tokens
    if has_discount:
        if name_tokens & {"pct", "percent", "percentage", "rate", "ratio"}:
            return "discount_rate", 5 + value_bonus + value_quality_bonus
        if p.get("max") is not None and 0 <= float(p["min"]) and float(p["max"]) <= 1:
            return "discount_rate", 4 + value_bonus + value_quality_bonus
        return "discount_amount", 5 + value_bonus + value_quality_bonus
    if name_tokens & {"tax", "vat", "gst", "duty"}:
        return "tax", 5 + value_bonus
    if name_tokens & {"receivable", "receivables", "ar"}:
        return "receivables", 5 + value_bonus
    if name_tokens & {"payable", "payables", "ap"}:
        return "payables", 5 + value_bonus
    if "cash" in name_tokens and name_tokens & {"in", "inflow", "receipt", "received"}:
        return "cash_in", 5 + value_bonus
    if "cash" in name_tokens and name_tokens & {"out", "outflow", "payment", "paid"}:
        return "cash_out", 5 + value_bonus
    if name_tokens & {"expense", "expenses", "spend", "spending", "overhead", "opex", "rent", "payroll"}:
        return "operating_expenses", 5 + value_bonus
    if table_tokens & {"expense", "expenses", "overheads"} and name_tokens & {"amount", "total", "value", "cost"}:
        return "operating_expenses", 4 + value_bonus
    if table_tokens & _OUTGOING_CONTEXT:
        # A relation named "purchases" may describe customers buying from this
        # business. The caller performs a FK/column check before accepting it;
        # never classify it from its name alone.
        return None, 0
    if name_tokens & {"cogs", "cost"} and (name_tokens & {"goods", "direct", "product", "line", "unit", "inventory"}
                                                  or table_tokens & _INCOMING_CONTEXT):
        return "cogs", 4 + value_bonus + value_quality_bonus + (1 if decimal_ratio > 0 else 0)
    if name_tokens & {"revenue", "sales", "sale", "income", "turnover", "earnings"}:
        return "revenue", 5 + value_bonus + value_quality_bonus
    amount_like = bool(name_tokens & {"amount", "total", "value", "price", "sum"})
    transaction_context = bool(table_tokens & _INCOMING_CONTEXT)
    if amount_like and transaction_context:
        return "revenue", 3 + value_bonus + value_quality_bonus + (1 if decimal_ratio > 0 else 0)
    return None, 0


def _status_filter_for_candidate(schema, candidate, role, profiles):
    """Infer a transaction-finality filter from locally observed status values."""
    base = (candidate.get("multiply") or (candidate["table"],))[0]
    owners = sorted(_reachable_tables(schema, base), key=lambda name: (name != base, name))
    if role in {"revenue", "cogs"}:
        accepted = {"completed", "complete", "settled", "paid", "fulfilled", "closed", "posted"}
        excluded_tokens = {"approval"}
    elif role == "operating_expenses":
        accepted = {"approved", "paid", "settled", "posted"}
        excluded_tokens = set()
    else:
        return None

    candidates = []
    for owner in owners:
        for column in schema.get(owner, {}).get("columns", []):
            name = column.get("name", "")
            tokens = _tokens(name)
            if not (tokens & {"status", "state"}) or tokens & excluded_tokens:
                continue
            observed = profiles.get(owner, {}).get(name, {}).get("distinct_values", [])
            matching = [value for value in observed if _norm(value) in accepted]
            if not matching:
                continue
            score = 2 if "status" in tokens else 1
            if owner == base:
                score += 1
            owner_tokens = _words(owner)
            if role in {"revenue", "cogs"} and (tokens | owner_tokens) & {"order", "orders", "transaction", "transactions", "sales"}:
                score += 2
            if role == "operating_expenses" and ((tokens & {"approval", "expense"}) or
                                                   (owner_tokens & {"expense", "expenses", "spend", "spending"})):
                score += 3
            candidates.append((score, owner, name, matching))
    if not candidates:
        return None
    best_score = max(item[0] for item in candidates)
    best = [item for item in candidates if item[0] == best_score]
    if len(best) != 1:
        return {"ambiguous": [f"{owner}.{column} ({', '.join(values)})" for _, owner, column, values in best]}
    _, owner, column, values = best[0]
    return {"table": owner, "column": column, "values": values, "basis": "observed_status_values"}


def _sql_string_literal(value):
    return "'" + str(value).replace("'", "''") + "'"


def _measure_row_filter_predicate(schema, item, joins):
    """Build safe predicates for value-profiled status filters and add verified FK joins."""
    conditions = []
    base = (item.get("multiply") or (item["table"],))[0]
    for row_filter in item.get("row_filters", []):
        owner = row_filter.get("table")
        column = row_filter.get("column")
        values = row_filter.get("values") or []
        if owner not in schema or not column or not values:
            raise ValueError("A discovered financial status filter is incomplete.")
        if owner != base and owner not in [join[0] for join in joins]:
            if not _join_path_into(schema, base, owner, joins):
                raise ValueError("A discovered status filter has no verified foreign-key path.")
        literals = ", ".join(_sql_string_literal(value) for value in values)
        conditions.append(f"{_table(owner)}.{_quote(column)} IN ({literals})")
    return " AND ".join(f"({condition})" for condition in conditions)


def _configured_revenue(schema):
    """Revenue mapping set by the owner in .env: [schema.]table.column, optionally *quantity_column."""
    value = os.getenv("DATAMIND_REVENUE_COLUMN", "").strip()
    if not value:
        return None
    column_part, _, quantity = (part.strip() for part in value.partition("*"))
    table_part, _, column = column_part.rpartition(".")
    tables = [name for name in schema if name.casefold() == table_part.casefold()] or [
        name for name in schema if name.rsplit(".", 1)[-1].casefold() == table_part.casefold()]
    if len(tables) != 1:
        return None
    numeric = {c["name"].casefold(): c["name"] for c in schema[tables[0]].get("columns", [])
               if NUMERIC.search(str(c.get("type", "")))}
    if column.casefold() not in numeric or (quantity and quantity.casefold() not in numeric):
        return None
    multiply = (tables[0], numeric[quantity.casefold()]) if quantity else None
    return _candidate(tables[0], numeric[column.casefold()], multiply=multiply, score=10)


_NOT_REVENUE = {"salary", "salaries", "wage", "wages", "tax", "vat", "gst", "discount", "refund", "refunds",
                "score", "rating", "weight", "latitude", "longitude", "phone", "zip"}
# Money, but usually not revenue: still offered, after the likelier columns.
_UNLIKELY_REVENUE = {"cost", "cogs", "expense", "expenses", "budget", "payroll", "payable", "payables",
                     "balance", "profit"}


def _suggestion_note(candidates):
    if not any(item.get("suggested") for item in candidates):
        return ""
    return (". These are guesses, likeliest first. Pick the one that records sales money; "
            "profit and cost columns are not revenue.")


def _suggest_revenue(schema, profiles):
    """Likely revenue columns judged from locally sampled rows. Always needs the user's confirmation."""
    ranked = []
    for table, meta in schema.items():
        if is_outgoing(table) or _words(table) & _NOT_REVENUE:
            continue
        samples = profiles.get(table, {})
        columns = meta.get("columns", [])
        dated = any(DATE.search(str(c.get("type", ""))) for c in columns)
        quantities = [c["name"] for c in columns if _tokens(c["name"]) & {"quantity", "qty", "units"}]
        for column in columns:
            name = column["name"]
            tokens, p = _tokens(name), samples.get(name, {})
            if (not NUMERIC.search(str(column.get("type", ""))) or tokens & (_NON_ADDITIVE | _NOT_REVENUE)
                    or not p.get("non_null") or p.get("distinct", 0) < 2
                    or p.get("negative_ratio", 0) > 0.5 or p.get("zero_ratio", 0) > 0.9):
                continue
            multiply = None
            if "price" in tokens and not tokens & {"total", "amount", "line"} and quantities:
                multiply = (table, quantities[0])
            score = (3 * dated + bool(meta.get("foreign_keys")) + bool(p.get("fractional_ratio"))
                     + (p.get("distinct_ratio", 0) > 0.5)
                     + 3 * bool(tokens & {"total", "amount", "net", "value"})
                     - 10 * bool(tokens & _UNLIKELY_REVENUE))
            ranked.append((score, _candidate(table, name, multiply=multiply, score=3, suggested=True)))
    ranked.sort(key=lambda entry: entry[0], reverse=True)
    return [candidate for _, candidate in ranked[:5]]


def _revenue_setup_hint(schema):
    columns = [f"{table}.{c['name']}" for table, meta in schema.items()
               for c in meta.get("columns", [])
               if NUMERIC.search(str(c.get("type", ""))) and not _tokens(c["name"]) & {"id"}]
    if not columns:
        return " The connected tables have no numeric columns."
    return (" If one of these is revenue, set DATAMIND_REVENUE_COLUMN=table.column in .env "
            "and restart: " + ", ".join(columns[:25]) + ".")


def discover_financial_fields(
    schema: dict[str, dict[str, Any]],
    confirmed: dict | None = None,
    value_profiles: dict | None = None,
) -> dict[str, Any]:
    """Discover financial mappings from schema semantics and sampled values.

    No table receives a special preference. Multiple plausible sources require
    confirmation, which prevents duplicate reporting/line-item tables from
    being added together or silently choosing an arbitrary source.
    """
    profiles = value_profiles or {}
    found: dict[str, list] = {role: [] for role in ROLES}
    for table, meta in schema.items():
        for column in meta.get("columns", []):
            name, kind = column.get("name", ""), column.get("type", "")
            if DATE.search(str(kind)):
                found["date"].append(_candidate(table, name))
                continue
            profile = profiles.get(table, {}).get(name, {})
            role, score = _classify_column(table, name, kind, profile)
            # Some imports call customer orders "purchases". Do not reject those
            # automatically: accept a line/transaction amount only when actual
            # relational evidence connects it to a customer/client/buyer. Supplier
            # purchasing and procurement remain money-out, not revenue.
            if role is None and is_outgoing(table) and NUMERIC.search(str(kind)):
                amount_like = bool(_tokens(name) & {"amount", "total", "value", "price", "sum"})
                line_like = bool(_tokens(name) & {"line", "extended", "invoice", "order", "sales", "revenue"})
                has_product_quantity = (
                    any(_tokens(c.get("name", "")) & {"product", "sku", "item"} for c in meta.get("columns", []))
                    and any(_tokens(c.get("name", "")) & {"quantity", "qty", "units"} for c in meta.get("columns", []))
                )
                profiled_values = [v for v in (profile.get("values") or []) if v is not None]
                values_valid = not profile or not profile.get("sample_size") or bool(profiled_values)
                customer_facing = _customer_facing_outgoing_table(schema, table)
                table_context = _words(table)
                customer_order_header = bool(table_context & {"order", "orders", "purchase", "purchases", "invoice", "invoices", "transaction", "transactions", "sale", "sales"})
                # Customer-linked purchase/order headers can represent money coming
                # INTO the business. Supplier/procurement purchases remain excluded.
                if customer_facing and values_valid:
                    if amount_like and customer_order_header:
                        role, score = "revenue", 5 + (1 if profiled_values else 0)
                    elif has_product_quantity and line_like:
                        role, score = "revenue", 4 + (1 if profiled_values else 0)
                    elif has_product_quantity and (_tokens(name) & {"cost", "cogs"}) and _tokens(name) & {"line", "unit", "product", "direct"}:
                        role, score = "cogs", 4 + (1 if profiled_values else 0)
            if role:
                found[role].append(_candidate(
                    table, name, score=score,
                    value_profile={k: v for k, v in profile.items() if k != "values"},
                ))

    # Unit prices/costs are measures only when a transaction quantity is
    # available on the same row or through a discovered FK relationship.
    for table, meta in schema.items():
        table_tokens = _words(table)
        if not (table_tokens & _INCOMING_CONTEXT) or is_outgoing(table):
            continue
        numeric_columns = [c for c in meta.get("columns", []) if NUMERIC.search(str(c.get("type", "")))]
        quantities = [c["name"] for c in numeric_columns if _tokens(c["name"]) & {"quantity", "qty", "units"}]
        prices = [c["name"] for c in numeric_columns if _tokens(c["name"]) & {"price"}]
        costs = [c["name"] for c in numeric_columns if _tokens(c["name"]) & {"cost"}]
        if quantities:
            if not found["revenue"] or not any(c["table"] == table for c in found["revenue"]):
                for quantity in quantities:
                    for price in prices:
                        found["revenue"].append(_candidate(table, price, multiply=(table, quantity), score=3))
            if not any(c["table"] == table for c in found["cogs"]):
                for quantity in quantities:
                    for cost in costs:
                        found["cogs"].append(_candidate(table, cost, multiply=(table, quantity), score=3))

    # Unit cost often lives on the product table while quantity is on the
    # order line: COGS = linked unit cost x quantity (FK verified).
    if not found["cogs"]:
        for base, meta in schema.items():
            if is_outgoing(base):
                continue
            quantities = [c["name"] for c in meta.get("columns", [])
                          if NUMERIC.search(str(c.get("type", "")))
                          and _tokens(c["name"]) & {"quantity", "qty", "units"}]
            if len(quantities) != 1 or not any(c["table"] == base or (c.get("multiply") or (None,))[0] == base
                                               for c in found["revenue"]):
                continue
            for parent, parent_meta in schema.items():
                link = _link(schema, base, parent) if parent != base else None
                if not link:
                    continue
                for column in parent_meta.get("columns", []):
                    tokens = _tokens(column["name"])
                    if (NUMERIC.search(str(column.get("type", ""))) and "cost" in tokens
                            and not tokens & {"total", "shipping", "freight", "delivery"}):
                        found["cogs"].append(_candidate(
                            parent, column["name"], multiply=(base, quantities[0]),
                            join=(base, link[0], parent, link[1]), score=3))

    configured = _configured_revenue(schema)
    if configured:
        found["revenue"] = [configured]
    elif not found["revenue"]:
        found["revenue"] = _suggest_revenue(schema, profiles)

    # Determine whether a discount is already reflected in the revenue amount.
    # The comparison is performed on aligned local samples, never sent to an LLM.
    for candidate in found["revenue"]:
        base = (candidate.get("multiply") or (candidate["table"],))[0]
        base_profile = profiles.get(base, {})
        table_profile = profiles.get(candidate["table"], {})
        candidate_values = table_profile.get(candidate["column"], {}).get("values", [])
        if candidate.get("multiply"):
            qty_values = base_profile.get(candidate["multiply"][1], {}).get("values", [])
            price_values = base_profile.get(candidate["column"], {}).get("values", [])
            if len(qty_values) == len(price_values):
                candidate_values = [
                    (p * q if p is not None and q is not None else None)
                    for p, q in zip(price_values, qty_values)
                ]
        discount_candidates = []
        for discount_table, dprofiles in profiles.items():
            if discount_table != base and discount_table != candidate["table"]:
                continue
            for discount_column, dprofile in dprofiles.items():
                dwords = _tokens(discount_column)
                if "discount" in dwords or "rebate" in dwords or "markdown" in dwords:
                    discount_candidates.append((discount_table, discount_column, dprofile))
        for discount_table, discount_column, dprofile in discount_candidates:
            discount_values = dprofile.get("values", [])
            if len(candidate_values) != len(discount_values) or not candidate_values:
                continue
            is_rate = bool(_tokens(discount_column) & {"pct", "percent", "percentage", "rate", "ratio"})
            if not is_rate:
                vals = [v for v in discount_values if v is not None]
                is_rate = bool(vals) and min(vals) >= 0 and max(vals) <= 1
            else:
                vals = [v for v in discount_values if v is not None]
            nonzero_rates = [v for v in vals if v != 0]
            mixed_rate_units = is_rate and any(v > 1 for v in nonzero_rates) and any(v <= 1 for v in nonzero_rates)
            if mixed_rate_units:
                candidate["discount_treatment"] = "unverified"
                candidate["discount_column"] = f"{discount_table}.{discount_column}"
                candidate["discount_issue"] = "Discount-rate values mix fractional and percentage units."
                continue
            if candidate.get("multiply"):
                gross_values = candidate_values
            else:
                gross_values = []
                if not candidate.get("join"):
                    quantity_columns = [n for n in base_profile if _tokens(n) & {"quantity", "qty", "units"}]
                    price_columns = [n for n in base_profile if _tokens(n) & {"price"}]
                    if quantity_columns and price_columns:
                        qv = base_profile[quantity_columns[0]].get("values", [])
                        pv = base_profile[price_columns[0]].get("values", [])
                        gross_values = [p * q if p is not None and q is not None else None for p, q in zip(pv, qv)]
            if not gross_values or len(gross_values) != len(discount_values):
                continue
            comparable = []
            for actual, gross, discount in zip(candidate_values, gross_values, discount_values):
                if actual is None or gross is None or discount is None:
                    continue
                rate = None
                if is_rate:
                    if discount > 1:
                        rate = discount / Decimal(100)
                    else:
                        rate = discount
                    expected_net = gross * (Decimal(1) - rate)
                else:
                    expected_net = gross - discount
                comparable.append((abs(actual - gross), abs(actual - expected_net), abs(gross)))
            if len(comparable) >= 3:
                gross_matches = sum(a <= max(Decimal("0.02"), scale * Decimal("0.0001")) for a, _, scale in comparable)
                net_matches = sum(b <= max(Decimal("0.02"), scale * Decimal("0.0001")) for _, b, scale in comparable)
                gross_match = Decimal(gross_matches) / Decimal(len(comparable))
                net_match = Decimal(net_matches) / Decimal(len(comparable))
                if net_match >= Decimal("0.8"):
                    candidate["discount_treatment"] = "already_included"
                    candidate["discount_column"] = f"{discount_table}.{discount_column}"
                    break
                if gross_match >= Decimal("0.8"):
                    candidate["discount_treatment"] = "deduct"
                    candidate["discount_adjustment"] = {
                        "table": discount_table, "column": discount_column,
                        "kind": "rate" if is_rate else "amount",
                        "divisor": 100 if is_rate and any(v is not None and v > 1 for v in discount_values) else 1,
                    }
                    break
            candidate["discount_treatment"] = "unverified"
            candidate["discount_column"] = f"{discount_table}.{discount_column}"
            # The values alone cannot settle it, so keep what is needed to
            # deduct the discount if the user says it is not yet deducted.
            candidate["discount_adjustment_candidate"] = {
                "table": discount_table, "column": discount_column,
                "kind": "rate" if is_rate else "amount",
                "divisor": 100 if is_rate and any(v > 1 for v in vals) else 1,
            }
        # When data profiling could not establish whether the stored revenue
        # is gross or net, preserve the candidate for an explicit user choice.
        if not candidate.get("discount_treatment"):
            for owner in dict.fromkeys((base, candidate["table"])):
                discount_columns = [c.get("name") for c in schema.get(owner, {}).get("columns", [])
                                    if _tokens(c.get("name", "")) & {"discount", "rebate", "markdown"}]
                if discount_columns:
                    discount_column = discount_columns[0]
                    dprofile = profiles.get(owner, {}).get(discount_column, {})
                    vals = [v for v in dprofile.get("values", []) if v is not None]
                    is_rate = bool(_tokens(discount_column) & {"pct", "percent", "percentage", "rate", "ratio"})
                    if not is_rate and vals:
                        is_rate = min(vals) >= 0 and max(vals) <= 1
                    candidate["discount_treatment"] = "unverified"
                    candidate["discount_column"] = f"{owner}.{discount_column}"
                    candidate["discount_adjustment_candidate"] = {
                        "table": owner, "column": discount_column,
                        "kind": "rate" if is_rate else "amount",
                        "divisor": 100 if is_rate and any(v is not None and v > 1 for v in vals) else 1,
                    }
                    break

    for role in ("revenue", "cogs", "operating_expenses"):
        for candidate in found[role]:
            status_filter = _status_filter_for_candidate(schema, candidate, role, profiles)
            if status_filter and status_filter.get("ambiguous"):
                candidate["status_filter_ambiguous"] = status_filter["ambiguous"]
            elif status_filter:
                candidate["row_filters"] = [status_filter]

    result = {}
    for role, items in found.items():
        chosen = (confirmed or {}).get(role)
        selected = _select_candidate(items, schema, role, chosen)
        result[role] = {
            "selected": selected,
            "needs_confirmation": bool(items) and not selected,
            "candidates": items,
        }
    return result

def _financial_filter_notes(measures):
    notes = {}
    for role, item in measures.items():
        filters = item.get("row_filters") or []
        if filters:
            notes[role] = [
                {"table": rule["table"], "column": rule["column"], "values": list(rule["values"])}
                for rule in filters
            ]
    return notes


def _financial_filter_explanation(measures):
    pieces = []
    for role, filters in _financial_filter_notes(measures).items():
        for rule in filters:
            values = ", ".join(map(str, rule["values"]))
            pieces.append(f"{role} rows filtered by {rule['table']}.{rule['column']} in ({values})")
    return "; ".join(pieces)


def financial_metric_gaps(fields: dict[str, Any]) -> dict[str, list[str]]:
    """Return explicit prerequisites for each requested financial metric."""
    have = {k for k, v in fields.items() if v.get("selected")}
    return {
        "revenue": [] if "revenue" in have else ["revenue amount or unit price × quantity"],
        "cogs": [] if "cogs" in have else ["cost-of-goods amount or unit cost × quantity"],
        "gross_profit": [x for x in ("revenue", "cogs") if x not in have],
        "gross_margin": [x for x in ("revenue", "cogs") if x not in have],
        "operating_expenses": [] if "operating_expenses" in have else ["operating-expense amount"],
        "net_profit": [x for x in ("revenue", "cogs", "operating_expenses") if x not in have],
        "net_margin": [x for x in ("revenue", "cogs", "operating_expenses") if x not in have],
        "tax": [] if "tax" in have else ["tax amount"],
        "receivables": [] if "receivables" in have else ["accounts-receivable balance or transactions"],
        "payables": [] if "payables" in have else ["accounts-payable balance or transactions"],
        "cash_flow": [x for x in ("cash_in", "cash_out") if x not in have],
    }


def _quote(identifier: str) -> str:
    if not isinstance(identifier, str) or not identifier or "\x00" in identifier:
        raise ValueError("Invalid SQL identifier")
    return '"' + identifier.replace('"', '""') + '"'


def _table(name: str) -> str:
    return ".".join(map(_quote, name.split(".", 1)))


_VALUE_PROFILE_CACHE = {"key": None, "expires_at": 0.0, "profiles": {}}
_VALUE_PROFILE_LOCK = RLock()


def profile_financial_values(schema: dict, engine, sample_size: int = 250, force_refresh: bool = False) -> dict:
    """Profile actual numeric values locally using one bounded read per relation.

    Only aggregate statistics and aligned in-process samples are returned to
    the finance planner. No cell/row values are passed to an external model.
    The sample is bounded and schema-keyed for short-lived reuse.
    """
    import time
    from sqlalchemy import text

    sample_size = max(25, min(int(sample_size), 1000))
    schema_key = tuple((name, tuple((c.get("name"), c.get("type")) for c in meta.get("columns", [])))
                       for name, meta in sorted(schema.items()))
    cache_key = (schema_key, sample_size, engine.url.render_as_string(hide_password=True))
    now = time.monotonic()
    try:
        cache_ttl = max(30, min(int(os.getenv("DATAMIND_FINANCIAL_PROFILE_TTL_SECONDS", "300")), 3600))
    except ValueError:
        cache_ttl = 300
    with _VALUE_PROFILE_LOCK:
        if not force_refresh and _VALUE_PROFILE_CACHE["key"] == cache_key and now < _VALUE_PROFILE_CACHE["expires_at"]:
            return _VALUE_PROFILE_CACHE["profiles"]

        profiles = {}
        for table, meta in schema.items():
            numeric_columns = [c.get("name") for c in meta.get("columns", [])
                               if c.get("name") and NUMERIC.search(str(c.get("type", "")))]
            status_columns = [c.get("name") for c in meta.get("columns", [])
                              if c.get("name") and re.search(r"(char|text|enum|varchar|string)", str(c.get("type", "")), re.I)
                              and (_tokens(c.get("name", "")) & {"status", "state"})]
            columns = list(dict.fromkeys(numeric_columns + status_columns))
            if not columns:
                continue
            target = _table(table)
            select = ", ".join(_quote(name) for name in columns)
            statement = text(f"SELECT {select} FROM {target} LIMIT :sample_size")
            try:
                observed_status_values = {column: [] for column in status_columns}
                with engine.connect() as connection:
                    if connection.dialect.name == "postgresql":
                        connection.exec_driver_sql("SET TRANSACTION READ ONLY")
                        connection.exec_driver_sql("SET LOCAL statement_timeout = '8s'")
                    rows = connection.execute(statement, {"sample_size": sample_size}).fetchall()
                    # Status discovery must not depend on the first N business rows:
                    # a rare but valid state (for example, Completed) may occur after
                    # the bounded numeric sample. Reuse this connection for one
                    # additional bounded distinct-value query per relation.
                    if status_columns:
                        status_queries = []
                        status_params = {}
                        for status_index, status_column in enumerate(status_columns):
                            bind_name = f"status_field_{status_index}"
                            quoted = _quote(status_column)
                            status_queries.append(
                                f"SELECT :{bind_name} AS field, CAST(status_values AS TEXT) AS value "
                                f"FROM (SELECT DISTINCT {quoted} AS status_values FROM {target} "
                                f"WHERE {quoted} IS NOT NULL LIMIT 100) AS status_profile_{status_index}"
                            )
                            status_params[bind_name] = status_column
                        status_sql = " UNION ALL ".join(status_queries)
                        status_rows = connection.execute(
                            text(status_sql), status_params
                        ).mappings().all()
                        for status_row in status_rows:
                            value = str(status_row["value"]).strip()
                            if value:
                                observed_status_values[status_row["field"]].append(value)

                table_profiles = {}
                for index, column in enumerate(columns):
                    if column in status_columns:
                        values = [str(row[index]).strip() for row in rows if row[index] is not None and str(row[index]).strip()]
                        distinct = observed_status_values.get(column) or list(dict.fromkeys(values))
                        table_profiles[column] = {
                            "sample_size": len(rows), "distinct_values": distinct,
                            "values": values, "is_status_profile": True,
                            "distinct_values_complete": bool(observed_status_values.get(column)),
                        }
                        continue
                    values = [_profile_value(row[index]) for row in rows]
                    valid = [value for value in values if value is not None]
                    if not valid:
                        table_profiles[column] = {
                            "sample_size": len(rows), "non_null": 0,
                            "null_ratio": 1.0 if rows else 0.0,
                            "min": None, "max": None, "mean": None,
                            "distinct": 0, "fractional_ratio": 0.0, "negative_ratio": 0.0,
                            "zero_ratio": 0.0, "distinct_ratio": 0.0, "values": values,
                        }
                        continue
                    fractional = sum(value != value.to_integral_value() for value in valid)
                    table_profiles[column] = {
                        "sample_size": len(rows),
                        "non_null": len(valid),
                        "null_ratio": round((len(values) - len(valid)) / max(1, len(values)), 4),
                        "min": float(min(valid)),
                        "max": float(max(valid)),
                        "mean": float(sum(valid, Decimal(0)) / Decimal(len(valid))),
                        "distinct": len(set(valid)),
                        "fractional_ratio": round(fractional / len(valid), 4),
                        "negative_ratio": round(sum(value < 0 for value in valid) / len(valid), 4),
                        "zero_ratio": round(sum(value == 0 for value in valid) / len(valid), 4),
                        "distinct_ratio": round(len(set(valid)) / len(valid), 4),
                        "values": values,
                    }
                profiles[table] = table_profiles
            except Exception:
                # Keep discovery available if one view/table cannot be sampled.
                profiles[table] = {}
        _VALUE_PROFILE_CACHE.update({"key": cache_key, "expires_at": now + cache_ttl, "profiles": profiles})
        return profiles


def _measure_expression(schema, item):
    """Return a row-level money expression and NULL predicate."""
    table, column = item["table"], item["column"]
    base = item["multiply"][0] if item.get("multiply") else table
    value = f"{_table(table)}.{_quote(column)}"
    if item.get("multiply"):
        value += f" * {_table(base)}.{_quote(item['multiply'][1])}"
    null_terms = [f"{_table(table)}.{_quote(column)} IS NULL"]
    if item.get("multiply"):
        null_terms.append(f"{_table(base)}.{_quote(item['multiply'][1])} IS NULL")
    adjustment = item.get("discount_adjustment")
    if adjustment:
        discount_table = adjustment.get("table")
        discount_column = adjustment.get("column")
        discount = f"{_table(discount_table)}.{_quote(discount_column)}"
        if discount_table not in {table, base}:
            raise ValueError("Discount adjustment must belong to the revenue row source.")
        null_terms.append(f"{discount} IS NULL")
        if adjustment.get("kind") == "rate":
            divisor = int(adjustment.get("divisor", 1) or 1)
            value = f"({value}) * (1 - ({discount}) / {divisor}.0)"
        elif adjustment.get("kind") == "amount":
            value = f"({value}) - ({discount})"
        else:
            raise ValueError("Unknown discount adjustment type.")
    return value, " OR ".join(null_terms)


def _date_column(schema, table):
    """Find a date column from type and contextual tokens, not fixed column names."""
    dates = [c["name"] for c in schema[table].get("columns", []) if DATE.search(c.get("type", ""))]
    if len(dates) == 1:
        return dates[0]
    if not dates:
        return None
    table_tokens = _words(table)
    scored = []
    for name in dates:
        tokens = _tokens(name)
        score = 0
        if "date" in tokens or "timestamp" in tokens or "time" in tokens:
            score += 2
        score += 3 * len((tokens - {"date", "time", "timestamp", "created", "updated", "at"}) & table_tokens)
        if tokens & {"occurred", "posted", "effective", "transacted", "recorded", "paid"}:
            score += 1
        scored.append((score, name))
    top_score = max(score for score, _ in scored)
    top = [name for score, name in scored if score == top_score]
    return top[0] if top_score > 0 and len(top) == 1 else None


def _looks_like_currency_column(name: str) -> bool:
    """Recognize currency metadata from semantic tokens, not a name allowlist."""
    tokens = _tokens(name)
    return "currency" in tokens or ("iso" in tokens and "code" in tokens and "currency" in tokens)


def _measure_currency(schema, item):
    """Return the transaction currency column for one financial measure, if present."""
    base = item["multiply"][0] if item.get("multiply") else item["table"]
    owners = [base, item["table"]]
    if item.get("join"):
        owners.append(item["join"][2])
    for owner in dict.fromkeys(owners):
        meta = schema.get(owner, {})
        candidates = [
            column["name"] for column in meta.get("columns", [])
            if _looks_like_currency_column(column.get("name", ""))
            and any(kind in str(column.get("type", "")).upper()
                    for kind in ("CHAR", "TEXT", "ENUM", "VARCHAR"))
        ]
        if len(candidates) > 1:
            raise ValueError(
                f"More than one currency column exists in {owner}; the financial currency is ambiguous."
            )
        if candidates:
            return owner, candidates[0]
    return None


def _currency_map(schema, measures):
    found = {role: _measure_currency(schema, item) for role, item in measures.items()}
    if any(found.values()) and not all(found.values()):
        missing = [role for role, value in found.items() if value is None]
        raise ValueError(
            "Currency information is present for only some financial measures. "
            "I cannot safely combine different or unknown currencies. Missing currency mapping for: "
            + ", ".join(missing) + "."
        )
    return found


def _date_source(schema, item, joins):
    base = item["multiply"][0] if item.get("multiply") else item["table"]
    date = _date_column(schema, base)
    if date:
        return base, date
    candidates = []
    for owner in _reachable_tables(schema, base) - {base}:
        owner_date = _date_column(schema, owner)
        path = _join_path(schema, base, owner)
        if owner_date and path:
            tokens = _words(owner)
            score = (2 if tokens & {"order", "orders", "invoice", "invoices", "sales", "transaction", "transactions"} else 0) - len(path)
            candidates.append((score, owner, owner_date))
    if not candidates:
        return None, None
    best_score = max(item[0] for item in candidates)
    best = [item for item in candidates if item[0] == best_score]
    if len(best) != 1:
        return None, None
    _, owner, owner_date = best[0]
    if not _join_path_into(schema, base, owner, joins):
        return None, None
    return owner, owner_date


def _date_predicate(schema, item, date_range, joins):
    if not date_range:
        return ""
    owner, date = _date_source(schema, item, joins)
    if not date:
        raise ValueError("A date filter was carried forward, but no unambiguous date column exists for this financial measure.")
    start = str(date_range.get("start") or "")
    end = str(date_range.get("end") or "")
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", start) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", end):
        raise ValueError("The requested date range is invalid. Use ISO dates.")
    # ISO date literals are validated above; untyped literals are portable to
    # PostgreSQL and SQLite and are cast by the date column's comparison type.
    return (f"{_table(owner)}.{_quote(date)} >= '{start}' AND "
            f"{_table(owner)}.{_quote(date)} < '{end}'")


def measure_sql(schema, item, period=None, currency_info=None, date_range=None) -> str:
    """Aggregate one financial measure without converting missing inputs to zero.

    If the source exposes a currency column, return a separate aggregate for
    each currency. If any input value inside an aggregate group is NULL, the
    measure is marked NULL instead of silently summing only the populated rows.
    """
    table, column = item["table"], item["column"]
    base = item["multiply"][0] if item.get("multiply") else table
    joins = []
    value, null_condition = _measure_expression(schema, item)
    if item.get("join"):
        child, child_col, parent, parent_col = item["join"]
        joins.append((parent, f"{_table(child)}.{_quote(child_col)} = {_table(parent)}.{_quote(parent_col)}"))

    row_filter_predicate = _measure_row_filter_predicate(schema, item, joins)
    select_parts, group_positions = [], []
    if period:
        owner, date = _date_source(schema, item, joins)
        if not date:
            raise ValueError(f"I can't tell which date column to use for {base}.")
        select_parts.append(f"date_trunc('{PERIODS[period]}', {_table(owner)}.{_quote(date)}) AS period_start")
        group_positions.append("1")

    currency_expression = None
    if currency_info:
        currency_table, currency_column = currency_info
        currency_expression = f"{_table(currency_table)}.{_quote(currency_column)}"
        select_parts.append(f"{currency_expression} AS currency_code")
        group_positions.append(str(len(group_positions) + 1))

    missing_condition = f"({null_condition})"
    if currency_expression:
        missing_condition = f"({missing_condition} OR {currency_expression} IS NULL)"
    invalid_rows = f"COUNT(*) FILTER (WHERE {missing_condition})"
    select_parts.extend([
        f"CASE WHEN {invalid_rows} = 0 THEN SUM({value}) ELSE NULL::numeric END AS v",
        f"CASE WHEN {invalid_rows} = 0 THEN AVG({value}) ELSE NULL::numeric END AS avg_v",
        f"CASE WHEN {invalid_rows} = 0 THEN MIN({value}) ELSE NULL::numeric END AS min_v",
        f"CASE WHEN {invalid_rows} = 0 THEN MAX({value}) ELSE NULL::numeric END AS max_v",
        f"COUNT(*) FILTER (WHERE NOT ({missing_condition})) AS source_rows",
    ])

    date_predicate = _date_predicate(schema, item, date_range, joins)
    # A date or status join can be added while building predicates, so append all joins here.
    sql = f"SELECT {', '.join(select_parts)} FROM {_table(base)}"
    sql += "".join(f" LEFT JOIN {_table(name)} ON {condition}" for name, condition in joins)
    predicates = [predicate for predicate in (row_filter_predicate, date_predicate) if predicate]
    if predicates:
        sql += " WHERE " + " AND ".join(f"({predicate})" for predicate in predicates)
    if group_positions:
        sql += " GROUP BY " + ", ".join(group_positions)
    return sql


def build_financial_sql(schema, measures: dict, metric: str, period=None, date_range=None) -> str:
    """Build accurate, currency-aware aggregates from independent measures."""
    currencies = _currency_map(schema, measures)
    ctes = ", ".join(
        f"{role} AS ({measure_sql(schema, item, period, currencies[role], date_range)})"
        for role, item in measures.items()
    )
    keys = (["period_start"] if period else []) + (["currency_code"] if any(currencies.values()) else [])
    if keys:
        ctes += f", p AS (SELECT DISTINCT {', '.join(keys)} FROM (" + " UNION ALL ".join(
            f"SELECT {', '.join(keys)} FROM {role}" for role in measures
        ) + ") AS financial_keys)"
        from_sql = "p" + "".join(
            f" LEFT JOIN {role} USING ({', '.join(keys)})" for role in measures
        )
    else:
        from_sql = " CROSS JOIN ".join(measures)

    value = {role: f"{role}.v" for role in measures}
    columns = ([f"p.{key}" for key in keys]) + [f"{value[role]} AS {role}" for role in measures]
    for role in measures:
        columns.extend([
            f"{role}.avg_v AS average_{role}",
            f"{role}.min_v AS minimum_{role}",
            f"{role}.max_v AS maximum_{role}",
            f"{role}.source_rows AS {role}_source_rows",
        ])
    if metric == "total_expenses":
        if {"cogs", "operating_expenses"}.issubset(measures):
            columns.append(f"({value['cogs']} + {value['operating_expenses']}) AS total_expenses")
        else:
            columns.append("NULL::numeric AS total_expenses")
    if metric in ("gross_profit", "gross_margin", "net_profit", "net_margin"):
        required = ("revenue", "cogs", "operating_expenses") if metric in ("net_profit", "net_margin") else ("revenue", "cogs")
        profit = " - ".join(value[r] for r in required if r in measures)
        if not all(role in measures for role in required):
            profit = "NULL::numeric"
        columns.append(f"{profit} AS {'net_profit' if metric == 'net_profit' else 'gross_profit'}")
        if metric == "gross_margin":
            columns.append(f"100.0 * ({profit}) / NULLIF({value.get('revenue', 'NULL::numeric')}, 0) AS gross_margin_pct")
        elif metric == "net_margin":
            columns.append(f"100.0 * ({profit}) / NULLIF({value.get('revenue', 'NULL::numeric')}, 0) AS net_margin_pct")
    if period:
        if "revenue" in measures:
            partition = "PARTITION BY p.currency_code " if any(currencies.values()) else ""
            previous_revenue = f"LAG(revenue.v) OVER ({partition}ORDER BY p.period_start)"
            columns.append(
                f"100.0 * (revenue.v - {previous_revenue}) / NULLIF({previous_revenue}, 0) AS revenue_growth_pct"
            )
        order = "p.period_start" if "period_start" in keys else "1"
        return f"WITH {ctes} SELECT {', '.join(columns)} FROM {from_sql} ORDER BY {order}"
    return f"WITH {ctes} SELECT {', '.join(columns)} FROM {from_sql}"


def build_financial_overview_sql(schema: dict, measures: dict[str, dict], date_range=None) -> str:
    """Build an overview while preserving NULLs, row completeness and currency."""
    if not measures:
        raise ValueError("No financial measures could be identified in the schema.")
    currencies = _currency_map(schema, measures)
    ctes = [
        f"{role} AS ({measure_sql(schema, item, currency_info=currencies[role], date_range=date_range)})"
        for role, item in measures.items()
    ]
    keys = ["currency_code"] if any(currencies.values()) else []
    if keys:
        key_union = " UNION ".join(f"SELECT currency_code FROM {role}" for role in measures)
        ctes.append(f"p AS ({key_union})")
        from_sql = "p" + "".join(f" LEFT JOIN {role} USING (currency_code)" for role in measures)
    else:
        from_sql = " CROSS JOIN ".join(measures)
    revenue = "revenue.v" if "revenue" in measures else "NULL::numeric"
    cogs = "cogs.v" if "cogs" in measures else "NULL::numeric"
    opex = "operating_expenses.v" if "operating_expenses" in measures else "NULL::numeric"
    gross = f"({revenue}) - ({cogs})" if {"revenue", "cogs"}.issubset(measures) else "NULL::numeric"
    net = (f"({gross}) - ({opex})" if {"revenue", "cogs", "operating_expenses"}.issubset(measures)
           else "NULL::numeric")
    total_expenses = (f"({cogs}) + ({opex})" if {"cogs", "operating_expenses"}.issubset(measures)
                      else "NULL::numeric")
    columns = (["p.currency_code"] if keys else []) + [
        f"{revenue} AS total_revenue", f"{cogs} AS total_cogs",
        f"{opex} AS total_operating_expenses", f"{total_expenses} AS total_expenses",
        *(["revenue.avg_v AS average_revenue", "revenue.min_v AS minimum_revenue", "revenue.max_v AS maximum_revenue", "revenue.source_rows AS revenue_source_rows"] if "revenue" in measures else []),
        *(["cogs.avg_v AS average_cogs", "cogs.min_v AS minimum_cogs", "cogs.max_v AS maximum_cogs", "cogs.source_rows AS cogs_source_rows"] if "cogs" in measures else []),
        *(["operating_expenses.avg_v AS average_operating_expenses", "operating_expenses.min_v AS minimum_operating_expenses", "operating_expenses.max_v AS maximum_operating_expenses", "operating_expenses.source_rows AS operating_expenses_source_rows"] if "operating_expenses" in measures else []),
        f"{gross} AS gross_profit",
        f"100.0 * ({gross}) / NULLIF(({revenue}), 0) AS gross_margin_pct",
        f"{net} AS net_profit",
        f"100.0 * ({net}) / NULLIF(({revenue}), 0) AS net_margin_pct",
    ]
    return f"WITH {', '.join(ctes)} SELECT {', '.join(columns)} FROM {from_sql}"


def _department_dimension(schema, base):
    """Find a uniquely linked department label using FK paths and column semantics."""
    candidates = []
    for owner in _reachable_tables(schema, base):
        path = _join_path(schema, base, owner) if owner != base else []
        for column in schema.get(owner, {}).get("columns", []):
            tokens = _tokens(column.get("name", ""))
            kind = str(column.get("type", ""))
            if "department" not in tokens or not re.search(r"(char|text|enum|varchar)", kind, re.I):
                continue
            score = (4 if "name" in tokens else 1) - len(path or [])
            candidates.append((score, owner, column["name"]))
    if not candidates:
        return None
    best_score = max(item[0] for item in candidates)
    best = [item for item in candidates if item[0] == best_score]
    return {"table": best[0][1], "column": best[0][2]} if len(best) == 1 else None


def build_business_overview_with_department_sql(schema, measures, date_range=None):
    """Return one financial summary row plus one row per department."""
    if "operating_expenses" not in measures:
        return build_financial_overview_sql(schema, measures, date_range=date_range)
    summary_sql = build_financial_overview_sql(schema, measures, date_range=date_range)
    expense_item = measures["operating_expenses"]
    base = (expense_item.get("multiply") or (expense_item["table"],))[0]
    dimension = _department_dimension(schema, base)
    if not dimension:
        return summary_sql
    joins = []
    if dimension["table"] != base and not _join_path_into(schema, base, dimension["table"], joins):
        return summary_sql
    value, null_condition = _measure_expression(schema, expense_item)
    filters = _measure_row_filter_predicate(schema, expense_item, joins)
    date_filter = _date_predicate(schema, expense_item, date_range, joins) if date_range else ""
    predicates = [item for item in (filters, date_filter) if item]
    where_sql = " WHERE " + " AND ".join(f"({item})" for item in predicates) if predicates else ""
    from_sql = _table(base) + "".join(f" LEFT JOIN {_table(name)} ON {condition}" for name, condition in joins)
    department_expr = f"{_table(dimension['table'])}.{_quote(dimension['column'])}"
    currency_info = _measure_currency(schema, expense_item)
    currency_select = ""
    currency_group = ""
    if currency_info:
        currency_expr = f"{_table(currency_info[0])}.{_quote(currency_info[1])}"
        if currency_info[0] not in {base, expense_item["table"]} and currency_info[0] not in [name for name, _ in joins]:
            if not _join_path_into(schema, base, currency_info[0], joins):
                raise ValueError("Expense currency information is not safely joinable to departments.")
            from_sql = _table(base) + "".join(f" LEFT JOIN {_table(name)} ON {condition}" for name, condition in joins)
        currency_select = f", {currency_expr} AS currency_code"
        currency_group = f", {currency_expr}"
    department_sql = (
        "SELECT " + department_expr + " AS department" + currency_select + ", "
        f"CASE WHEN COUNT(*) FILTER (WHERE ({null_condition})" + (f" OR {currency_expr} IS NULL" if currency_info else "") + ") = 0 "
        f"THEN SUM({value}) ELSE NULL::numeric END AS department_expenses, "
        f"COUNT(*) AS department_expense_rows FROM {from_sql}{where_sql} "
        f"GROUP BY {department_expr}{currency_group}"
    )
    if currency_info:
        summary_currency = "summary.currency_code"
        department_currency = "department_expenses.currency_code"
    else:
        summary_currency = "NULL::text"
        department_currency = "NULL::text"
    summary_columns = (
        "summary.total_revenue, summary.total_cogs, summary.total_operating_expenses, summary.total_expenses, "
        "summary.average_revenue, summary.minimum_revenue, summary.maximum_revenue, summary.revenue_source_rows, "
        "summary.average_cogs, summary.minimum_cogs, summary.maximum_cogs, summary.cogs_source_rows, "
        "summary.average_operating_expenses, summary.minimum_operating_expenses, summary.maximum_operating_expenses, "
        "summary.operating_expenses_source_rows, summary.gross_profit, summary.gross_margin_pct, "
        "summary.net_profit, summary.net_margin_pct"
    )
    return (
        f"WITH summary AS ({summary_sql}), department_expenses AS ({department_sql}) "
        f"SELECT 'summary'::text AS result_type, {summary_currency} AS currency_code, "
        f"NULL::text AS department, {summary_columns}, NULL::numeric AS department_expenses, "
        "NULL::bigint AS department_expense_rows FROM summary "
        "UNION ALL "
        f"SELECT 'department'::text AS result_type, {department_currency} AS currency_code, "
        "department_expenses.department, "
        "NULL::numeric AS total_revenue, NULL::numeric AS total_cogs, NULL::numeric AS total_operating_expenses, "
        "NULL::numeric AS total_expenses, NULL::numeric AS average_revenue, NULL::numeric AS minimum_revenue, "
        "NULL::numeric AS maximum_revenue, NULL::bigint AS revenue_source_rows, NULL::numeric AS average_cogs, "
        "NULL::numeric AS minimum_cogs, NULL::numeric AS maximum_cogs, NULL::bigint AS cogs_source_rows, "
        "NULL::numeric AS average_operating_expenses, NULL::numeric AS minimum_operating_expenses, "
        "NULL::numeric AS maximum_operating_expenses, NULL::bigint AS operating_expenses_source_rows, "
        "NULL::numeric AS gross_profit, NULL::numeric AS gross_margin_pct, NULL::numeric AS net_profit, "
        "NULL::numeric AS net_margin_pct, department_expenses.department_expenses, "
        "department_expenses.department_expense_rows FROM department_expenses "
        "ORDER BY result_type, department"
    )


def _period_key(value, period):
    if value is None:
        return None
    if hasattr(value, "date") and not isinstance(value, (str, bytes)):
        try:
            value = value.date()
        except Exception:
            pass
    if isinstance(value, str):
        try:
            from datetime import datetime, date
            try:
                value = datetime.fromisoformat(value.replace("Z", "+00:00")).date()
            except ValueError:
                value = date.fromisoformat(value[:10])
        except Exception:
            return None
    if not hasattr(value, "year") or not hasattr(value, "month"):
        return None
    from datetime import date
    month = value.month
    if period == "yearly":
        month = 1
    elif period == "quarterly":
        month = ((month - 1) // 3) * 3 + 1
    return date(value.year, month, 1).isoformat()


def verify_financial_source_totals(
    engine, schema: dict, measures: dict, database_rows: list[dict],
    date_range=None, period=None, ranking_dimension=None, max_rows: int = 250_000,
) -> dict:
    """Recalculate each selected financial source in Python from local DB rows.

    This is a second, independent calculation path: PostgreSQL's aggregate SQL
    result is compared to Decimal arithmetic over streamed source values. Raw
    values never leave this process. Large scans are skipped safely and reported.
    """
    if not measures or not database_rows:
        return {"status": "skipped", "reason": "No financial aggregate rows were available.", "checks": 0, "errors": []}
    if any(key in measures for key in ("revenue",)) and not measures.get("revenue"):
        return {"status": "skipped", "reason": "Revenue mapping is incomplete.", "checks": 0, "errors": []}
    if any("performer" in row for row in database_rows) and not ranking_dimension:
        return {"status": "skipped", "reason": "The ranking dimension was not retained for verification.", "checks": 0, "errors": []}

    from sqlalchemy import text
    groups_by_role = {}
    scanned_total = 0
    for role, item in measures.items():
        base = (item.get("multiply") or (item["table"],))[0]
        joins = []
        if item.get("join"):
            child, child_col, parent, parent_col = item["join"]
            joins.append((parent, f"{_table(child)}.{_quote(child_col)} = {_table(parent)}.{_quote(parent_col)}"))
        if ranking_dimension and ranking_dimension.get("table") != base:
            if not _join_path_into(schema, base, ranking_dimension["table"], joins):
                return {"status": "skipped", "reason": "The ranking dimension has no verified foreign-key path.", "checks": 0, "errors": []}

        row_filter_predicate = _measure_row_filter_predicate(schema, item, joins)
        # Determine the date owner for filtering or period grouping.
        date_owner, date_column = (None, None)
        if date_range or period:
            date_owner, date_column = _date_source(schema, item, joins)
            if not date_column:
                return {"status": "skipped", "reason": f"No unambiguous date column is available for {role}.", "checks": 0, "errors": []}

        currency_info = _measure_currency(schema, item)
        if currency_info:
            currency_owner, currency_column = currency_info
            if currency_owner not in {base, item["table"]} and currency_owner not in [j[0] for j in joins]:
                if not _join_path_into(schema, base, currency_owner, joins):
                    return {"status": "skipped", "reason": f"Currency column for {role} is not safely joinable.", "checks": 0, "errors": []}
        else:
            currency_owner = currency_column = None

        selected = [f"{_table(item['table'])}.{_quote(item['column'])} AS amount"]
        if ranking_dimension:
            selected.append(f"{_dimension_expression(ranking_dimension)} AS performer")
        if item.get("multiply"):
            selected.append(f"{_table(base)}.{_quote(item['multiply'][1])} AS quantity")
        adjustment = item.get("discount_adjustment") if item.get("discount_treatment") == "deduct" else None
        if adjustment:
            selected.append(f"{_table(adjustment['table'])}.{_quote(adjustment['column'])} AS discount")
        if currency_info:
            selected.append(f"{_table(currency_owner)}.{_quote(currency_column)} AS currency_code")
        if date_column:
            selected.append(f"{_table(date_owner)}.{_quote(date_column)} AS period_value")

        sql = f"SELECT {', '.join(selected)} FROM {_table(base)}"
        sql += "".join(f" LEFT JOIN {_table(name)} ON {condition}" for name, condition in joins)
        date_predicate = _date_predicate(schema, item, date_range, joins) if date_range else ""
        predicates = [predicate for predicate in (row_filter_predicate, date_predicate) if predicate]
        if predicates:
            # Date/status helpers may add FK joins; rebuild FROM after mutation.
            sql = f"SELECT {', '.join(selected)} FROM {_table(base)}"
            sql += "".join(f" LEFT JOIN {_table(name)} ON {condition}" for name, condition in joins)
            sql += " WHERE " + " AND ".join(f"({predicate})" for predicate in predicates)

        aggregates = {}
        try:
            with engine.connect() as connection:
                if connection.dialect.name == "postgresql":
                    connection.exec_driver_sql("SET TRANSACTION READ ONLY")
                    connection.exec_driver_sql("SET LOCAL statement_timeout = '15s'")
                result = connection.execution_options(stream_results=True).execute(text(sql))
                for raw in result.mappings().yield_per(1000):
                    scanned_total += 1
                    if scanned_total > max_rows:
                        return {"status": "skipped", "reason": f"Independent verification is capped at {max_rows:,} source rows per request.", "checks": 0, "errors": []}
                    currency = str(raw.get("currency_code")) if currency_info and raw.get("currency_code") is not None else None
                    period_value = _period_key(raw.get("period_value"), period) if period else None
                    performer = raw.get("performer") if ranking_dimension else None
                    key = (period_value, currency, None if performer is None else str(performer))
                    aggregate = aggregates.setdefault(key, {
                        "sum": Decimal(0), "count": 0, "min": None, "max": None, "invalid": False,
                        "source_rows": 0,
                    })
                    amount = _profile_value(raw.get("amount"))
                    if item.get("multiply"):
                        quantity = _profile_value(raw.get("quantity"))
                        amount = amount * quantity if amount is not None and quantity is not None else None
                    if adjustment:
                        discount = _profile_value(raw.get("discount"))
                        if amount is None or discount is None:
                            amount = None
                        elif adjustment.get("kind") == "rate":
                            divisor = Decimal(str(adjustment.get("divisor", 1) or 1))
                            amount = amount * (Decimal(1) - discount / divisor)
                        elif adjustment.get("kind") == "amount":
                            amount = amount - discount
                        else:
                            amount = None
                    if amount is None or (currency_info and raw.get("currency_code") is None):
                        aggregate["invalid"] = True
                        continue
                    aggregate["sum"] += amount
                    aggregate["count"] += 1
                    aggregate["source_rows"] += 1
                    aggregate["min"] = amount if aggregate["min"] is None else min(aggregate["min"], amount)
                    aggregate["max"] = amount if aggregate["max"] is None else max(aggregate["max"], amount)
        except Exception as error:
            return {"status": "skipped", "reason": f"Could not independently read {role} source values ({type(error).__name__}).", "checks": 0, "errors": []}
        groups_by_role[role] = aggregates

    def as_decimal(value):
        return _profile_value(value)

    def expected_key(row):
        p = _period_key(row.get("period_start"), period) if period else None
        currency = str(row.get("currency_code")) if row.get("currency_code") is not None else None
        performer = str(row.get("performer")) if ranking_dimension and row.get("performer") is not None else None
        return (p, currency, performer)

    checks, errors = 0, []
    for row_index, row in enumerate(database_rows, start=1):
        if row.get("result_type") == "department":
            continue
        key = expected_key(row)
        for role, aggregates in groups_by_role.items():
            actual = aggregates.get(key)
            # SQL's date/currency key set can include a group with no matching
            # rows for a measure. Such a result is NULL in the aggregate query.
            if ranking_dimension:
                expected_total_name = role
            else:
                expected_total_name = f"total_{role}" if role in ("revenue", "cogs", "operating_expenses") and any(
                    f"total_{r}" in row for r in measures
                ) else role
            expected_total = as_decimal(row.get(expected_total_name))
            if actual is None:
                if expected_total is not None:
                    checks += 1
                    errors.append(f"Row {row_index}: PostgreSQL returned {role} but Python found no matching source rows.")
                continue
            py_total = None if actual["invalid"] else actual["sum"]
            py_avg = None if actual["invalid"] or not actual["count"] else actual["sum"] / Decimal(actual["count"])
            py_min = None if actual["invalid"] else actual["min"]
            py_max = None if actual["invalid"] else actual["max"]
            stats = (
                (expected_total, py_total, f"{role} total"),
                (as_decimal(row.get(f"average_{role}")), py_avg, f"{role} average"),
                (as_decimal(row.get(f"minimum_{role}")), py_min, f"{role} minimum"),
                (as_decimal(row.get(f"maximum_{role}")), py_max, f"{role} maximum"),
            )
            for expected, calculated, label in stats:
                if expected is None and calculated is None:
                    continue
                checks += 1
                if expected is None or calculated is None or abs(expected - calculated) > Decimal("0.02"):
                    errors.append(f"Row {row_index}: Python {label} does not match PostgreSQL.")
            source_rows_field = f"{role}_source_rows" if ranking_dimension and f"{role}_source_rows" in row else (
                "source_rows" if ranking_dimension else f"{role}_source_rows"
            )
            if source_rows_field in row and row[source_rows_field] is not None:
                checks += 1
                if int(row[source_rows_field]) != actual["source_rows"]:
                    errors.append(f"Row {row_index}: Python {role} source-row count does not match PostgreSQL.")
    if period and "revenue" in groups_by_role:
        revenue_groups = groups_by_role["revenue"]
        previous_by_currency = {}
        ordered_periods = sorted({key[0] for key in revenue_groups if key[0] is not None})
        for currency in {key[1] for key in revenue_groups}:
            previous_by_currency[currency] = None
        rows_by_currency = {}
        for row in database_rows:
            currency = str(row.get("currency_code")) if row.get("currency_code") is not None else None
            rows_by_currency.setdefault(currency, []).append(row)
        for currency, currency_rows in rows_by_currency.items():
            currency_rows.sort(key=lambda row: _period_key(row.get("period_start"), period) or "")
            previous_total = None
            for row in currency_rows:
                current_period = _period_key(row.get("period_start"), period)
                current = revenue_groups.get((current_period, currency, None))
                calculated_growth = None
                if current and not current["invalid"] and previous_total not in (None, Decimal(0)):
                    calculated_growth = (current["sum"] - previous_total) * Decimal(100) / previous_total
                expected_growth = as_decimal(row.get("revenue_growth_pct"))
                if expected_growth is not None or calculated_growth is not None:
                    checks += 1
                    if (expected_growth is None or calculated_growth is None
                            or abs(expected_growth - calculated_growth) > Decimal("0.02")):
                        errors.append("Python revenue growth does not match PostgreSQL's period-over-period percentage.")
                if current and not current["invalid"]:
                    previous_total = current["sum"]
                else:
                    previous_total = None
    return {"status": "verified" if not errors else "failed", "checks": checks, "errors": errors,
            "source_rows_scanned": scanned_total, "max_rows": max_rows}


def _singular_token(token: str) -> str:
    token = token.casefold()
    if token.endswith("ies") and len(token) > 4:
        return token[:-3] + "y"
    if token.endswith("s") and not token.endswith("ss") and len(token) > 3:
        return token[:-1]
    return token


def _ranking_request(question: str):
    """Parse the ranking basis separately from metrics requested for display.

    For example, "top employees based on revenue and show profit" ranks by
    revenue while still requesting profit as an additional output measure.
    """
    normalized = " ".join(re.findall(r"[a-z0-9]+", question.casefold()))
    words = normalized.split()
    # Monthly best/worst analysis is a time series, not a category ranking.
    if "month" in words or "months" in words or "monthly" in words or "period" in words:
        return None
    has_top = any(w in words for w in ("top", "highest", "best", "most"))
    has_bottom = any(w in words for w in ("bottom", "lowest", "worst", "least"))
    if not (has_top or has_bottom):
        return None
    direction = "DESC" if has_top else "ASC"
    match = re.search(r"\b(?:top|bottom)\s+(\d{1,3})\b", normalized)
    limit = max(1, min(int(match.group(1)), 100)) if match else 10

    # Prefer the phrase that explicitly states the ranking basis. Words after
    # that phrase are not grouping dimensions; other measures in the question
    # are auxiliary display requests.
    basis_match = re.search(r"\b(?:based on|ranked by|sorted by|ordered by|by)\s+(.+?)(?:[?.;,]|$)", normalized)
    basis = basis_match.group(1) if basis_match else ""
    if basis:
        basis_words = set(basis.split())
        if basis_words & {"net"} and basis_words & {"profit", "margin"}:
            metric = "net_profit"
        elif basis_words & {"gross"} and basis_words & {"profit", "margin"}:
            metric = "gross_profit"
        elif basis_words & {"revenue", "sales", "income", "earnings"}:
            metric = "revenue"
        elif basis_words & {"cogs", "cost"}:
            metric = "cogs"
        elif basis_words & {"expense", "expenses", "spend"}:
            metric = "operating_expenses"
        elif basis_words & {"profit", "margin", "profitable"}:
            metric = "gross_profit"
        else:
            metric = "revenue"
        prefix = normalized[:basis_match.start()]
    else:
        if "net" in words and set(words) & {"profit", "margin", "profitable"}:
            metric = "net_profit"
        elif "gross" in words and set(words) & {"profit", "margin"}:
            metric = "gross_profit"
        elif set(words) & {"profit", "margin", "profitable"}:
            metric = "gross_profit"
        elif set(words) & {"cogs", "cost"}:
            metric = "cogs"
        elif set(words) & {"expense", "expenses", "spend"}:
            metric = "operating_expenses"
        else:
            metric = "revenue"
        prefix = normalized

    ignored = {
        "show", "list", "find", "give", "me", "the", "our", "my", "for", "each", "per", "with",
        "based", "on", "who", "which", "are", "is", "what", "all", "total", "best", "selling",
        "lowest", "highest", "worst", "most", "least", "and", "or", "include", "including",
        "generate", "generated", "handled", "performing", "by", "top", "bottom",
    }
    prefix = re.sub(r"\b(?:top|bottom|highest|lowest|best|worst|most|least|\d+)\b", " ", prefix)
    dimension_words = {_singular_token(w) for w in prefix.split() if w not in ignored}
    dimension_words -= {
        "revenue", "sale", "sales", "income", "profit", "profitable", "margin", "cost", "cogs",
        "expense", "expenses", "spend", "quantity", "units", "orders", "order",
    }
    return {
        "direction": direction,
        "include_bottom": has_top and has_bottom,
        "limit": limit,
        "dimension_words": dimension_words,
        "metric": metric,
        "include_profit": bool(set(words) & {"profit", "profitability", "profitable", "margin"}),
        "include_quantity": bool(set(words) & {"quantity", "quantities", "qty", "units"}),
        "include_orders": bool(set(words) & {"order", "orders"}) and bool(set(words) & {"handled", "count", "number"}),
        "include_department": bool(set(words) & {"department", "departments", "dept"}),
    }


def _build_revenue_ranking_sql(schema, measure, dimension, direction, limit, date_range=None):
    if _measure_currency(schema, measure):
        raise ValueError("A ranking across different currencies would be misleading. Apply a single-currency filter first.")
    base = (measure.get("multiply") or (measure["table"],))[0]
    joins = []
    if dimension["table"] != base:
        link = _link(schema, base, dimension["table"])
        if not link:
            raise ValueError("The selected ranking dimension has no verified foreign-key path from the revenue records.")
        joins.append((dimension["table"],
                      f"{_table(base)}.{_quote(link[0])} = {_table(dimension['table'])}.{_quote(link[1])}"))
    value, null_condition = _measure_expression(schema, measure)
    row_filter_predicate = _measure_row_filter_predicate(schema, measure, joins)
    date_predicate = _date_predicate(schema, measure, date_range, joins)
    dimension_expression = f"{_table(dimension['table'])}.{_quote(dimension['column'])}"
    invalid_count = f"COUNT(*) FILTER (WHERE ({null_condition}))"
    complete = f"{invalid_count} = 0"
    aggregate = f"CASE WHEN {complete} THEN SUM({value}) ELSE NULL::numeric END"
    average = f"CASE WHEN {complete} THEN AVG({value}) ELSE NULL::numeric END"
    minimum = f"CASE WHEN {complete} THEN MIN({value}) ELSE NULL::numeric END"
    maximum = f"CASE WHEN {complete} THEN MAX({value}) ELSE NULL::numeric END"
    valid_count = f"COUNT(*) FILTER (WHERE NOT ({null_condition}))"
    sql = (f"SELECT {dimension_expression} AS performer, {aggregate} AS revenue, "
           f"{average} AS average_revenue, {minimum} AS minimum_revenue, "
           f"{maximum} AS maximum_revenue, {valid_count} AS source_rows "
           f"FROM {_table(base)}")
    sql += "".join(f" LEFT JOIN {_table(name)} ON {condition}" for name, condition in joins)
    predicates = [predicate for predicate in (row_filter_predicate, date_predicate) if predicate]
    if predicates:
        sql += " WHERE " + " AND ".join(f"({predicate})" for predicate in predicates)
    sql += f" GROUP BY {dimension_expression} ORDER BY revenue {direction} NULLS LAST LIMIT {int(limit)}"
    return sql


def _dimension_expression(dimension):
    if dimension.get("expression"):
        return dimension["expression"]
    return f"{_table(dimension['table'])}.{_quote(dimension['column'])}"


def _build_financial_ranking_sql(schema, measures, dimension, metric, direction, limit, date_range=None,
                                 include_bottom=False, include_profit=False, include_quantity=False,
                                 include_orders=False, include_department=False):
    """Rank a business dimension, returning supporting values requested by the user."""
    if metric not in {"revenue", "cogs", "operating_expenses", "gross_profit", "net_profit"}:
        raise ValueError("Unsupported financial ranking metric.")
    required = {"gross_profit": ("revenue", "cogs"),
                "net_profit": ("revenue", "cogs", "operating_expenses")}.get(metric, (metric,))
    if not all(role in measures for role in required):
        missing = [role.replace("_", " ") for role in required if role not in measures]
        raise ValueError("Cannot rank by " + metric.replace("_", " ") + "; missing " + ", ".join(missing) + ".")

    currencies = _currency_map(schema, measures)
    ctes = []
    for role, item in measures.items():
        base = (item.get("multiply") or (item["table"],))[0]
        joins = []
        if item.get("join"):
            child, child_col, parent, parent_col = item["join"]
            joins.append((parent, f"{_table(child)}.{_quote(child_col)} = {_table(parent)}.{_quote(parent_col)}"))
        if dimension["table"] != base and dimension["table"] not in [j[0] for j in joins]:
            if not _join_path_into(schema, base, dimension["table"], joins):
                raise ValueError(f"The ranking dimension has no verified foreign-key path from {base}.")
        currency_info = currencies[role]
        if currency_info:
            currency_owner, currency_column = currency_info
            if currency_owner not in {base, item["table"]} and currency_owner not in [j[0] for j in joins]:
                if not _join_path_into(schema, base, currency_owner, joins):
                    raise ValueError(f"Currency information for {role} is not safely joinable.")
        value, null_condition = _measure_expression(schema, item)
        row_filter_predicate = _measure_row_filter_predicate(schema, item, joins)
        date_predicate = _date_predicate(schema, item, date_range, joins)
        dimension_expr = _dimension_expression(dimension)
        select_parts = [f"{dimension_expr} AS performer"]
        if dimension.get("display_expression"):
            select_parts.append(f"MIN({dimension['display_expression']}) AS employee_name")
        group_parts = ["1"]
        currency_expr = None
        if currency_info:
            currency_expr = f"{_table(currency_info[0])}.{_quote(currency_info[1])}"
            select_parts.append(f"{currency_expr} AS currency_code")
            group_parts.append(str(len(group_parts) + 1))
        invalid_count = f"COUNT(*) FILTER (WHERE ({null_condition})" + (f" OR {currency_expr} IS NULL" if currency_expr else "") + ")"
        valid_count = f"COUNT(*) FILTER (WHERE NOT (({null_condition})" + (f" OR {currency_expr} IS NULL" if currency_expr else "") + "))"
        select_parts.extend([
            f"CASE WHEN {invalid_count} = 0 THEN SUM({value}) ELSE NULL::numeric END AS v",
            f"CASE WHEN {invalid_count} = 0 THEN AVG({value}) ELSE NULL::numeric END AS avg_v",
            f"CASE WHEN {invalid_count} = 0 THEN MIN({value}) ELSE NULL::numeric END AS min_v",
            f"CASE WHEN {invalid_count} = 0 THEN MAX({value}) ELSE NULL::numeric END AS max_v",
            f"{valid_count} AS source_rows",
        ])
        from_sql = _table(base) + "".join(
            f" LEFT JOIN {_table(name)} ON {condition}" for name, condition in joins
        )
        predicates = [predicate for predicate in (row_filter_predicate, date_predicate) if predicate]
        where_sql = " WHERE " + " AND ".join(f"({predicate})" for predicate in predicates) if predicates else ""
        ctes.append(f"{role} AS (SELECT {', '.join(select_parts)} FROM {from_sql}{where_sql} GROUP BY {', '.join(group_parts)})")

    key_columns = ["performer"] + (["currency_code"] if any(currencies.values()) else [])
    keys_sql = " UNION ".join(f"SELECT {', '.join(key_columns)} FROM {role}" for role in measures)
    ctes.append(f"ranking_keys AS ({keys_sql})")
    from_sql = "ranking_keys AS k" + "".join(
        f" LEFT JOIN {role} USING ({', '.join(key_columns)})" for role in measures
    )
    select_columns = ["k.performer"] + (["k.currency_code"] if len(key_columns) > 1 else [])
    for role in measures:
        select_columns.extend([
            f"{role}.v AS {role}", f"{role}.avg_v AS average_{role}",
            f"{role}.min_v AS minimum_{role}", f"{role}.max_v AS maximum_{role}",
            f"{role}.source_rows AS {role}_source_rows",
        ])
    if dimension.get("display_expression"):
        select_columns.append("revenue.employee_name AS employee_name")
    role_value = {role: f"{role}.v" for role in measures}
    if "revenue" in measures and "cogs" in measures and (include_profit or metric in {"gross_profit", "net_profit"}):
        select_columns.append(f"({role_value['revenue']} - {role_value['cogs']}) AS gross_profit")
        select_columns.append(
            f"100.0 * ({role_value['revenue']} - {role_value['cogs']}) / "
            f"NULLIF({role_value['revenue']}, 0) AS gross_margin_pct")
    if metric == "gross_profit":
        rank_value = f"({role_value['revenue']} - {role_value['cogs']})"
        order_alias = "gross_profit"
    elif metric == "net_profit":
        rank_value = f"({role_value['revenue']} - {role_value['cogs']} - {role_value['operating_expenses']})"
        order_alias = "net_profit"
        select_columns.append(f"{rank_value} AS net_profit")
    else:
        rank_value = role_value[metric]
        order_alias = metric

    # Supplementary sales quantities, order counts, and department labels are
    # aggregated from the revenue row source and joined by the same performer.
    base_item = measures.get("revenue") or measures[required[0]]
    base = (base_item.get("multiply") or (base_item["table"],))[0]
    extras_joins = []
    if dimension["table"] != base and not _join_path_into(schema, base, dimension["table"], extras_joins):
        raise ValueError(f"Cannot reach ranking dimension {dimension['table']} from {base}.")
    extras_select = [f"{_dimension_expression(dimension)} AS performer"]
    extras_group = ["1"]
    extras_predicates = []
    base_columns = schema.get(base, {}).get("columns", [])

    def _numeric_column(owner, terms):
        found = [c["name"] for c in schema.get(owner, {}).get("columns", [])
                 if NUMERIC.search(str(c.get("type", ""))) and _tokens(c.get("name", "")) & set(terms)]
        return found[0] if len(found) == 1 else None

    def _id_column(owner, terms):
        target_sets = [_tokens(term) for term in terms]
        found = [c["name"] for c in schema.get(owner, {}).get("columns", [])
                 if any(target and target.issubset(_tokens(c.get("name", ""))) for target in target_sets)]
        return found[0] if len(found) == 1 else None

    if include_quantity:
        quantity_column = _numeric_column(base, {"quantity", "qty", "units"})
        if quantity_column:
            extras_select.append(f"SUM({_table(base)}.{_quote(quantity_column)}) AS quantity_sold")

    if include_orders:
        order_owner, order_column = None, None
        for owner in [base, *(name for name, _ in extras_joins)]:
            found_column = _id_column(owner, {"order_id"})
            if found_column:
                order_owner, order_column = owner, found_column
                break
        if order_owner and order_column:
            extras_select.append(f"COUNT(DISTINCT {_table(order_owner)}.{_quote(order_column)}) AS orders_handled")

    if include_department:
        dept_candidates = []
        for owner in _reachable_tables(schema, base):
            path = _join_path(schema, base, owner) if owner != base else []
            for col in schema.get(owner, {}).get("columns", []):
                tokens = _tokens(col.get("name", ""))
                kind = str(col.get("type", ""))
                if "department" in tokens and re.search(r"(char|text|enum|varchar)", kind, re.I):
                    score = (3 if "name" in tokens else 1) - len(path or [])
                    dept_candidates.append((score, owner, col["name"], path))
        if dept_candidates:
            best_score = max(item[0] for item in dept_candidates)
            best = [item for item in dept_candidates if item[0] == best_score]
            if len(best) == 1:
                _, owner, column, path = best[0]
                if owner != base and not _join_path_into(schema, base, owner, extras_joins):
                    raise ValueError("Department label is not safely joinable to the ranking source.")
                dept_expr = f"{_table(owner)}.{_quote(column)}"
                extras_select.append(f"MIN({dept_expr}) AS department")
                extras_group.append(dept_expr)

    if len(extras_select) > 1:
        extras_base = _table(base) + "".join(
            f" LEFT JOIN {_table(name)} ON {condition}" for name, condition in extras_joins
        )
        # Apply the revenue row filters (for example Completed orders) to quantity
        # and order-count extras too, so all returned figures describe same sales.
        extras_predicate = _measure_row_filter_predicate(schema, base_item, extras_joins)
        extras_date = _date_predicate(schema, base_item, date_range, extras_joins)
        extras_predicates = [p for p in (extras_predicate, extras_date) if p]
        if extras_predicates:
            extras_base = _table(base) + "".join(
                f" LEFT JOIN {_table(name)} ON {condition}" for name, condition in extras_joins
            ) + " WHERE " + " AND ".join(f"({p})" for p in extras_predicates)
        ctes.append(f"ranking_extras AS (SELECT {', '.join(extras_select)} FROM {extras_base} GROUP BY {', '.join(extras_group)})")
        from_sql += " LEFT JOIN ranking_extras AS rx USING (performer)"
        select_columns.extend([f"rx.{alias}" for alias in ("quantity_sold", "orders_handled", "department") if alias in " ".join(extras_select)])

    rank_alias = _quote(order_alias)
    base_select = f"SELECT {', '.join(select_columns)} FROM {from_sql}"
    if include_bottom:
        ctes.append(f"ranked_base AS ({base_select})")
        # rank() is deterministic for ties and avoids dropping equal-valued rows
        # across the requested boundary.
        ctes.append(f"top_ranked AS (SELECT *, ROW_NUMBER() OVER (ORDER BY {rank_alias} DESC NULLS LAST, performer) AS rank_position FROM ranked_base)")
        ctes.append(f"bottom_ranked AS (SELECT *, ROW_NUMBER() OVER (ORDER BY {rank_alias} ASC NULLS LAST, performer) AS rank_position FROM ranked_base)")
        select_final = "*, 'Top' AS ranking_group"
        bottom_final = "*, 'Bottom' AS ranking_group"
        return (f"WITH {', '.join(ctes)} SELECT {select_final} FROM top_ranked WHERE rank_position <= {int(limit)} "
                f"UNION ALL SELECT {bottom_final} FROM bottom_ranked WHERE rank_position <= {int(limit)} "
                f"ORDER BY ranking_group DESC, rank_position")
    return f"WITH {', '.join(ctes)} {base_select} ORDER BY {rank_alias} {direction} NULLS LAST LIMIT {int(limit)}"


def _find_ranking_dimension(schema, measure, dimension_words):
    base = (measure.get("multiply") or (measure["table"],))[0]
    candidates = []
    for table, meta in schema.items():
        if table != base and not _join_path(schema, base, table):
            continue
        for column in meta.get("columns", []):
            kind = str(column.get("type", ""))
            if not re.search(r"(char|text|enum|citext|varchar)", kind, re.I):
                continue
            tokens = {_singular_token(t) for t in _tokens(column.get("name", ""))}
            tokens -= {"name", "title", "label", "description", "type", "status", "id"}
            overlap = tokens & dimension_words
            # "top customers" means the customers themselves, not an attribute
            # such as customer_segment unless the question names it.
            if overlap and overlap <= {"customer", "employee"} and tokens - dimension_words:
                continue
            if overlap:
                candidates.append((len(overlap), table, column["name"]))
    if not candidates and dimension_words & {"employee", "staff", "worker", "representative", "salesperson"}:
        composite = []
        for table in _reachable_tables(schema, base):
            columns = schema.get(table, {}).get("columns", [])
            first = [c["name"] for c in columns if _tokens(c.get("name", "")) & {"first"}
                     and "name" in _tokens(c.get("name", ""))
                     and re.search(r"(char|text|enum|varchar)", str(c.get("type", "")), re.I)]
            last = [c["name"] for c in columns if _tokens(c.get("name", "")) & {"last"}
                    and "name" in _tokens(c.get("name", ""))
                    and re.search(r"(char|text|enum|varchar)", str(c.get("type", "")), re.I)]
            ids = [c["name"] for c in columns if {"employee", "id"}.issubset(_tokens(c.get("name", "")))
                   and NUMERIC.search(str(c.get("type", "")))]
            if len(first) == 1 and len(last) == 1 and len(ids) == 1:
                key_expression = f"{_table(table)}.{_quote(ids[0])}"
                display_expression = f"CONCAT_WS(' ', {_table(table)}.{_quote(first[0])}, {_table(table)}.{_quote(last[0])})"
                composite.append((table, ids[0], key_expression, display_expression))
        if len(composite) == 1:
            table, column, expression, display_expression = composite[0]
            return {"table": table, "column": column, "expression": expression,
                    "display_expression": display_expression}, [(table, column)]
    if not candidates:
        # Person names are hidden by the privacy rules, so rank by the ID on
        # the entity's own table instead.
        for kind in ("customer", "employee"):
            if kind not in dimension_words:
                continue
            ids = [(table, c["name"]) for table in _reachable_tables(schema, base) if _words(table) & {kind, kind + "s"}
                   for c in schema[table].get("columns", [])
                   if {kind, "id"} == _tokens(c["name"]) or _tokens(c["name"]) == {"id"}]
            # A single flat table: its own employee_id / customer_id column.
            if not ids:
                ids = [(base, c["name"]) for c in schema[base].get("columns", [])
                       if _tokens(c["name"]) == {kind, "id"}]
            if len(ids) == 1:
                return {"table": ids[0][0], "column": ids[0][1]}, ids
        return None, []
    local_candidates = [item for item in candidates if item[1] == base]
    if local_candidates:
        candidates = local_candidates
    best_score = max(item[0] for item in candidates)
    best = sorted({(table, column) for score, table, column in candidates if score == best_score})
    return ( {"table": best[0][0], "column": best[0][1]} if len(best) == 1 else None, best)


def _financial_overview_requested(question: str) -> bool:
    text = " ".join(re.findall(r"[a-z0-9]+", str(question).casefold()))
    words = set(text.split())
    has_overview = (
        "overall" in words or "business performance" in text
        or "financial performance" in text or "company performance" in text
        or ("business" in words and bool(words & {"profit", "profitability", "margin"}))
        or ("total" in words and bool(words & {"revenue", "sales"}) and bool(words & {"expense", "expenses"}))
    )
    requested_metrics = words & {"revenue", "sales", "expenses", "expense", "profit", "loss", "margin", "cogs"}
    return has_overview and len(requested_metrics) >= 2


def _schema_table_name(schema, source_name):
    """Resolve a parsed SQL table name to its visible schema key."""
    if not schema or not source_name:
        return None
    if source_name in schema:
        return source_name
    source_tail = str(source_name).split(".")[-1].strip('"').casefold()
    matches = [key for key in schema if str(key).split(".")[-1].strip('"').casefold() == source_tail]
    return matches[0] if len(matches) == 1 else None


def sql_violations(sql: str, question: str, schema: dict | None = None) -> str:
    """Why generated SQL would report wrong money figures, or "".

    Outgoing-looking names such as ``purchases`` are only blocked when the
    connected schema does not prove that they are customer-facing transactions.
    """
    try:
        tree = sqlglot.parse_one(sql, read="postgres")
    except sqlglot.errors.ParseError:
        return ""
    words = set(re.findall(r"[a-z]+", question.casefold()))
    revenue_only = bool(words & {"revenue", "sales", "income"}) and not words & {
        "cost", "costs", "expense", "expenses", "spend", "purchase", "purchases", "profit", "margin", "refunds"}
    for total in tree.find_all(exp.Sum):
        select = total.find_ancestor(exp.Select)
        tables = list(select.find_all(exp.Table)) if select else []
        aliases = {t.alias_or_name: t.name for t in tables}
        names = {_norm(c.name) for c in total.find_all(exp.Column)}
        if not total.find(exp.Mul) and names & {"price", "cost"}:
            return "Never SUM a per-unit cost or price. Multiply it by the quantity first."
        alias = total.find_ancestor(exp.Alias)
        labelled = bool(alias and re.search(r"revenue|sales|income", alias.alias.casefold()))
        if not (labelled or revenue_only):
            continue
        for column in total.find_all(exp.Column):
            source = aliases.get(column.table) if column.table else (tables[0].name if len(tables) == 1 else None)
            if source and is_outgoing(source):
                resolved = _schema_table_name(schema, source) if schema else None
                if resolved and _customer_facing_outgoing_table(schema, resolved):
                    continue
                return f"{source} records money going out and must not be counted as revenue."
    return ""


_SIMPLE = re.compile(
    r"(?:(?:show|give|calculate|get|what is|whats|what are)(?: me)? )?(?:my |the |our )?(?:total )?"
    r"(average revenue|avg revenue|minimum revenue|min revenue|maximum revenue|max revenue|"
    r"average cogs|avg cogs|minimum cogs|min cogs|maximum cogs|max cogs|"
    r"average operating expenses|avg operating expenses|minimum operating expenses|min operating expenses|"
    r"maximum operating expenses|max operating expenses|operating expenses|total expenses|total expense|expenses|expense|"
    r"revenue growth(?: percentage| percent)?|sales growth(?: percentage| percent)?|"
    r"revenue|sales|cogs|cost of goods sold|gross profit|gross profit margin|gross margin|"
    r"net profit|net profit margin|net margin|profit)"
    r"(?: (by month|monthly|per month|by quarter|quarterly|per quarter|by year|yearly|per year|"
    r"month over month|quarter over quarter|year over year|yoy|qoq|mom))?")


def plan_financial_query(question: str, schema: dict, confirmed: dict | None = None, value_profiles: dict | None = None, date_range: dict | None = None) -> dict:
    """Returns {} or one of: unsupported, clarify (with role and options), sql, hint."""
    words = set(re.findall(r"[a-z]+", question.casefold()))
    profit = words & {"profit", "profitability", "margin", "margins", "loss", "losses", "unprofitable"}
    revenue = words & {"revenue", "sales", "income", "earnings"}
    cogs = words & {"cogs"} or "cost of goods" in question.casefold()
    expenses = words & {"expense", "expenses", "cost", "costs", "spend", "spending", "expenditure"}
    discount_question = bool(words & {"discount", "discounts", "rebate", "rebates"})
    if not (profit or revenue or cogs or expenses or discount_question):
        return {}
    fields = discover_financial_fields(schema, confirmed, value_profiles)
    if _financial_overview_requested(question):
        roles = ("revenue", "cogs", "operating_expenses")
        measures = {role: fields[role]["selected"] for role in roles if fields[role]["selected"]}
        gaps = {}
        for role in roles:
            info = fields[role]
            if info["selected"]:
                continue
            if info["needs_confirmation"]:
                gaps[role] = "Ambiguous mapping; confirmation required: " + "; ".join(
                    item["label"] for item in info["candidates"]
                )
            else:
                gaps[role] = "Insufficient data: no reliable " + role.replace("_", " ") + " measure was found."
        if not measures:
            return {"unsupported": "I couldn't identify any reliable financial measures. " + " ".join(gaps.values())}
        revenue_measure = measures.get("revenue")
        if revenue_measure and revenue_measure.get("discount_treatment") == "unverified":
            discount_choice = (confirmed or {}).get("discount_treatment")
            if discount_choice == "deduct":
                adjustment = revenue_measure.get("discount_adjustment_candidate")
                if not adjustment:
                    return {"unsupported": revenue_measure.get("discount_issue") or
                            "Discount values could not be validated. Revenue cannot be calculated safely."}
                revenue_measure["discount_adjustment"] = adjustment
                revenue_measure["discount_treatment"] = "deduct"
            elif discount_choice == "already included":
                revenue_measure["discount_treatment"] = "already_included"
            else:
                return {
                    "role": "discount_treatment",
                    "options": ["already included", "deduct"],
                    "clarify": (
                        f"I found {revenue_measure.get('discount_column')} alongside {revenue_measure['label']}, "
                        "but the stored values do not prove whether discounts are already deducted. "
                        "Is the stored revenue already net of discounts, or should I deduct them?"
                    ),
                }
        try:
            overview_sql = (
                build_business_overview_with_department_sql(schema, measures, date_range=date_range)
                if words & {"department", "departments", "dept"}
                else build_financial_overview_sql(schema, measures, date_range=date_range)
            )
            return {
                "sql": overview_sql,
                "explanation": "; ".join(
                    part for part in (
                        "; ".join(f"{role}: {item['label']}" for role, item in measures.items()),
                        _financial_filter_explanation(measures),
                    ) if part
                ),
                "financial_filters": _financial_filter_notes(measures),
                "financial_gaps": gaps,
                "financial_sources": {role: item["label"] for role, item in measures.items()},
                "financial_measures": measures,
                "financial_discount_treatment": (measures.get("revenue") or {}).get("discount_treatment", "not_applicable"),
                "financial_overview": True,
            }
        except ValueError as error:
            return {"unsupported": str(error)}
    ranking_preview = _ranking_request(question)
    kinds = [k for k in ("customer", "employee") if words & {k, k + "s"}]
    if ranking_preview and len(kinds) == 2:
        parts = []
        for kind in kinds:
            sub_plan = plan_financial_query(f"top 10 {kind}s by revenue", schema, confirmed,
                                            value_profiles, date_range)
            if "sql" not in sub_plan:
                return sub_plan
            name = ("employee_name" if (sub_plan["financial_ranking_dimension"] or {}).get("display_expression")
                    else "performer")
            parts.append(f"SELECT '{kind}' AS contributor_type, CAST({kind}_rank.{name} AS TEXT) AS contributor, "
                         f"{kind}_rank.revenue FROM ({sub_plan['sql']}) AS {kind}_rank")
        return {
            "sql": " UNION ALL ".join(parts) + " ORDER BY contributor_type, revenue DESC",
            "explanation": "Top 10 customers and top 10 employees by revenue.",
            "financial_sources": sub_plan["financial_sources"],
            "financial_filters": sub_plan["financial_filters"],
        }
    time_words = words & {"monthly", "month", "months", "quarterly", "quarter", "yearly", "year", "yoy", "qoq", "mom"}
    time_series_requested = bool(time_words) and bool(revenue or profit or cogs)
    if time_series_requested and not ranking_preview:
        period = (
            "monthly" if time_words & {"monthly", "month", "months", "mom"} else
            "quarterly" if time_words & {"quarterly", "quarter", "qoq"} else "yearly"
        )
        time_needed = ["revenue", "cogs"] if (profit or cogs) else ["revenue"]
        if ("net" in words and profit) or (expenses and fields["operating_expenses"]["candidates"]):
            time_needed.append("operating_expenses")
        for role in time_needed:
            if not fields[role]["candidates"]:
                return {"unsupported": f"I found no reliable {role.replace('_', ' ')} measure for the requested time-series analysis."
                        + (_revenue_setup_hint(schema) if role == "revenue" else "")}
            if fields[role]["needs_confirmation"]:
                return {"role": role, "options": [c["label"] for c in fields[role]["candidates"]],
                        "clarify": f"Which of these is your {role.replace('_', ' ')}? Reply with one: "
                                   + "; ".join(c["label"] for c in fields[role]["candidates"])
                                   + _suggestion_note(fields[role]["candidates"])}
        measures = {role: fields[role]["selected"] for role in time_needed}
        revenue_measure = measures.get("revenue")
        discount_choice = (confirmed or {}).get("discount_treatment")
        if revenue_measure and revenue_measure.get("discount_treatment") == "unverified":
            if discount_choice == "deduct":
                adjustment = revenue_measure.get("discount_adjustment_candidate")
                if not adjustment:
                    return {"unsupported": revenue_measure.get("discount_issue") or
                            "Discount values could not be validated. Revenue cannot be calculated safely."}
                revenue_measure["discount_adjustment"] = adjustment
                revenue_measure["discount_treatment"] = "deduct"
            elif discount_choice == "already included":
                revenue_measure["discount_treatment"] = "already_included"
            else:
                return {
                    "role": "discount_treatment", "options": ["already included", "deduct"],
                    "clarify": (
                        f"I found {revenue_measure.get('discount_column')} alongside {revenue_measure['label']}, "
                        "but the stored values do not prove whether discounts are already deducted. "
                        "Is the stored revenue already net of discounts, or should I deduct them?"
                    ),
                }
        metric = "net_margin" if "net" in words and ("margin" in words or "margins" in words) else (
            "net_profit" if "net" in words and profit else (
                "gross_margin" if words & {"margin", "margins"} else "gross_profit" if profit else "revenue"
            )
        )
        try:
            sql = build_financial_sql(schema, measures, metric, period=period, date_range=date_range)
            return {
                "sql": sql,
                "explanation": f"{period.title()} financial performance grouped by the discovered transaction date.",
                "financial_sources": {role: item["label"] for role, item in measures.items()},
                "financial_filters": _financial_filter_notes(measures),
                "financial_measures": measures,
                "financial_period": period,
                "financial_overview": False,
                "financial_time_series": True,
                "financial_discount_treatment": (revenue_measure or {}).get("discount_treatment", "not_applicable"),
            }
        except ValueError as error:
            return {"unsupported": str(error)}

    needed = (["revenue"] if profit or revenue else []) + (["cogs"] if profit or cogs else [])
    if expenses and not (profit or revenue or cogs) and not _ranking_request(question):
        confirmed_expense_type = (confirmed or {}).get("expense_type")
        if confirmed_expense_type in {"cogs", "operating_expenses"}:
            needed = [confirmed_expense_type]
        elif "operating" in words or "opex" in words:
            needed = ["operating_expenses"]
        elif "total" in words or "all" in words:
            needed = ["cogs", "operating_expenses"]
        else:
            return {
                "role": "expense_type",
                "options": ["cogs", "operating_expenses"],
                "clarify": "Do you mean direct product costs (COGS) or operating expenses such as rent and payroll?",
            }
    ranking = _ranking_request(question)
    if ranking:
        ranking_needed = {
            "revenue": ("revenue",), "cogs": ("cogs",),
            "operating_expenses": ("operating_expenses",),
            "gross_profit": ("revenue", "cogs"),
            "net_profit": ("revenue", "cogs", "operating_expenses"),
        }.get(ranking["metric"], ("revenue",))
        needed = list(dict.fromkeys([*needed, *ranking_needed]))
    if words & {"net"} and profit:
        needed.append("operating_expenses")
    # "Profit" alongside a revenue ranking means show gross profit by default;
    # net profit requires the user to say "net" explicitly because OPEX is a
    # separate accounting category and may be incomplete.
    needed = list(dict.fromkeys(needed))
    for role in needed:
        label = role.replace("_", " ")
        if not fields[role]["candidates"]:
            return {"unsupported": f"I can't calculate this reliably because I found no {label} measure "
                                   "in the connected tables."
                                   + (_revenue_setup_hint(schema) if role == "revenue" else "")}
        if fields[role]["needs_confirmation"]:
            options = [c["label"] for c in fields[role]["candidates"]]
            return {"role": role, "options": options,
                    "clarify": f"Which of these is your {label}? Reply with one: " + "; ".join(options)
                    + _suggestion_note(fields[role]["candidates"])}
    revenue_candidate = fields.get("revenue", {}).get("selected")
    discount_choice = (confirmed or {}).get("discount_treatment")
    if "revenue" in needed and revenue_candidate and revenue_candidate.get("discount_treatment") == "unverified":
        if discount_choice == "deduct":
            adjustment = revenue_candidate.get("discount_adjustment_candidate")
            if not adjustment:
                issue = revenue_candidate.get("discount_issue") or "The discount field could not be validated from the available values."
                return {"unsupported": issue + " Please correct the source values or confirm a consistent discount unit before calculating revenue."}
            revenue_candidate["discount_adjustment"] = adjustment
            revenue_candidate["discount_treatment"] = "deduct"
        elif discount_choice == "already included":
            revenue_candidate["discount_treatment"] = "already_included"
        else:
            return {
                "role": "discount_treatment",
                "options": ["already included", "deduct"],
                "clarify": (
                    f"I found {revenue_candidate.get('discount_column')} alongside the revenue field "
                    f"{revenue_candidate['label']}, but the stored values do not prove whether discounts "
                    "are already deducted. Is the stored revenue already net of discounts, or should I deduct them?"
                ),
            }
    if expenses and not (profit or revenue or cogs):
        money = re.compile(r"(amount|cost|expense|total|spend)")
        if not any(NUMERIC.search(c.get("type", "")) and money.search(_norm(c["name"]))
                   for meta in schema.values() for c in meta.get("columns", [])):
            return {"unsupported": "I found no cost or expense amounts in the connected tables."}
    measures = {role: fields[role]["selected"] for role in needed}
    if ranking:
        dimension_role = "revenue" if "revenue" in measures else next(iter(measures))
        dimension, candidates = _find_ranking_dimension(
            schema, measures[dimension_role], ranking.get("dimension_words", set())
        )
        if dimension is None:
            if candidates:
                options = [f"{table}.{column}" for table, column in candidates]
                return {"role": "ranking_dimension", "options": options,
                        "clarify": "Which dimension should I rank by? Reply with one: " + "; ".join(options)}
            return {"unsupported": "I could not identify a text/category column matching the requested ranking dimension."}
        try:
            return {
                "sql": _build_financial_ranking_sql(
                    schema, measures, dimension, ranking["metric"], ranking["direction"],
                    ranking["limit"], date_range=date_range,
                    include_bottom=ranking.get("include_bottom", False),
                    include_profit=ranking.get("include_profit", False),
                    include_quantity=ranking.get("include_quantity", False),
                    include_orders=ranking.get("include_orders", False),
                    include_department=ranking.get("include_department", False),
                ),
                "explanation": f"{ranking['metric'].replace('_', ' ').title()} ranked by {dimension['table']}.{dimension['column']}",
                "financial_sources": {role: item["label"] for role, item in measures.items()},
                "financial_filters": _financial_filter_notes(measures),
                "financial_measures": measures,
                "financial_ranking_dimension": dimension,
                "financial_ranking": True,
            }
        except ValueError as error:
            return {"unsupported": str(error)}
    # Keep date qualifiers out of the metric grammar; they are applied by
    # measure_sql through the structured date_range argument.
    metric_question = str(question).casefold()
    metric_question = re.sub(
        r"\b(?:between|from)\s+(?:19|20)\d{2}\s+(?:and|to|through)\s+(?:19|20)\d{2}\b", " ", metric_question
    )
    metric_question = re.sub(r"\b(?:in|during|for|year)\s+(?:19|20)\d{2}\b", " ", metric_question)
    plain = " ".join(re.findall(r"[a-z]+", metric_question))
    simple = _SIMPLE.fullmatch(plain)
    if not simple or not measures:
        hint = "; ".join(f"{role} = {item['label']}" for role, item in measures.items())
        return {"hint": f"Use these confirmed financial columns: {hint}."} if hint else {}
    asked = simple[1]
    # The optional "total" prefix in the question grammar can be consumed
    # separately from the captured phrase. Preserve the intended combined
    # metric explicitly so "total expenses" does not silently become OPEX only.
    if asked in {"expense", "expenses"} and ("total" in words or "all" in words):
        asked = "total expenses"
    metric = {"sales": "revenue", "cost of goods sold": "cogs", "gross profit": "gross_profit",
              "gross profit margin": "gross_margin", "gross margin": "gross_margin",
              "net profit": "net_profit", "net profit margin": "net_margin",
              "net margin": "net_margin", "average revenue": "average_revenue",
              "avg revenue": "average_revenue", "minimum revenue": "minimum_revenue",
              "min revenue": "minimum_revenue", "maximum revenue": "maximum_revenue",
              "max revenue": "maximum_revenue", "average cogs": "average_cogs",
              "avg cogs": "average_cogs", "minimum cogs": "minimum_cogs", "min cogs": "minimum_cogs",
              "maximum cogs": "maximum_cogs", "max cogs": "maximum_cogs",
              "average operating expenses": "average_operating_expenses",
              "avg operating expenses": "average_operating_expenses",
              "minimum operating expenses": "minimum_operating_expenses",
              "min operating expenses": "minimum_operating_expenses",
              "maximum operating expenses": "maximum_operating_expenses",
              "max operating expenses": "maximum_operating_expenses",
              "revenue growth": "revenue_growth", "revenue growth percentage": "revenue_growth",
              "revenue growth percent": "revenue_growth", "sales growth": "revenue_growth",
              "sales growth percentage": "revenue_growth", "sales growth percent": "revenue_growth",
              "operating expenses": "operating_expenses",
              "expenses": (confirmed or {}).get("expense_type", "operating_expenses"),
              "expense": (confirmed or {}).get("expense_type", "operating_expenses"),
              "total expenses": "total_expenses", "total expense": "total_expenses"}.get(asked, asked)
    if metric == "profit":
        metric = "net_profit" if "operating_expenses" in measures else "gross_profit"
    period_text = (simple[2] or "").casefold()
    period = ("yearly" if "year" in period_text or period_text == "yoy" else
              "quarterly" if "quarter" in period_text or period_text == "qoq" else
              "monthly" if "month" in period_text or period_text == "mom" else None)
    if metric == "revenue_growth" and not period:
        return {
            "role": "financial_period",
            "options": ["monthly", "quarterly", "yearly"],
            "clarify": "What period should I use to calculate revenue growth: monthly, quarterly or yearly?",
        }
    try:
        return {
            "sql": build_financial_sql(schema, measures, metric, period, date_range=date_range),
            "explanation": "; ".join(
                part for part in (
                    "; ".join(f"{r}: {c['label']}" for r, c in measures.items()),
                    _financial_filter_explanation(measures),
                ) if part
            ),
            "financial_sources": {r: c["label"] for r, c in measures.items()},
            "financial_filters": _financial_filter_notes(measures),
            "financial_measures": measures,
            "financial_period": period,
            "financial_metric": metric,
            "financial_discount_treatment": (revenue_candidate or {}).get("discount_treatment", "not_applicable"),
        }
    except ValueError as error:
        return {"unsupported": str(error)}


def build_period_financial_sql(
    *, schema_name: str, table_name: str, date_column: str,
    revenue_expression: str, cogs_expression: str,
    operating_expense_expression: str, period: str = "monthly",
) -> str:
    """Build a period aggregate that preserves incomplete financial inputs.

    Expressions must be trusted compiler output, never raw user text. Identifiers
    are quoted here. If even one source row in a period has a NULL component,
    that period's corresponding measure is returned as NULL (not a partial sum).
    """
    if period not in PERIODS:
        raise ValueError(f"period must be one of {', '.join(PERIODS)}")
    table = f"{_quote(schema_name)}.{_quote(table_name)}"
    day = f"{_quote(date_column)}"
    bucket = f"date_trunc('{PERIODS[period]}', {day})"

    def complete_sum(expression):
        total = f"SUM({expression})"
        incomplete = f"COUNT(*) FILTER (WHERE ({expression}) IS NULL)"
        return f"CASE WHEN {incomplete} = 0 THEN {total} ELSE NULL::numeric END"

    revenue = complete_sum(revenue_expression)
    cogs = complete_sum(cogs_expression)
    opex = complete_sum(operating_expense_expression)
    gross = f"({revenue}) - ({cogs})"
    net = f"({gross}) - ({opex})"
    return f"""
SELECT {bucket} AS period_start,
       {revenue} AS revenue,
       {cogs} AS cogs,
       {gross} AS gross_profit,
       100.0 * ({gross}) / NULLIF(({revenue}), 0) AS gross_margin_pct,
       {opex} AS operating_expenses,
       {net} AS net_profit,
       100.0 * ({net}) / NULLIF(({revenue}), 0) AS net_margin_pct
FROM {table}
WHERE {day} IS NOT NULL
GROUP BY 1
ORDER BY 1
""".strip()
