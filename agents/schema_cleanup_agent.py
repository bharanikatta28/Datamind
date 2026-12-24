"""Agent that deletes tables and keeps the schema in sync.

Put this file in your `agents/` folder.

Flow for every request:
  1. Read the live schema from the database (fresh, not cached).
  2. Check each table is visible to the agent and allowed by PermissionService.
  3. DROP the tables in one transaction (all succeed or none are dropped).
  4. Clear every schema cache / embedding index and re-read the schema, so
     the Schema Table and the other agents no longer see the deleted tables.
"""
import logging

from sqlalchemy import text

from agents.permission_service import PermissionService
from database.connection import engine
from database.schema_discovery import refresh_schema
from database.write_operations import write_engine

logger = logging.getLogger(__name__)

MAX_TABLES_PER_REQUEST = 50
LOCK_TIMEOUT = "5s"


def _quote(identifier):
    return '"' + str(identifier).replace('"', '""') + '"'


def _serialize(schema):
    return [
        {
            "name": table_name,
            "columns": [
                {
                    "name": column["name"],
                    "type": column["type"],
                    "nullable": column["nullable"],
                }
                for column in details["columns"]
            ],
        }
        for table_name, details in sorted(schema.items())
    ]


class SchemaCleanupAgent:
    def __init__(self, permission_service=None):
        self.permission_service = permission_service or PermissionService()

    def drop_tables(self, tables, cascade=False, user_id=None):
        requested = []
        for table in tables or []:
            name = str(table).strip()
            if name and name not in requested:
                requested.append(name)
        if not requested:
            raise ValueError("Choose at least one table to delete.")
        if len(requested) > MAX_TABLES_PER_REQUEST:
            raise ValueError(
                f"You can delete at most {MAX_TABLES_PER_REQUEST} tables at once."
            )

        live_schema = self.permission_service.filter_schema(refresh_schema())

        to_drop, skipped = [], []
        for name in requested:
            if name not in live_schema:
                skipped.append(
                    {
                        "table": name,
                        "reason": "Table was not found or is not accessible.",
                    }
                )
                continue
            permission = self.permission_service.validate_write(
                {"action": "drop_table", "table": name},
                user_id=user_id,
            )
            if not permission["allowed"]:
                skipped.append({"table": name, "reason": permission["reason"]})
                continue
            to_drop.append(name)

        if not to_drop:
            reason = "; ".join(item["reason"] for item in skipped)
            raise ValueError(f"Nothing was deleted. {reason}")

        suffix = " CASCADE" if cascade else ""
        quoted_names = [
            ".".join(_quote(part) for part in name.split(".", 1))
            for name in to_drop
        ]
        if write_engine.dialect.name == "postgresql":
            statements = [f"DROP TABLE {', '.join(quoted_names)}{suffix}"]
        else:
            statements = [f"DROP TABLE {quoted}{suffix}" for quoted in quoted_names]
        try:
            with write_engine.begin() as connection:
                if write_engine.dialect.name == "postgresql":
                    connection.execute(
                        text(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'")
                    )
                for statement in statements:
                    connection.execute(text(statement))
        except Exception as exc:
            logger.exception("Could not drop tables: %s", to_drop)
            detail = str(getattr(exc, "orig", exc)).strip().splitlines()[0]
            raise ValueError(
                f"Nothing was deleted. The database refused the change: {detail}"
            ) from exc

        logger.info("Dropped tables %s (cascade=%s)", to_drop, cascade)

        if write_engine is not engine:
            write_engine.dispose()
        remaining = self.permission_service.filter_schema(refresh_schema())

        return {
            "dropped": to_drop,
            "skipped": skipped,
            "tables": _serialize(remaining),
        }
