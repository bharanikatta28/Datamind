import os
import re

from agents.cte_scope import is_cte_reference
from database import dialect as db
import sqlglot
from sqlglot import exp
from sqlglot.errors import ParseError


def is_output_name_in_order_by(column) -> bool:
    """True for "SUM(x) AS total ... ORDER BY total": the name is the query's own.

    Only a bare ORDER BY item qualifies. PostgreSQL resolves that to the output
    column, so it can never reach a hidden table column."""
    ordered = column.parent
    if column.table or not isinstance(ordered, exp.Ordered):
        return False
    order = ordered.parent
    if not isinstance(order, exp.Order) or not isinstance(order.parent, exp.Select):
        return False
    name = column.name.casefold()
    return any(
        isinstance(item, exp.Alias) and item.alias.casefold() == name
        for item in order.parent.expressions
    )


class SQLValidationAgent:

    BLOCKED_FUNCTION_NAMES = {
        "pg_sleep",
        "pg_read_file",
        "pg_read_binary_file",
        "pg_ls_dir",
        "pg_stat_file",
        "pg_terminate_backend",
        "pg_cancel_backend",
        "pg_reload_conf",
        "pg_advisory_lock",
        "pg_advisory_xact_lock",
        "query_to_xml",
        "query_to_xml_and_xmlschema",
        "table_to_xml",
        "table_to_xml_and_xmlschema",
        "schema_to_xml",
        "schema_to_xml_and_xmlschema",
        "database_to_xml",
        "database_to_xml_and_xmlschema",
        "cursor_to_xml",
        "current_setting",
        "set_config",
        "nextval",
        "setval",
        "inet_client_addr",
        "lo_import",
        "lo_export",
        "dblink",
        "dblink_exec",
        "load_file",
        "sleep",
        "benchmark",
        "get_lock",
        "load_extension",
        "openrowset",
        "openquery",
        "opendatasource",
        "xp_cmdshell",
    }

    BLOCKED_FUNCTION_PREFIXES = ("pg_", "lo_", "dblink", "has_", "ts_stat", "version")

    # Explicitly allow a conservative set of PostgreSQL built-ins for normal
    # analytics. Unknown/user-defined functions are rejected by default: a
    # SELECT can still execute a VOLATILE function, so read-only transactions
    # alone are not a complete function-execution boundary. Trusted custom
    # functions can be added by an administrator through
    # DATAMIND_ALLOWED_SQL_FUNCTIONS.
    SAFE_FUNCTION_NAMES = {
        "abs", "age", "avg", "array_agg", "array_to_string", "bool_and", "bool_or",
        "btrim", "cardinality", "cast", "ceil", "ceiling", "char_length",
        "character_length", "coalesce", "concat", "concat_ws", "count",
        "date_part", "date_trunc", "date", "date_bin", "dense_rank",
        "div", "extract", "first_value", "floor", "format", "generate_series",
        "greatest", "json_agg", "json_build_object", "jsonb_agg",
        "jsonb_build_object", "last_value", "lag", "lead", "least",
        "length", "lower", "ltrim", "make_date", "make_interval",
        "make_timestamp", "max", "min", "mod", "nullif", "ntile",
        "now", "percent_rank", "percentile_cont", "percentile_disc",
        "power", "rank", "regexp_matches", "regexp_replace",
        "regexp_split_to_array", "replace", "round", "row_number",
        "row_to_json", "rtrim", "sign", "split_part", "sqrt", "stddev",
        "stddev_pop", "stddev_samp", "string_agg", "substr", "substring",
        "sum", "to_char", "to_date", "to_json", "to_jsonb",
        "to_timestamp", "trim", "trunc", "upper", "var_pop", "var_samp",
        "variance",
    }

    # Names the SQL parser gives to approved built-ins (to_char is read as
    # time_to_str, for example). Only honoured for functions the parser itself
    # recognises, never for a user function that happens to share the name.
    PARSER_FUNCTION_NAMES = {
        "current_date", "current_timestamp", "localtimestamp", "time_to_str",
        "str_to_date", "str_to_time", "group_concat", "date_from_parts",
        "j_s_o_n_array_agg",
    }

    BLOCKED_EXPRESSIONS = (
        exp.Insert,
        exp.Update,
        exp.Delete,
        exp.Drop,
        exp.Create,
        exp.Alter,
        exp.Command,
        exp.Merge,
        exp.TruncateTable,
        exp.Transaction,
        exp.Commit,
        exp.Rollback,
        exp.Set,
        exp.Use,
        exp.Copy,
        exp.Execute,
        exp.Lock,
        exp.Grant,
        exp.Revoke,
        exp.CurrentVersion,
    )

    def run(self, sql, schema=None):

        if not sql or not sql.strip():
            raise ValueError("SQL is empty")

        if len(sql) > 20000:
            raise ValueError("SQL is too long")

        lowered = sql.casefold()
        if "datamind_auth" in lowered or 'u&"' in lowered:
            raise ValueError("That part of the database is restricted.")
        # Schema-qualified function calls are restricted to pg_catalog. This
        # blocks a user-created function such as public.read_secret() from
        # bypassing the approved built-in function list by sharing a built-in name.
        for match in re.finditer(r"\b([a-z_][a-z0-9_$]*)\s*\.\s*([a-z_][a-z0-9_$]*)\s*\(", lowered):
            if match.group(1) != "pg_catalog":
                raise ValueError("Only approved pg_catalog functions may be schema-qualified.")

        try:
            statements = sqlglot.parse(
                sql,
                read=db.SQLGLOT
            )
        except ParseError as exc:
            raise ValueError(
                f"Invalid SQL syntax: {exc}"
            ) from exc

        if len(statements) != 1:
            raise ValueError(
                "Only one SQL statement is allowed"
            )

        tree = statements[0]

        if not isinstance(tree, exp.Query):
            raise ValueError(
                "Only read-only SELECT queries are allowed"
            )

        for node in tree.walk():

            if isinstance(node, self.BLOCKED_EXPRESSIONS):
                raise ValueError(
                    "Unsafe SQL operation detected"
                )

        if tree.args.get("into") is not None:
            raise ValueError(
                "SELECT INTO is not allowed"
            )

        for select in tree.find_all(exp.Select):
            if select.args.get("locks"):
                raise ValueError("Row-locking SELECT clauses are not allowed.")
            for expression in select.expressions:
                target = (
                    expression.this
                    if isinstance(expression, exp.Alias)
                    else expression
                )
                if isinstance(target, exp.Star):
                    raise ValueError("SELECT * is not allowed")
                if (
                    isinstance(target, exp.Column)
                    and (
                        target.name == "*"
                        or isinstance(target.this, exp.Star)
                    )
                ):
                    raise ValueError("SELECT * is not allowed")

        allowed_functions = set(self.SAFE_FUNCTION_NAMES)
        allowed_functions.update(
            item.strip().casefold()
            for item in __import__("os").getenv("DATAMIND_ALLOWED_SQL_FUNCTIONS", "").split(",")
            if item.strip()
        )
        for function in tree.find_all(exp.Func):
            # CASE and date_trunc are built-in syntax that sqlglot reports under
            # its own names. Matched by node type, so a user function that
            # happens to be called "case" or "timestamp_trunc" is still refused.
            if isinstance(function, (exp.Case, exp.If, exp.TimestampTrunc, exp.Connector)):
                continue
            # Anonymous functions expose the source identifier through .name;
            # known PostgreSQL functions expose their canonical name through sql_name().
            # Only unknown (anonymous) calls carry their name in .name. For a
            # known function .name is its argument, e.g. "NULL" in a cast.
            raw_name = function.name if isinstance(function, exp.Anonymous) else ""
            if not raw_name:
                try:
                    raw_name = function.sql_name()
                except Exception:
                    raw_name = ""
            name = str(raw_name or "").casefold()
            if name in self.BLOCKED_FUNCTION_NAMES or name.startswith(self.BLOCKED_FUNCTION_PREFIXES):
                raise ValueError(
                    f"Restricted SQL function '{name or 'unknown'}' is not allowed."
                )
            parser_known = (not isinstance(function, exp.Anonymous)
                            and name in self.PARSER_FUNCTION_NAMES)
            if not name or (name not in allowed_functions and not parser_known):
                raise ValueError(
                    f"SQL function '{name or 'unknown'}' is not in DataMind's approved built-in function list. "
                    "An administrator may add a trusted function through DATAMIND_ALLOWED_SQL_FUNCTIONS."
                )

        for star in tree.find_all(exp.Star):
            if not isinstance(star.parent, exp.Count):
                raise ValueError("SELECT * and table.* are not allowed")
        for alias in tree.find_all(exp.TableAlias):
            parent = alias.parent
            if alias.columns and (
                (isinstance(parent, exp.Table) and isinstance(parent.this, exp.Identifier))
                or (isinstance(parent, exp.Subquery) and not isinstance(parent.this, exp.Query))
            ):
                raise ValueError("Renaming a table's columns is not allowed.")

        joins = list(tree.find_all(exp.Join))
        subqueries = list(tree.find_all(exp.Subquery))
        if len(joins) > 10:
            raise ValueError("SQL query exceeds the maximum join complexity.")
        if len(subqueries) > 5:
            raise ValueError("SQL query exceeds the maximum subquery complexity.")

        if schema:
            cte_names = {
                cte.alias_or_name.casefold()
                for cte in tree.find_all(exp.CTE)
                if cte.alias_or_name
            }

            available_tables = {key.casefold(): key for key in schema}
            referenced_tables = []
            table_aliases = {}
            ambiguous_aliases = set()
            for table in tree.find_all(exp.Table):
                name = table.name.casefold()
                if is_cte_reference(table):
                    continue
                qualified = (
                    f"{table.db}.{table.name}".casefold()
                    if table.db
                    else name
                )
                matches = (
                    [qualified]
                    if table.db and qualified in available_tables
                    else (
                        []
                        if table.db
                        else [
                            key
                            for key in available_tables
                            if key == name
                            or key.rsplit(".", 1)[-1].casefold() == name
                        ]
                    )
                )
                if len(matches) != 1:
                    raise ValueError(
                        f"Table '{table.name}' is missing or ambiguous "
                        "in the connected schema."
                    )
                table_key = available_tables[matches[0]]
                if (schema[table_key].get("object_type") == "foreign_table"
                        and os.getenv("DATAMIND_ALLOW_FOREIGN_TABLES", "false").casefold() != "true"):
                    raise ValueError(
                        f"Foreign table '{table_key}' is disabled by DataMind policy. "
                        "An administrator must explicitly enable DATAMIND_ALLOW_FOREIGN_TABLES."
                    )
                if table_key not in referenced_tables:
                    referenced_tables.append(table_key)
                for alias in {name, table.alias_or_name.casefold()}:
                    existing = table_aliases.get(alias)
                    if existing is not None and existing != table_key:
                        ambiguous_aliases.add(alias)
                    else:
                        table_aliases[alias] = table_key

            table_columns = {
                table_key: {
                    str(column["name"]).casefold()
                    for column in schema[table_key].get("columns", [])
                }
                for table_key in referenced_tables
            }
            has_derived_sources = bool(
                cte_names or list(tree.find_all(exp.Subquery))
            )

            if any((join.method or "").upper() == "NATURAL" for join in joins):
                raise ValueError("NATURAL JOIN is not allowed; name the join columns.")
            visible = set().union(*table_columns.values()) if table_columns else set()
            for join in joins:
                # USING between CTEs joins their output names (e.g. period_start),
                # which are not table columns. Their bodies are checked above.
                select = join.parent
                source = select.args.get("from_") or select.args.get("from")
                sources = [source.this if source else None] + [j.this for j in select.args.get("joins") or []]
                if all(isinstance(item, exp.Table) and is_cte_reference(item) for item in sources):
                    continue
                for identifier in join.args.get("using") or []:
                    if identifier.name.casefold() not in visible:
                        raise ValueError(f"Column '{identifier.name}' is not available.")

            row_names = {}
            for table in tree.find_all(exp.Table):
                if not is_cte_reference(table):
                    key = table_aliases[table.name.casefold()]
                    row_names.setdefault(table.alias_or_name.casefold(), set()).add(key)
            known = set(table_aliases) | cte_names | {
                sub.alias.casefold() for sub in tree.find_all(exp.Subquery) if sub.alias
            }
            for column in tree.find_all(exp.Column):
                name = column.name.casefold()
                keys = row_names.get(name)
                if not keys:
                    continue
                qualifier = column.table.casefold()
                if qualifier:
                    whole_row = qualifier not in known
                else:
                    whole_row = not all(name in table_columns[key] for key in keys)
                if whole_row:
                    raise ValueError("Whole-row references are not allowed; list the columns.")

            for column in tree.find_all(exp.Column):
                if column.name.casefold() == "*" or is_output_name_in_order_by(column):
                    continue
                column_name = column.name.casefold()
                qualifier = column.table.casefold()
                if qualifier in cte_names and qualifier not in table_aliases:
                    continue
                if qualifier:
                    if qualifier in ambiguous_aliases:
                        raise ValueError(
                            f"Table qualifier '{column.table}' is ambiguous."
                        )
                    table_key = table_aliases.get(qualifier)
                    if table_key is None:
                        continue
                    if column_name not in table_columns[table_key]:
                        raise ValueError(
                            f"Column '{column.name}' is not available "
                            f"in '{table_key}'."
                        )
                elif not has_derived_sources:
                    matches = [
                        table_key
                        for table_key, columns in table_columns.items()
                        if column_name in columns
                    ]
                    if not matches:
                        raise ValueError(
                            f"Column '{column.name}' is not available "
                            "in the connected schema."
                        )
                    if len(matches) > 1:
                        raise ValueError(
                            f"Column '{column.name}' is ambiguous across "
                            "the referenced tables."
                        )

        return {
            "valid": True,
            "sql": tree.sql(dialect=db.SQLGLOT)
        }
