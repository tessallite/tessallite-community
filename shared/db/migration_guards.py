"""PostgreSQL upgrade guards for DDL without an IF NOT EXISTS clause."""

from alembic import op
from sqlalchemy import text


def constraint_exists(table: str, name: str) -> bool:
    """Check only the table in the schema locked by the migration runner."""
    return op.get_bind().scalar(
        text("""
            SELECT EXISTS (
                SELECT FROM pg_catalog.pg_constraint c
                JOIN pg_catalog.pg_class t ON t.oid = c.conrelid
                JOIN pg_catalog.pg_namespace n ON n.oid = t.relnamespace
                WHERE n.nspname = current_schema()
                  AND t.relname = :table AND c.conname = :name
            )
        """),
        {"table": table, "name": name},
    )
