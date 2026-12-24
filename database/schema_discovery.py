import os
import time

from sqlalchemy import inspect
from database.connection import engine
from database.schema_embeddings import (
    find_relevant_schema,
    invalidate_schema_index,
)


_SCHEMA_CACHE = {"expires_at": 0, "schema": {}}
SCHEMA_CACHE_TTL_SECONDS = int(
    os.getenv("SCHEMA_CACHE_TTL_SECONDS", "300")
)


def invalidate_schema_cache():
    _SCHEMA_CACHE["expires_at"] = 0
    _SCHEMA_CACHE["schema"] = {}
    invalidate_schema_index()


def refresh_schema():
    invalidate_schema_cache()
    engine.dispose()
    return discover_schema(force_refresh=True)


def discover_schema(force_refresh=False):
    now = time.monotonic()
    if (
        not force_refresh
        and _SCHEMA_CACHE["schema"]
        and now < _SCHEMA_CACHE["expires_at"]
    ):
        return _SCHEMA_CACHE["schema"]

    inspector = inspect(engine)
    database_schema = {}
    schemas = inspector.get_schema_names()
    excluded = {"information_schema", "pg_catalog", "pg_toast", "datamind_auth"}

    if engine.dialect.name != "postgresql":
        schemas = [inspector.default_schema_name]

    for schema in schemas:
        if schema in excluded:
            continue

        tables = inspector.get_table_names(schema=schema)
        for table in tables:
            columns = inspector.get_columns(table, schema=schema)
            primary_keys = inspector.get_pk_constraint(table, schema=schema)
            foreign_keys = inspector.get_foreign_keys(table, schema=schema)

            column_details = [
                {
                    "name": col["name"],
                    "type": str(col["type"]),
                    "nullable": col["nullable"],
                }
                for col in columns
            ]

            table_name = f"{schema}.{table}"
            database_schema[table_name] = {
                "columns": column_details,
                "primary_keys": primary_keys.get("constrained_columns", []),
                "foreign_keys": [
                    {
                        "columns": fk.get("constrained_columns", []),
                        "references": (
                            f"{fk.get('referred_schema') or schema}."
                            f"{fk.get('referred_table')}"
                        ),
                        "referred_columns": fk.get("referred_columns", []),
                    }
                    for fk in foreign_keys
                ],
            }

    _SCHEMA_CACHE["schema"] = database_schema
    _SCHEMA_CACHE["expires_at"] = now + SCHEMA_CACHE_TTL_SECONDS
    return database_schema


def get_relevant_schema(
    question="",
    context="",
    full_schema=None,
    max_tables=8,
):
    schema = full_schema if full_schema is not None else discover_schema()
    return find_relevant_schema(
        schema,
        f"{question} {context}",
        limit=max_tables,
    )