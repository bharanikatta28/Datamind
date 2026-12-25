"""Works with the keys PostgreSQL declares: which tables a join needs, and what
changed in the schema. Pure Python; table and column names come from the database."""
from collections import deque


def _graph(schema: dict) -> dict:
    links = {name: set() for name in schema}
    for name, details in schema.items():
        for key in details.get("foreign_keys", []):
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
        for label, field in (("Primary key", "primary_keys"), ("Foreign keys", "foreign_keys")):
            if old[table].get(field, []) != new[table].get(field, []):
                changes.append(f"{label} changed: {table}")
    return changes
