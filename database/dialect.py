"""The few things that differ between PostgreSQL, MySQL, SQL Server and SQLite."""
from database.connection import engine

_NAMES = {"postgresql": ("postgres", "PostgreSQL"), "mysql": ("mysql", "MySQL"),
          "mariadb": ("mysql", "MariaDB"), "mssql": ("tsql", "Microsoft SQL Server (T-SQL)"),
          "sqlite": ("sqlite", "SQLite")}
SQLGLOT, LABEL = _NAMES.get(engine.dialect.name, _NAMES["postgresql"])


def quote(identifier) -> str:
    return engine.dialect.identifier_preparer.quote_identifier(str(identifier))
