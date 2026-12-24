from datetime import date, datetime, time
import hashlib
import hmac
import logging
import os
import re
from decimal import Decimal, InvalidOperation
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field
from sqlalchemy import MetaData, Table, func, select, create_engine, inspect, text
from sqlalchemy.schema import DropTable

from database.connection import engine

logger = logging.getLogger("datamind.audit")

WRITE_DATABASE_URL = os.getenv("WRITE_DATABASE_URL", "").strip()
write_engine = (
    create_engine(
        WRITE_DATABASE_URL,
        pool_pre_ping=True,
        pool_size=5,
        max_overflow=10,
        pool_recycle=1800,
    )
    if WRITE_DATABASE_URL
    else engine
)


WriteScalar = str | int | float | bool | None
FilterValue = WriteScalar | list[WriteScalar]


class WriteFilter(BaseModel):
    column: str
    operator: Literal[
        "eq",
        "neq",
        "gt",
        "gte",
        "lt",
        "lte",
        "contains",
        "in",
        "is_null",
        "is_not_null",
    ]
    value: FilterValue = None


class WritePlan(BaseModel):
    action: Literal["insert", "update", "delete", "rename_column", "rename_table", "drop_table"]
    table: str
    column: str | None = None
    new_column: str | None = None
    new_table: str | None = None
    values: dict[str, WriteScalar] = Field(default_factory=dict)
    filters: list[WriteFilter] = Field(default_factory=list)


def _normalize_new_column_name(column_name):
    normalized = str(column_name or "").strip()
    if not re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_]{0,62}", normalized):
        raise ValueError(
            "New column name must start with a letter or underscore and "
            "contain only letters, numbers, or underscores (max 63 characters)."
        )
    return normalized


def _normalize_new_table_name(table_name, schema_name):
    name = str(table_name or "").strip()
    if schema_name and name.casefold().startswith(f"{schema_name.casefold()}."):
        name = name[len(schema_name) + 1:]
    if not re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_]{0,62}", name):
        raise ValueError(
            "New table name must start with a letter or underscore and "
            "contain only letters, numbers, or underscores (max 63 characters)."
        )
    return name


def _resolve_table_key(requested_table, schema):
    exact_matches = [
        key for key in schema
        if key.casefold() == requested_table.casefold()
    ]
    if len(exact_matches) == 1:
        return exact_matches[0]

    table_matches = [
        key for key in schema
        if key.rsplit(".", 1)[-1].casefold() == requested_table.casefold()
    ]
    if len(table_matches) != 1:
        raise ValueError(
            f"Table '{requested_table}' is missing or ambiguous in the "
            "connected schema."
        )
    return table_matches[0]


def _resolve_column(column_name, table, table_key):
    matches = [
        column for column in table.columns
        if column.name.casefold() == column_name.casefold()
    ]
    if len(matches) != 1:
        raise ValueError(
            f"Column '{column_name}' is not available in '{table_key}'."
        )
    return matches[0]


def _coerce_value(column, value):
    if value is None:
        return None

    try:
        expected_type = column.type.python_type
    except (AttributeError, NotImplementedError):
        return value

    if expected_type is str:
        if isinstance(value, (dict, list)):
            raise ValueError(f"Value for '{column.name}' must be text.")
        return str(value)
    if expected_type is bool:
        if isinstance(value, bool):
            return value
        raise ValueError(f"Value for '{column.name}' must be true or false.")
    if expected_type is int:
        if isinstance(value, bool):
            raise ValueError(f"Value for '{column.name}' must be an integer.")
        if isinstance(value, float) and not value.is_integer():
            raise ValueError(f"Value for '{column.name}' must be an integer.")
        try:
            return int(value)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError(
                f"Value for '{column.name}' must be an integer."
            ) from exc
    if expected_type in (float, Decimal):
        if isinstance(value, bool):
            raise ValueError(f"Value for '{column.name}' must be numeric.")
        try:
            number = Decimal(str(value))
        except (InvalidOperation, TypeError, ValueError) as exc:
            raise ValueError(
                f"Value for '{column.name}' must be numeric."
            ) from exc
        return float(number) if expected_type is float else number
    if expected_type is datetime and isinstance(value, str):
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValueError(
                f"Value for '{column.name}' must be an ISO datetime."
            ) from exc
    if expected_type is date and isinstance(value, str):
        try:
            return date.fromisoformat(value)
        except ValueError as exc:
            raise ValueError(
                f"Value for '{column.name}' must be an ISO date."
            ) from exc
    if expected_type is time and isinstance(value, str):
        try:
            return time.fromisoformat(value)
        except ValueError as exc:
            raise ValueError(
                f"Value for '{column.name}' must be an ISO time."
            ) from exc
    if expected_type is UUID and isinstance(value, str):
        try:
            return UUID(value)
        except ValueError as exc:
            raise ValueError(
                f"Value for '{column.name}' must be a UUID."
            ) from exc

    if isinstance(value, expected_type):
        return value
    raise ValueError(
        f"Value for '{column.name}' does not match its database type."
    )


def _build_statement(plan, schema, bind):
    plan = WritePlan.model_validate(plan)
    table_key = _resolve_table_key(plan.table, schema)
    if "." in table_key:
        schema_name, table_name = table_key.rsplit(".", 1)
    else:
        schema_name, table_name = None, table_key
    table = Table(
        table_name,
        MetaData(),
        schema=schema_name,
        autoload_with=bind,
    )

    if plan.action == "drop_table" and (
        plan.values or plan.filters or plan.column or plan.new_column
    ):
        raise ValueError(
            "Drop table accepts only a table name, not values or filters."
        )

    if plan.action == "rename_table":
        if plan.values or plan.filters or plan.column or plan.new_column:
            raise ValueError("Rename table accepts only table and new_table.")
        target_name = _normalize_new_table_name(plan.new_table, schema_name)
        if target_name.casefold() == table_name.casefold():
            raise ValueError(f"Table '{table_key}' is already named '{target_name}'.")
        inspector = inspect(bind)
        existing_names = {
            name.casefold()
            for name in (
                inspector.get_table_names(schema=schema_name)
                + inspector.get_view_names(schema=schema_name)
            )
        }
        if target_name.casefold() in existing_names:
            raise ValueError(f"'{target_name}' already exists. Choose another name.")
        preparer = bind.dialect.identifier_preparer
        ddl_statement = text(
            f"ALTER TABLE {preparer.format_table(table)} "
            f"RENAME TO {preparer.quote_identifier(target_name)}"
        )
        return ddl_statement, table, [], table_key

    if plan.action == "rename_column":
        if plan.values or plan.filters:
            raise ValueError(
                "Rename column accepts only table, column, and new_column, "
                "not values or filters."
            )
        if not plan.column or not plan.new_column:
            raise ValueError(
                "Rename column requires both the current column name and the "
                "new column name."
            )
        source_column = _resolve_column(plan.column, table, table_key)
        target_name = _normalize_new_column_name(plan.new_column)
        existing_names = {col.name.casefold() for col in table.columns}
        if target_name.casefold() == source_column.name.casefold():
            raise ValueError(
                f"Column '{source_column.name}' is already named '{target_name}'."
            )
        if target_name.casefold() in existing_names:
            raise ValueError(
                f"Column '{target_name}' already exists in '{table_key}'."
            )
        preparer = bind.dialect.identifier_preparer
        quoted_table = preparer.format_table(table)
        quoted_source = preparer.quote_identifier(source_column.name)
        quoted_target = preparer.quote_identifier(target_name)
        ddl_statement = text(
            f"ALTER TABLE {quoted_table} "
            f"RENAME COLUMN {quoted_source} TO {quoted_target}"
        )
        return ddl_statement, table, [], table_key

    values = {}
    for column_name, value in plan.values.items():
        column = _resolve_column(column_name, table, table_key)
        if column.computed is not None or column.identity is not None:
            raise ValueError(
                f"Generated column '{column.name}' cannot be written."
            )
        if value is None and not column.nullable:
            raise ValueError(
                f"Column '{column.name}' does not allow null values."
            )
        values[column.name] = _coerce_value(column, value)

    conditions = []
    for item in plan.filters:
        column = _resolve_column(item.column, table, table_key)
        operator = item.operator
        value = item.value

        if operator in {"is_null", "is_not_null"}:
            if value is not None:
                raise ValueError(
                    f"Filter '{operator}' must not include a value."
                )
            conditions.append(
                column.is_(None)
                if operator == "is_null"
                else column.is_not(None)
            )
        elif operator == "in":
            if not isinstance(value, list) or not value or len(value) > 100:
                raise ValueError(
                    "An 'in' filter needs between 1 and 100 values."
                )
            if any(item_value is None for item_value in value):
                raise ValueError(
                    "An 'in' filter cannot contain null; use 'is_null'."
                )
            conditions.append(
                column.in_([
                    _coerce_value(column, item_value)
                    for item_value in value
                ])
            )
        elif operator == "contains":
            if not isinstance(value, str):
                raise ValueError(
                    "A 'contains' filter needs a text value."
                )
            try:
                is_text = column.type.python_type is str
            except (AttributeError, NotImplementedError):
                is_text = False
            if not is_text:
                raise ValueError(
                    f"'contains' can only filter text columns, not "
                    f"'{column.name}'."
                )
            escaped = (
                value.replace("\\", "\\\\")
                .replace("%", "\\%")
                .replace("_", "\\_")
            )
            conditions.append(column.ilike(f"%{escaped}%", escape="\\"))
        else:
            typed_value = _coerce_value(column, value)
            if typed_value is None:
                if operator == "eq":
                    conditions.append(column.is_(None))
                    continue
                if operator == "neq":
                    conditions.append(column.is_not(None))
                    continue
                raise ValueError(
                    f"Filter '{operator}' cannot compare '{column.name}' "
                    "to null."
                )
            comparisons = {
                "eq": lambda: column == typed_value,
                "neq": lambda: column != typed_value,
                "gt": lambda: column > typed_value,
                "gte": lambda: column >= typed_value,
                "lt": lambda: column < typed_value,
                "lte": lambda: column <= typed_value,
            }
            conditions.append(comparisons[operator]())

    if plan.action == "drop_table":
        statement = DropTable(table)
    elif plan.action == "insert":
        if not values or conditions:
            raise ValueError(
                "Insert needs values and cannot have row filters."
            )
        statement = table.insert().values(values)
    elif plan.action == "update":
        if not values or not conditions:
            raise ValueError(
                "Update needs values and at least one row filter."
            )
        statement = table.update().where(*conditions).values(values)
    else:
        if values or not conditions:
            raise ValueError(
                "Delete needs at least one row filter and cannot have values."
            )
        statement = table.delete().where(*conditions)

    return statement, table, conditions, table_key


def _set_statement_timeout(connection, bind):
    if bind.dialect.name == "postgresql":
        connection.exec_driver_sql(
            "SET LOCAL statement_timeout = '30s'"
        )


def hash_sql(sql):
    return hashlib.sha256(str(sql or "").encode("utf-8")).hexdigest()


def prepare_write_operation(
    plan,
    schema,
    bind=write_engine,
    expected_action=None,
    include_row_count=True,
):
    plan = WritePlan.model_validate(plan)
    if expected_action and plan.action != expected_action:
        raise ValueError(
            "The proposed write action does not match the requested action."
        )

    statement, table, conditions, table_key = _build_statement(
        plan,
        schema,
        bind,
    )
    compiled = statement.compile(
        dialect=bind.dialect,
        compile_kwargs={"literal_binds": True},
    )

    if not include_row_count or plan.action in {"drop_table", "rename_column", "rename_table"}:
        estimated_rows = None
    elif plan.action == "insert":
        estimated_rows = 1
    else:
        count_statement = (
            select(func.count())
            .select_from(table)
            .where(*conditions)
        )
        with bind.connect() as connection:
            with connection.begin():
                _set_statement_timeout(connection, bind)
                estimated_rows = connection.execute(
                    count_statement
                ).scalar_one()

    compiled_sql = str(compiled)
    preview = {
        "action": plan.action,
        "table": table_key,
        "sql": compiled_sql,
        "sql_hash": hash_sql(compiled_sql),
        "estimated_rows": (
            int(estimated_rows) if estimated_rows is not None else None
        ),
    }
    if plan.action == "rename_column":
        preview["column"] = _resolve_column(
            plan.column,
            table,
            table_key,
        ).name
        preview["new_column"] = _normalize_new_column_name(plan.new_column)
    if plan.action == "rename_table":
        schema_name = table_key.rsplit(".", 1)[0] if "." in table_key else None
        preview["new_table"] = _normalize_new_table_name(plan.new_table, schema_name)
    return preview


def execute_write_operation(
    plan,
    schema,
    bind=write_engine,
    expected_action=None,
    expected_sql_hash=None,
):
    plan = WritePlan.model_validate(plan)
    if expected_action and plan.action != expected_action:
        raise ValueError(
            "The approved write action does not match the requested action."
        )

    statement, _, _, table_key = _build_statement(plan, schema, bind)
    if expected_sql_hash is not None:
        compiled = statement.compile(
            dialect=bind.dialect,
            compile_kwargs={"literal_binds": True},
        )
        actual_hash = hash_sql(str(compiled))
        if not hmac.compare_digest(actual_hash, str(expected_sql_hash)):
            raise RuntimeError(
                "The approved operation changed after approval. "
                "No database changes were made."
            )

    with bind.begin() as connection:
        _set_statement_timeout(connection, bind)
        result = connection.execute(statement)
        affected_rows = result.rowcount
    audit_result = {
        "action": plan.action,
        "table": table_key,
        "affected_rows": (
            int(affected_rows)
            if (
                plan.action not in {"drop_table", "rename_column", "rename_table"}
                and affected_rows is not None
                and affected_rows >= 0
            )
            else None
        ),
    }
    logger.info(
        "Approved database operation executed: action=%s table=%s affected_rows=%s",
        audit_result["action"],
        audit_result["table"],
        audit_result["affected_rows"],
    )
    if plan.action in {"drop_table", "rename_column", "rename_table"}:
        from database.schema_discovery import refresh_schema

        if bind is not engine and bind.url.database not in (None, "", ":memory:"):
            bind.dispose()
        refresh_schema()
    return audit_result