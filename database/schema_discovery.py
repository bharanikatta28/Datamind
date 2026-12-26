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
_EXCLUDED_SCHEMAS = {"information_schema", "pg_catalog", "pg_toast", "datamind_auth", "datamind_internal"}


def _excluded_schemas():
    excluded = set(_EXCLUDED_SCHEMAS)
    checkpoint_schema = os.getenv("DATAMIND_CHECKPOINT_SCHEMA", "datamind_internal").strip()
    if checkpoint_schema:
        excluded.add(checkpoint_schema)
    excluded.update(
        value.strip() for value in os.getenv("DATAMIND_EXCLUDED_SCHEMAS", "").split(",")
        if value.strip()
    )
    return sorted(excluded)


def invalidate_schema_cache():
    _SCHEMA_CACHE["expires_at"] = 0
    _SCHEMA_CACHE["schema"] = {}
    invalidate_schema_index()


def refresh_schema():
    invalidate_schema_cache()
    return discover_schema(force_refresh=True)


def _discover_postgres(connection):
    """Batch PostgreSQL catalog reads instead of querying once per table.

    The catalog is read in four bounded statements: relations, columns,
    primary keys and foreign keys. This keeps discovery dynamic across schemas
    while avoiding the previous 1 + 3N round trips for N tables.
    """
    excluded = _excluded_schemas()
    placeholders = ", ".join(f":excluded_{index}" for index in range(len(excluded)))
    params = {f"excluded_{index}": name for index, name in enumerate(excluded)}
    relations = connection.execute(text(f"""
        SELECT n.nspname AS schema_name, c.relname AS relation_name,
               c.oid AS relation_oid, c.relkind AS relation_kind
        FROM pg_catalog.pg_class AS c
        JOIN pg_catalog.pg_namespace AS n ON n.oid = c.relnamespace
        WHERE c.relkind IN ('r', 'p', 'v', 'm', 'f')
          AND n.nspname NOT IN ({placeholders})
        ORDER BY n.nspname, c.relname
    """), params).mappings().all()
    if not relations:
        return {}

    columns = connection.execute(text(f"""
        SELECT n.nspname AS schema_name, c.relname AS relation_name,
               a.attname AS name,
               pg_catalog.format_type(a.atttypid, a.atttypmod) AS data_type,
               NOT a.attnotnull AS nullable, a.attnum AS ordinal_position
        FROM pg_catalog.pg_attribute AS a
        JOIN pg_catalog.pg_class AS c ON c.oid = a.attrelid
        JOIN pg_catalog.pg_namespace AS n ON n.oid = c.relnamespace
        WHERE c.relkind IN ('r', 'p', 'v', 'm', 'f')
          AND n.nspname NOT IN ({placeholders})
          AND a.attnum > 0 AND NOT a.attisdropped
        ORDER BY n.nspname, c.relname, a.attnum
    """), params).mappings().all()

    primary_keys = connection.execute(text(f"""
        SELECT n.nspname AS schema_name, tbl.relname AS relation_name,
               array_agg(att.attname ORDER BY key_col.ordinality) AS columns
        FROM pg_catalog.pg_constraint AS con
        JOIN pg_catalog.pg_class AS tbl ON tbl.oid = con.conrelid
        JOIN pg_catalog.pg_namespace AS n ON n.oid = tbl.relnamespace
        CROSS JOIN LATERAL unnest(con.conkey) WITH ORDINALITY AS key_col(attnum, ordinality)
        JOIN pg_catalog.pg_attribute AS att
          ON att.attrelid = tbl.oid AND att.attnum = key_col.attnum
        WHERE con.contype = 'p' AND n.nspname NOT IN ({placeholders})
        GROUP BY n.nspname, tbl.relname
    """), params).mappings().all()

    foreign_keys = connection.execute(text(f"""
        SELECT ns.nspname AS schema_name, tbl.relname AS relation_name,
               array_agg(src.attname ORDER BY src_key.ordinality) AS columns,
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
        WHERE con.contype = 'f' AND ns.nspname NOT IN ({placeholders})
        GROUP BY ns.nspname, tbl.relname, ref_ns.nspname, ref.relname, con.oid
        ORDER BY ns.nspname, tbl.relname, ref_ns.nspname, ref.relname
    """), params).mappings().all()

    discovered = {}
    for relation in relations:
        name = f"{relation['schema_name']}.{relation['relation_name']}"
        discovered[name] = {
            "columns": [], "primary_keys": [], "foreign_keys": [],
            "object_type": {"r": "table", "p": "partitioned_table", "v": "view",
                            "m": "materialized_view", "f": "foreign_table"}[relation["relation_kind"]],
        }
    for column in columns:
        name = f"{column['schema_name']}.{column['relation_name']}"
        if name in discovered:
            discovered[name]["columns"].append({
                "name": column["name"], "type": column["data_type"],
                "nullable": column["nullable"],
            })
    for key in primary_keys:
        name = f"{key['schema_name']}.{key['relation_name']}"
        if name in discovered:
            discovered[name]["primary_keys"] = list(key["columns"] or [])
    for key in foreign_keys:
        name = f"{key['schema_name']}.{key['relation_name']}"
        if name in discovered:
            discovered[name]["foreign_keys"].append({
                "columns": list(key["columns"] or []),
                "references": f"{key['referred_schema']}.{key['referred_table']}",
                "referred_columns": list(key["referred_columns"] or []),
            })
    return discovered


def discover_schema(force_refresh=False):
    now = time.monotonic()
    if not force_refresh and _SCHEMA_CACHE["schema"] and now < _SCHEMA_CACHE["expires_at"]:
        return _SCHEMA_CACHE["schema"]
    if engine.dialect.name == "postgresql":
        with engine.connect() as connection:
            connection.exec_driver_sql("SET TRANSACTION READ ONLY")
            connection.exec_driver_sql("SET LOCAL statement_timeout = '8s'")
            database_schema = _discover_postgres(connection)
            from database.relationships import infer_value_verified_relationships
            database_schema = infer_value_verified_relationships(database_schema, connection)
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
        with engine.connect() as connection:
            from database.relationships import infer_value_verified_relationships
            database_schema = infer_value_verified_relationships(database_schema, connection)
    _SCHEMA_CACHE["schema"] = database_schema
    _SCHEMA_CACHE["expires_at"] = now + SCHEMA_CACHE_TTL_SECONDS
    return database_schema


def get_relevant_schema(question="", context="", full_schema=None, max_tables=8):
    schema = full_schema if full_schema is not None else discover_schema()
    return find_relevant_schema(schema, f"{question} {context}", limit=max_tables)
