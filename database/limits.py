"""Row limits and paging, so a large table is never pulled into memory whole."""
import os

DEFAULT_MAX_ROWS = 10_000
MAX_PAGE_SIZE = 1_000


def max_rows() -> int:
    try:
        value = int(os.getenv("DATAMIND_MAX_ROWS", str(DEFAULT_MAX_ROWS)))
    except ValueError:
        value = DEFAULT_MAX_ROWS
    return max(1, min(value, 500_000))


def count_sql(sql: str) -> str:
    """How many rows a SELECT would return. The newline ends any trailing comment."""
    return f"SELECT COUNT(*) FROM ({sql.strip().rstrip(';')}\n) AS datamind_count"


def _quote(name: str) -> str:
    return '"' + str(name).replace('"', '""').replace(":", r"\:") + '"'


def page_sql(table: str, columns: list, order_by: list, page: int, page_size: int) -> str:
    """One page of a table in a stable order (the primary key when there is one)."""
    page, page_size = max(1, int(page)), max(1, min(int(page_size), MAX_PAGE_SIZE))
    target = ".".join(_quote(p) for p in table.split(".", 1))
    # Without a key, ctid is PostgreSQL's row address: stable while the table is unchanged.
    order = ", ".join(_quote(c) for c in order_by) or "ctid"
    return (f"SELECT {', '.join(_quote(c) for c in columns)} FROM {target} "
            f"ORDER BY {order} LIMIT {page_size} OFFSET {(page - 1) * page_size}")
