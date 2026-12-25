"""PostgreSQL-aware schema discovery.

Returns schema-qualified relation names and metadata for ordinary tables,
partitioned tables, views and materialized views. No application table names
are assumed; PostgreSQL's catalogs are the source of truth.
"""
import os
import time

from sqlalchemy import inspect, text
from database.connection import engine
from database.schema_embeddings import find_relevant_schema, invalidate_schema_index

_SCHEMA_CACHE = {"expires_at": 0, "schema": {}}
SCHEMA_CACHE_TTL_SECONDS = int(os.getenv("SCHEMA_CACHE_TTL_SECONDS", "300"))
_EXCLUDED_SCHEMAS = {"information_schema", "pg_catalog", "pg_toast", "datamind_auth"}


def invalidate_schema_cache():
    _SCHEMA_CACHE["expires_at"] = 0
    _SCHEMA_CACHE["schema"] = {}
    invalidate_schema_index()


def refresh_schema():
    invalidate_schema_cache()
    return discover_schema(force_refresh=True)


def _discover_postgres(connection):
    # pg_class/pg_namespace covers tables and views without relying on an
    # information_schema visibility quirk or a guessed application table.
    relations = connection.execute(text("""
        SELECT n.nspname AS schema_name, c.relname AS relation_name,
               c.relkind AS relation_kind
        FROM pg_catalog.pg_class AS c
        JOIN pg_catalog.pg_namespace AS n ON n.oid = c.relnamespace
        WHERE c.relkind IN ('r', 'p', 'v', 'm', 'f')
          AND n.nspname NOT IN ('information_schema', 'pg_catalog', 'pg_toast', 'datamind_auth')
        ORDER BY n.nspname, c.relname
    """)).mappings().all()
    discovered = {}
    for relation in relations:
        schema_name, relation_name = relation["schema_name"], relation["relation_name"]
        columns = connection.execute(text("""
            SELECT a.attname AS name,
                   pg_catalog.format_type(a.atttypid, a.atttypmod) AS data_type,
                   NOT a.attnotnull AS nullable,
                   a.attnum AS ordinal_position
            FROM pg_catalog.pg_attribute AS a
            JOIN pg_catalog.pg_class AS c ON c.oid = a.attrelid
            JOIN pg_catalog.pg_namespace AS n ON n.oid = c.relnamespace
            WHERE n.nspname = :schema_name AND c.relname = :relation_name
              AND a.attnum > 0 AND NOT a.attisdropped
            ORDER BY a.attnum
        """), {"schema_name": schema_name, "relation_name": relation_name}).mappings().all()
        keys = connection.execute(text("""
            SELECT array_agg(a.attname ORDER BY u.ordinality) AS columns
            FROM pg_catalog.pg_constraint AS con
            CROSS JOIN LATERAL unnest(con.conkey) WITH ORDINALITY AS u(attnum, ordinality)
            JOIN pg_catalog.pg_attribute AS a ON a.attrelid = con.conrelid AND a.attnum = u.attnum
            JOIN pg_catalog.pg_class AS c ON c.oid = con.conrelid
            JOIN pg_catalog.pg_namespace AS n ON n.oid = c.relnamespace
            WHERE con.contype = 'p' AND n.nspname = :schema_name AND c.relname = :relation_name
            GROUP BY con.oid
        """), {"schema_name": schema_name, "relation_name": relation_name}).scalar()
        foreign_keys = connection.execute(text("""
            SELECT array_agg(src.attname ORDER BY src_key.ordinality) AS columns,
                   ref_ns.nspname AS referred_schema, ref.relname AS referred_table,
                   array_agg(dst.attname ORDER BY src_key.ordinality) AS referred_columns
            FROM pg_catalog.pg_constraint con
            JOIN pg_catalog.pg_class tbl ON tbl.oid = con.conrelid
            JOIN pg_catalog.pg_namespace ns ON ns.oid = tbl.relnamespace
            JOIN pg_catalog.pg_class ref ON ref.oid = con.confrelid
            JOIN pg_catalog.pg_namespace ref_ns ON ref_ns.oid = ref.relnamespace
            CROSS JOIN LATERAL unnest(con.conkey) WITH ORDINALITY src_key(attnum, ordinality)
            JOIN LATERAL unnest(con.confkey) WITH ORDINALITY dst_key(attnum, ordinality)
              ON dst_key.ordinality = src_key.ordinality
            JOIN pg_catalog.pg_attribute src ON src.attrelid = tbl.oid AND src.attnum = src_key.attnum
            JOIN pg_catalog.pg_attribute dst ON dst.attrelid = ref.oid AND dst.attnum = dst_key.attnum
            WHERE con.contype = 'f' AND ns.nspname = :schema_name AND tbl.relname = :relation_name
            GROUP BY con.oid, ref_ns.nspname, ref.relname
        """), {"schema_name": schema_name, "relation_name": relation_name}).mappings().all()
        name = f"{schema_name}.{relation_name}"
        discovered[name] = {
            "columns": [{"name": c["name"], "type": c["data_type"],
                         "nullable": c["nullable"]} for c in columns],
            "primary_keys": list(keys or []),
            "foreign_keys": [{"columns": list(fk["columns"] or []),
                              "references": f"{fk['referred_schema']}.{fk['referred_table']}",
                              "referred_columns": list(fk["referred_columns"] or [])}
                             for fk in foreign_keys],
            "object_type": {"r": "table", "p": "partitioned_table", "v": "view",
                            "m": "materialized_view", "f": "foreign_table"}[relation["relation_kind"]],
        }
    return discovered


def discover_schema(force_refresh=False):
    now = time.monotonic()
    if not force_refresh and _SCHEMA_CACHE["schema"] and now < _SCHEMA_CACHE["expires_at"]:
        return _SCHEMA_CACHE["schema"]
    if engine.dialect.name == "postgresql":
        with engine.connect() as connection:
            database_schema = _discover_postgres(connection)
    else:
        inspector = inspect(engine)
        database_schema = {}
        schemas = [inspector.default_schema_name]
        for schema in schemas:
            for table in inspector.get_table_names(schema=schema):
                columns = inspector.get_columns(table, schema=schema)
                pks = inspector.get_pk_constraint(table, schema=schema)
                fks = inspector.get_foreign_keys(table, schema=schema)
                database_schema[f"{schema}.{table}"] = {
                    "columns": [{"name": c["name"], "type": str(c["type"]), "nullable": c["nullable"]} for c in columns],
                    "primary_keys": pks.get("constrained_columns", []),
                    "foreign_keys": [{"columns": fk.get("constrained_columns", []),
                                      "references": f"{fk.get('referred_schema') or schema}.{fk.get('referred_table')}",
                                      "referred_columns": fk.get("referred_columns", [])} for fk in fks],
                    "object_type": "table",
                }
            for view in inspector.get_view_names(schema=schema):
                columns = inspector.get_columns(view, schema=schema)
                database_schema[f"{schema}.{view}"] = {
                    "columns": [{"name": c["name"], "type": str(c["type"]), "nullable": c["nullable"]} for c in columns],
                    "primary_keys": [], "foreign_keys": [], "object_type": "view",
                }
    _SCHEMA_CACHE["schema"] = database_schema
    _SCHEMA_CACHE["expires_at"] = now + SCHEMA_CACHE_TTL_SECONDS
    return database_schema


def get_relevant_schema(question="", context="", full_schema=None, max_tables=8):
    schema = full_schema if full_schema is not None else discover_schema()
    return find_relevant_schema(schema, f"{question} {context}", limit=max_tables)
