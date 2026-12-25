"""Explains a SELECT in plain English by reading its structure. No LLM, no data."""
import sqlglot
from sqlglot import exp


def _sql(node):
    return node.sql(dialect="postgres").replace('"', "")


def _explain_select(select, ctes):
    lines = []
    source = select.args.get("from_") or select.args.get("from")
    if source is not None:
        lines.append(f"Reads from {_sql(source.this)}.")
    for join in select.args.get("joins") or []:
        on = join.args.get("on")
        if on is not None:
            lines.append(f"Matches it with {_sql(join.this)} where {_sql(on)}"
                         + (" (rows without a match are kept)." if join.side else "."))
        else:
            lines.append(f"Combines it with {_sql(join.this)}.")
    where = select.args.get("where")
    if where is not None:
        lines.append(f"Keeps only rows where {_sql(where.this)}.")
    group = select.args.get("group")
    if group is not None:
        keys = []
        for key in group.expressions:
            if isinstance(key, exp.Literal) and key.is_int and 0 < int(key.this) <= len(select.expressions):
                key = select.expressions[int(key.this) - 1]
            keys.append(_sql(key))
        lines.append(f"Groups the rows by {', '.join(keys)}.")
    having = select.args.get("having")
    if having is not None:
        lines.append(f"Then keeps only groups where {_sql(having.this)}.")
    lines.append(f"Shows: {', '.join(_sql(e) for e in select.expressions)}.")
    order = select.args.get("order")
    if order is not None:
        lines.append("Sorts by " + ", ".join(
            _sql(o.this) + (" (largest first)" if o.args.get("desc") else "") for o in order.expressions) + ".")
    limit = select.args.get("limit")
    if limit is not None:
        lines.append(f"Returns at most {_sql(limit.expression)} rows.")
    return lines


def explain_sql(sql: str) -> str:
    try:
        tree = sqlglot.parse_one(sql, read="postgres")
    except sqlglot.errors.SqlglotError:
        return "I couldn't break that query into steps."
    with_ = tree.args.get("with_") or tree.args.get("with")
    lines = []
    for cte in with_.expressions if with_ else []:
        lines.append(f"First it builds a temporary result called {cte.alias_or_name}:")
        for select in [cte.this] if isinstance(cte.this, exp.Select) else cte.this.find_all(exp.Select):
            lines += [f"  - {line}" for line in _explain_select(select, ())]
    if isinstance(tree, exp.Select):
        if lines:
            lines.append("Then the final step:")
        lines += [f"- {line}" for line in _explain_select(tree, ())]
    else:
        lines.append("- It combines several SELECT results.")
    return "In plain English, the last query does this:\n" + "\n".join(lines)
