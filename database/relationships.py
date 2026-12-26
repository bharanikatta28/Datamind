"""Works with the keys PostgreSQL declares: which tables a join needs, and what
changed in the schema. Pure Python; table and column names come from the database."""
from collections import deque



def _quote_identifier(value):
    if not isinstance(value, str) or not value or "\x00" in value:
        raise ValueError("Invalid SQL identifier")
    return '"' + value.replace('"', '""') + '"'


def _quote_relation(value):
    return ".".join(_quote_identifier(part) for part in str(value).split(".", 1))


def _singular_table_token(table_name):
    token = str(table_name).rsplit(".", 1)[-1].casefold()
    token = token.replace("-", "_")
    if token.endswith("ies") and len(token) > 4:
        return token[:-3] + "y"
    if token.endswith("ses") and len(token) > 4:
        return token[:-2]
    if token.endswith("s") and not token.endswith("ss") and len(token) > 3:
        return token[:-1]
    return token


def infer_value_verified_relationships(schema, connection, max_relationships=100):
    """Infer only strongly named, value-validated relationships for imported tables.

    Spreadsheet imports commonly preserve ``order_id``/``customer_id`` values
    but cannot create PostgreSQL FOREIGN KEY constraints. This pass considers
    conventional ``<parent>_id`` columns, then verifies parent-key uniqueness
    and zero non-null child orphans using local read-only SQL. Guesses are kept
    separate from database-declared foreign keys.
    """
    from sqlalchemy import text

    inferred_count = 0
    for child_name, child_meta in schema.items():
        declared = child_meta.get("foreign_keys", [])
        already_linked = {str(column).casefold() for fk in declared for column in fk.get("columns", [])}
        inferred = list(child_meta.get("inferred_foreign_keys", []))
        already_inferred = {str(column).casefold() for fk in inferred for column in fk.get("columns", [])}
        for child_column in child_meta.get("columns", []):
            child_col = str(child_column.get("name", ""))
            child_folded = child_col.casefold()
            if not child_folded.endswith("_id") or child_folded in already_linked | already_inferred:
                continue
            parent_token = child_folded[:-3]
            parents = [
                name for name in schema
                if name != child_name and _singular_table_token(name) == parent_token
            ]
            if len(parents) != 1:
                continue
            parent_name = parents[0]
            parent_meta = schema[parent_name]
            parent_columns = {str(column.get("name", "")).casefold(): column
                              for column in parent_meta.get("columns", [])}
            if child_folded in parent_columns:
                parent_key = parent_columns[child_folded]
            elif "id" in parent_columns:
                parent_key = parent_columns["id"]
            else:
                primary_keys = [str(name).casefold() for name in parent_meta.get("primary_keys", [])]
                if len(primary_keys) == 1 and primary_keys[0] in parent_columns:
                    parent_key = parent_columns[primary_keys[0]]
                else:
                    continue
            parent_col = str(parent_key.get("name", ""))

            # If database metadata declares a primary key, only trust that key.
            primary_keys = {str(name).casefold() for name in parent_meta.get("primary_keys", [])}
            if primary_keys and parent_col.casefold() not in primary_keys:
                continue
            child_type = str(child_column.get("type", "")).casefold()
            parent_type = str(parent_key.get("type", "")).casefold()
            numeric_types = ("int", "numeric", "decimal", "serial", "real", "double")
            child_numeric = any(token in child_type for token in numeric_types)
            parent_numeric = any(token in parent_type for token in numeric_types)
            if child_numeric != parent_numeric:
                continue

            child_sql = _quote_relation(child_name)
            parent_sql = _quote_relation(parent_name)
            child_id_sql = _quote_identifier(child_col)
            parent_id_sql = _quote_identifier(parent_col)
            statement = text(f"""
                SELECT
                    EXISTS (SELECT 1 FROM {parent_sql}
                            GROUP BY {parent_id_sql} HAVING COUNT(*) > 1 LIMIT 1) AS duplicate_parent,
                    EXISTS (SELECT 1 FROM {child_sql} AS child
                            LEFT JOIN {parent_sql} AS parent
                              ON child.{child_id_sql} = parent.{parent_id_sql}
                            WHERE child.{child_id_sql} IS NOT NULL
                              AND parent.{parent_id_sql} IS NULL LIMIT 1) AS orphan_child,
                    EXISTS (SELECT 1 FROM {child_sql}
                            WHERE {child_id_sql} IS NOT NULL LIMIT 1) AS has_child_values
            """)
            try:
                row = connection.execute(statement).mappings().one()
            except Exception:
                continue
            if row["duplicate_parent"] or row["orphan_child"] or not row["has_child_values"]:
                continue
            inferred.append({
                "columns": [child_col],
                "references": parent_name,
                "referred_columns": [parent_col],
                "inferred": True,
                "validation": "unique_parent_and_zero_orphans",
            })
            already_inferred.add(child_folded)
            inferred_count += 1
            if inferred_count >= max_relationships:
                break
        child_meta["inferred_foreign_keys"] = inferred
        if inferred_count >= max_relationships:
            break
    return schema


def _graph(schema: dict) -> dict:
    links = {name: set() for name in schema}
    for name, details in schema.items():
        for key in [*details.get("foreign_keys", []), *details.get("inferred_foreign_keys", [])]:
            other = key.get("references")
            if other in links and other != name:
                links[name].add(other)
                links[other].add(name)
    return links


def _path(links, start, goals):
    """Shortest chain of related tables from start to any goal."""
    queue, seen = deque([[start]]), {start}
    while queue:
        path = queue.popleft()
        if path[-1] in goals:
            return path
        for nxt in sorted(links[path[-1]]):
            if nxt not in seen:
                seen.add(nxt)
                queue.append(path + [nxt])
    return []


def expand_for_joins(selected, schema: dict, limit: int = 12) -> list:
    """The selected tables, plus bridge tables between them, plus the tables they
    point to. "Sales by customer" needs the orders table even if nobody named it."""
    links = _graph(schema)
    chosen = [name for name in selected if name in schema]
    result = list(dict.fromkeys(chosen))
    connected = set(result[:1])
    for name in result[1:]:
        for step in _path(links, name, connected) or [name]:
            connected.add(step)
    result += sorted(connected - set(result))
    for name in list(result):
        for key in schema[name].get("foreign_keys", []):
            other = key.get("references")
            if other in schema and other not in result and len(result) < limit:
                result.append(other)
    return result


def schema_changes(old: dict, new: dict) -> list:
    """Plain sentences describing what differs between two discoveries."""
    changes = [f"Table added: {t}" for t in sorted(set(new) - set(old))]
    changes += [f"Table removed: {t}" for t in sorted(set(old) - set(new))]
    for table in sorted(set(old) & set(new)):
        before = {c["name"]: c["type"] for c in old[table].get("columns", [])}
        after = {c["name"]: c["type"] for c in new[table].get("columns", [])}
        changes += [f"Column added: {table}.{c}" for c in sorted(set(after) - set(before))]
        changes += [f"Column removed: {table}.{c}" for c in sorted(set(before) - set(after))]
        changes += [f"Type changed: {table}.{c} {before[c]} -> {after[c]}"
                    for c in sorted(set(before) & set(after)) if before[c] != after[c]]
        for label, field in (("Primary key", "primary_keys"), ("Foreign keys", "foreign_keys"),
                             ("Inferred relationships", "inferred_foreign_keys")):
            if old[table].get(field, []) != new[table].get(field, []):
                changes.append(f"{label} changed: {table}")
    return changes
