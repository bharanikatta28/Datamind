"""Run from your project root:  python check_schema.py

Shows which database the app connects to, the tables that really exist
there, and what the app's schema discovery (the Schema Table) returns.
"""
from sqlalchemy import text

from database.connection import engine
from database.schema_discovery import refresh_schema


def main():
    url = engine.url
    print(f"App connection : host={url.host} port={url.port} database={url.database}")

    with engine.connect() as conn:
        db, port, started = conn.execute(
            text(
                "SELECT current_database(), inet_server_port(), "
                "pg_postmaster_start_time()"
            )
        ).one()
        print(f"Server says    : database={db} port={port} started={started}")

        rows = conn.execute(
            text(
                "SELECT table_schema, table_name, table_type "
                "FROM information_schema.tables "
                "WHERE table_schema NOT IN "
                "('pg_catalog', 'information_schema', 'pg_toast') "
                "ORDER BY 1, 2"
            )
        ).all()

    print("\nTables that really exist in this database:")
    if not rows:
        print("  (none)")
    for schema, name, kind in rows:
        print(f"  {schema}.{name}  [{kind}]")

    discovered = sorted(refresh_schema())
    print("\nTables returned by the app's schema discovery:")
    if not discovered:
        print("  (none)")
    for name in discovered:
        print(f"  {name}")

    real = {f"{s}.{n}" for s, n, k in rows if k == "BASE TABLE"}
    app = set(discovered)
    print()
    if real == app:
        print("MATCH: the app shows exactly what is in the database.")
        print("If your database tool shows something different, it is connected")
        print("to a different server/database, or has uncommitted changes.")
    else:
        print("MISMATCH")
        print("  Only in database :", sorted(real - app) or "-")
        print("  Only in the app  :", sorted(app - real) or "-")


if __name__ == "__main__":
    main()
