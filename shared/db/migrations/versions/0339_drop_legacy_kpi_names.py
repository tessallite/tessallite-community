"""Remove the stored KPI member names from before release 2.0; nothing reads them.

Revision ID: 0339_drop_legacy_kpi_names
Revises: 0338_persona_users
"""
import logging

from alembic import op
from sqlalchemy import inspect

revision = "0339_drop_legacy_kpi_names"
down_revision = "0338_persona_users"
branch_labels = None
depends_on = None

logger = logging.getLogger("alembic.runtime.migration")

TABLE = "xmla_legacy_kpi_publications"


def upgrade() -> None:
    db = op.get_bind()
    schema = db.exec_driver_sql("SELECT current_schema()").scalar_one()
    if inspect(db).has_table(TABLE, schema=schema):
        models = db.exec_driver_sql(f"SELECT count(*) FROM {TABLE}").scalar_one()
        if models:
            logger.warning(
                "Schema %s: removing the KPI member names from before release 2.0 stored for %d model(s). "
                "This release does not use them.", schema, models,
            )
    op.execute(f"DROP TABLE IF EXISTS {TABLE}")


def downgrade() -> None:
    raise RuntimeError("Removed KPI member names cannot be brought back. Restore a backup instead.")
