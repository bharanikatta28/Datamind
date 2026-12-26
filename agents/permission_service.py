from agents.cte_scope import is_cte_reference
from agents.validation_agent import is_output_name_in_order_by
from database import dialect as db
import os
import re
from sqlglot import exp
import sqlglot


class PermissionService:
    # Always hidden from natural-language query access. Add organization- and
    # jurisdiction-specific restrictions through DATAMIND_DENIED_COLUMNS too.
    DEFAULT_SENSITIVE_COLUMN_TOKENS = {
        "password", "passwd", "pwd", "secret", "secrets", "ssn",
        "aadhaar", "aadhar", "passport", "cvv", "pin_code_secure",
        "apikey", "accesskey", "privatekey", "clientsecret",
        "accesstoken", "refreshtoken", "sessiontoken", "pan",
        "email", "phone", "mobile", "address", "dob", "birthdate",
        "gender", "religion", "race", "ethnicity", "diagnosis", "medical",
        "salary", "payroll", "wage",
    }
    DEFAULT_SENSITIVE_COMBINATIONS = {
        ("api", "key"), ("private", "key"), ("client", "secret"),
        ("access", "token"), ("refresh", "token"), ("session", "token"),
        ("card", "number"), ("credit", "card"), ("bank", "account"),
        ("account", "number"), ("social", "security", "number"),
        ("tax", "id"), ("pan", "number"), ("e", "mail"),
        ("date", "of", "birth"), ("birth", "date"),
        ("customer", "name"), ("employee", "name"), ("full", "name"),
        ("first", "name"), ("last", "name"), ("contact", "name"),
        ("person", "name"),
    }

    @classmethod
    def _is_default_sensitive_column(cls, column_name):
        tokens = tuple(re.findall(r"[a-z0-9]+", str(column_name or "").casefold()))
        if not tokens:
            return False
        token_set = set(tokens)
        if token_set & cls.DEFAULT_SENSITIVE_COLUMN_TOKENS:
            return True
        return any(set(pattern).issubset(token_set) for pattern in cls.DEFAULT_SENSITIVE_COMBINATIONS)
    @staticmethod
    def _csv_setting(name):
        value = os.getenv(name, "")
        return {
            item.strip().casefold()
            for item in value.split(",")
            if item.strip()
        }

    def validate_read(self, sql, schema=None, user_id=None):
        denied_tables = self._csv_setting("DATAMIND_DENIED_TABLES")
        allowed_tables = self._csv_setting("DATAMIND_ALLOWED_TABLES")
        denied_columns = self._csv_setting("DATAMIND_DENIED_COLUMNS")
        allowed_columns = self._csv_setting("DATAMIND_ALLOWED_COLUMNS")

        try:
            tree = sqlglot.parse_one(sql, read=db.SQLGLOT)
        except Exception:
            return {
                "allowed": False,
                "reason": (
                    "The generated SQL could not be checked against "
                    "access policy."
                ),
            }
        referenced_tables = set()
        referenced_columns = set()
        table_aliases = {}

        for table in tree.find_all(exp.Table):
            if is_cte_reference(table):
                continue
            name = (
                f"{table.db}.{table.name}".casefold()
                if table.db
                else table.name.casefold()
            )
            short_name = table.name.casefold()
            referenced_tables.add(name)
            for alias in {table.alias_or_name.casefold(), short_name}:
                table_aliases[alias] = name

        for table in referenced_tables:
            short_name = table.rsplit(".", 1)[-1]
            if table in denied_tables or short_name in denied_tables:
                return {"allowed": False, "reason": f"Access to table '{table}' is denied."}
            if allowed_tables and table not in allowed_tables and short_name not in allowed_tables:
                return {"allowed": False, "reason": f"Access to table '{table}' is not allowed."}

        for column in tree.find_all(exp.Column):
            name = column.name.casefold()
            if self._is_default_sensitive_column(name):
                return {"allowed": False, "reason": "Access to a protected sensitive column is denied."}
            qualifier = column.table.casefold()
            table = table_aliases.get(qualifier, "")
            fully_qualified = f"{table}.{name}" if table else name
            referenced_columns.update((name, fully_qualified))

            if name in denied_columns or fully_qualified in denied_columns:
                return {
                    "allowed": False,
                    "reason": f"Access to column '{column.name}' is denied.",
                }
            if (allowed_columns and name not in allowed_columns and fully_qualified not in allowed_columns
                    and not is_output_name_in_order_by(column)):
                return {
                    "allowed": False,
                    "reason": f"Access to column '{column.name}' is not allowed.",
                }

        return {
            "allowed": True,
            "reason": "",
            "user_id": str(user_id) if user_id else "",
            "tables": sorted(referenced_tables),
            "columns": sorted(referenced_columns),
        }

    def filter_schema(self, schema):
        if not schema:
            return {}

        denied_tables = self._csv_setting("DATAMIND_DENIED_TABLES")
        allowed_tables = self._csv_setting("DATAMIND_ALLOWED_TABLES")
        denied_columns = self._csv_setting("DATAMIND_DENIED_COLUMNS")
        allowed_columns = self._csv_setting("DATAMIND_ALLOWED_COLUMNS")

        filtered = {}
        for table_name, details in schema.items():
            table_key = table_name.casefold()
            short_table = table_key.rsplit(".", 1)[-1]
            if table_key in denied_tables or short_table in denied_tables:
                continue
            if (
                allowed_tables
                and table_key not in allowed_tables
                and short_table not in allowed_tables
            ):
                continue

            allowed_cols = []
            for column in details.get("columns", []):
                col_name = str(column.get("name", "")).casefold()
                if self._is_default_sensitive_column(col_name):
                    continue
                fq_col = f"{table_key}.{col_name}"
                short_fq_col = f"{short_table}.{col_name}"
                if (
                    col_name in denied_columns
                    or fq_col in denied_columns
                    or short_fq_col in denied_columns
                ):
                    continue
                if (
                    allowed_columns
                    and col_name not in allowed_columns
                    and fq_col not in allowed_columns
                    and short_fq_col not in allowed_columns
                ):
                    continue
                allowed_cols.append(column)

            if details.get("columns") and not allowed_cols:
                continue

            allowed_col_names = {
                str(column.get("name", "")).casefold()
                for column in allowed_cols
            }
            filtered[table_name] = {
                **details,
                "columns": allowed_cols,
                "primary_keys": [
                    pk
                    for pk in details.get("primary_keys", [])
                    if str(pk).casefold() in allowed_col_names
                ],
                "foreign_keys": [
                    fk
                    for fk in details.get("foreign_keys", [])
                    if all(str(col).casefold() in allowed_col_names for col in fk.get("columns", []))
                    and (
                        str(fk.get("references", "")).casefold() not in denied_tables
                        and str(fk.get("references", "")).casefold().rsplit(".", 1)[-1] not in denied_tables
                        and (not allowed_tables
                             or str(fk.get("references", "")).casefold() in allowed_tables
                             or str(fk.get("references", "")).casefold().rsplit(".", 1)[-1] in allowed_tables)
                    )
                ],
                "inferred_foreign_keys": [
                    fk
                    for fk in details.get("inferred_foreign_keys", [])
                    if all(str(col).casefold() in allowed_col_names for col in fk.get("columns", []))
                    and (
                        str(fk.get("references", "")).casefold() not in denied_tables
                        and str(fk.get("references", "")).casefold().rsplit(".", 1)[-1] not in denied_tables
                        and (not allowed_tables
                             or str(fk.get("references", "")).casefold() in allowed_tables
                             or str(fk.get("references", "")).casefold().rsplit(".", 1)[-1] in allowed_tables)
                    )
                ],
            }
        return filtered

    def validate_write(self, plan, user_id=None):
        action = str(plan.get("action", "")).casefold()
        table = str(plan.get("table", "")).casefold()
        short_table = table.rsplit(".", 1)[-1]
        denied_tables = self._csv_setting("DATAMIND_DENIED_TABLES")
        allowed_tables = self._csv_setting("DATAMIND_ALLOWED_TABLES")
        denied_columns = self._csv_setting("DATAMIND_DENIED_COLUMNS")
        allowed_columns = self._csv_setting("DATAMIND_ALLOWED_COLUMNS")

        if table in denied_tables or short_table in denied_tables:
            return {"allowed": False, "reason": f"Changes to table '{table}' are denied."}
        if allowed_tables and table not in allowed_tables and short_table not in allowed_tables:
            return {"allowed": False, "reason": f"Changes to table '{table}' are not allowed."}

        columns_to_check = list(plan.get("values", {}).keys()) + [
            item.get("column")
            for item in plan.get("filters", [])
            if isinstance(item, dict)
        ]
        if plan.get("column"):
            columns_to_check.append(plan.get("column"))

        for column_name in columns_to_check:
            column_name = str(column_name).casefold()
            if self._is_default_sensitive_column(column_name):
                return {"allowed": False, "reason": "Changes to a protected sensitive column are denied."}
            fq_col = f"{table}.{column_name}"
            short_fq_col = f"{short_table}.{column_name}"
            if (
                column_name in denied_columns
                or fq_col in denied_columns
                or short_fq_col in denied_columns
            ):
                return {"allowed": False, "reason": f"Changes to column '{column_name}' are denied."}
            if (
                allowed_columns
                and column_name not in allowed_columns
                and fq_col not in allowed_columns
                and short_fq_col not in allowed_columns
            ):
                return {"allowed": False, "reason": f"Changes to column '{column_name}' are not allowed."}

        if action == "rename_column" and plan.get("new_column"):
            new_col = str(plan.get("new_column")).casefold()
            if (
                new_col in denied_columns
                or f"{table}.{new_col}" in denied_columns
                or f"{short_table}.{new_col}" in denied_columns
            ):
                return {"allowed": False, "reason": f"Renaming to restricted column '{new_col}' is denied."}

        if action == "rename_table" and plan.get("new_table"):
            new_name = str(plan.get("new_table")).casefold().rsplit(".", 1)[-1]
            prefix = f"{table.rsplit('.', 1)[0]}." if "." in table else ""
            names = {new_name, f"{prefix}{new_name}"}
            if names & denied_tables or (allowed_tables and not names & allowed_tables):
                return {"allowed": False, "reason": f"Renaming to restricted table '{new_name}' is not allowed."}

        if action == "drop_table":
            allow_drop = os.getenv("DATAMIND_ALLOW_DROP_TABLE", "true").casefold() == "true"
            if not allow_drop:
                return {"allowed": False, "reason": "DROP TABLE operations are disabled by policy."}

        return {
            "allowed": True,
            "reason": "",
            "user_id": str(user_id) if user_id else "",
        }
