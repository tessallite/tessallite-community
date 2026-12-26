"""An AI provider configuration may leave the output limit to the provider.

Saved limits keep their value.

Revision ID: 0340_llm_output_limit_optional
Revises: 0339_drop_legacy_kpi_names
"""
from alembic import op

revision = "0340_llm_output_limit_optional"
down_revision = "0339_drop_legacy_kpi_names"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "ALTER TABLE llm_provider_configs "
        "ALTER COLUMN max_tokens DROP NOT NULL, ALTER COLUMN max_tokens DROP DEFAULT"
    )


def downgrade() -> None:
    raise RuntimeError("A configuration without an output limit cannot be brought back. Restore a backup instead.")
