from sqlalchemy import text
import os
import re
from sqlalchemy import create_engine
from database.connection import engine


READ_ONLY_DATABASE_URL = os.getenv("READ_ONLY_DATABASE_URL", "").strip()
read_only_engine = (
    create_engine(
        READ_ONLY_DATABASE_URL,
        pool_pre_ping=True,
        pool_size=5,
        max_overflow=10,
        pool_recycle=1800,
    )
    if READ_ONLY_DATABASE_URL
    else engine
)


def _make_read_only(conn, name):
    """Returns SQL that undoes the setting before the connection is reused."""
    if name == "postgresql":
        conn.exec_driver_sql("SET TRANSACTION READ ONLY")
        conn.exec_driver_sql("SET LOCAL statement_timeout = '30s'")
    elif name in ("mysql", "mariadb"):
        maria = conn.dialect.is_mariadb
        conn.exec_driver_sql("SET SESSION max_statement_time = 30" if maria
                             else "SET SESSION max_execution_time = 30000")
        conn.exec_driver_sql("SET SESSION TRANSACTION READ ONLY")
        conn.commit()
        return "SET SESSION TRANSACTION READ WRITE"
    elif name == "sqlite":
        conn.exec_driver_sql("PRAGMA query_only = ON")
        return "PRAGMA query_only = OFF"
    return None


def max_result_rows() -> int:
    """Most rows one query may load into memory."""
    try:
        value = int(os.getenv("DATAMIND_MAX_RESULT_ROWS", "50000"))
        return max(1, min(value, 500000))
    except ValueError:
        return 50000


def execute_query(sql):
    try:
        with read_only_engine.connect() as conn:
            undo = _make_read_only(conn, read_only_engine.dialect.name)
            try:
                # A colon inside a value such as 'a :b' is not a parameter.
                result = conn.execution_options(stream_results=True).execute(text(re.sub(r"(?<![:\w\\]):(?=\w)", r"\\:", sql)))
                columns = list(result.keys())
                limit = max_result_rows()
                fetched = result.fetchmany(limit + 1)
                records = [dict(zip(columns, row)) for row in fetched[:limit]]
            finally:
                conn.rollback()
                if undo:
                    conn.exec_driver_sql(undo)
                    conn.commit()
            return {"columns": columns, "rows": records, "row_count": len(records),
                    "truncated": len(fetched) > limit}
    except Exception as e:
        raise RuntimeError(f"Query execution failed: {e}")
