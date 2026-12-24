from sqlglot import exp


def is_cte_reference(table) -> bool:
    """True only when this table name really means a CTE that is in scope.

    A CTE must not hide a real table that has a schema prefix, or the table of
    the same name read inside the CTE's own body."""
    if table.db or table.catalog:
        return False
    name = table.name.casefold()
    child, node = table, table.parent
    while node is not None:
        if isinstance(node, exp.With):
            ctes = node.expressions
            position = next((i for i, cte in enumerate(ctes) if cte is child), None)
            if position is not None:
                visible = ctes[:position + bool(node.args.get("recursive"))]
                if any(cte.alias_or_name.casefold() == name for cte in visible):
                    return True
        else:
            clause = node.args.get("with_") or node.args.get("with")
            if clause is not None and clause is not child:
                if any(cte.alias_or_name.casefold() == name for cte in clause.expressions):
                    return True
        child, node = node, node.parent
    return False
