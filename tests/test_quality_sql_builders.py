from analytics_tools.quality_rules import (
    invalid_date_count_sql, orphan_foreign_key_count_sql, numeric_outlier_count_sql
)

def test_invalid_date_sql_uses_safe_postgres_date_validation():
    sql = invalid_date_count_sql("public", "orders", "date text")
    assert "pg_input_is_valid" in sql
    assert "CURRENT_DATE" in sql
    assert '"date text"' in sql
    assert "COUNT(*)" in sql

def test_orphan_sql_uses_not_exists():
    sql = orphan_foreign_key_count_sql("public", "orders", "customer_id",
                                       "public", "customers", "id")
    assert "NOT EXISTS" in sql
    assert '"customer_id"' in sql and '"id"' in sql

def test_outlier_sql_uses_iqr_in_database():
    sql = numeric_outlier_count_sql("public", "orders", "amount")
    assert "percentile_cont(0.25)" in sql
    assert "percentile_cont(0.75)" in sql
    assert "1.5 * (q3 - q1)" in sql
    assert "COUNT(*)" in sql

def test_identifier_is_quoted_and_injection_safe():
    sql = orphan_foreign_key_count_sql("public", 'order"x', "parent_id",
                                       "public", "parents", "id")
    assert '"order""x"' in sql
