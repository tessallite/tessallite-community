"""The complete runtime database structure of this release: the first step of its lineage.

A new database is created from this step. Later changes are ordinary migrations
that follow it. A database that is older than this step is refused by ``env.py``.

Revision ID: 0321_runtime_migration_audit
Revises:
"""
import os

import sqlalchemy as sa
from alembic import op

from shared.connector_qualify import quote_identifier

revision = "0321_runtime_migration_audit"
down_revision = None
branch_labels = ("runtime",)
depends_on = None

TABLES = """
CREATE TABLE IF NOT EXISTS receipts.execution_receipts (
    receipt_id uuid NOT NULL,
    tenant_id character varying(128) NOT NULL,
    project_id uuid NOT NULL,
    model_id uuid NOT NULL,
    user_identity character varying(255) NOT NULL,
    persona_id uuid,
    protocol character varying(32) NOT NULL,
    client_kind character varying(32),
    canonical_hash character varying(64) NOT NULL,
    payload jsonb NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT execution_receipts_pkey PRIMARY KEY (receipt_id)
);

CREATE TABLE IF NOT EXISTS receipts.migration_audit_events (
    id uuid NOT NULL,
    "timestamp" timestamp with time zone NOT NULL,
    actor_email text NOT NULL,
    target_name text NOT NULL,
    detail jsonb NOT NULL,
    CONSTRAINT migration_audit_events_pkey PRIMARY KEY (id)
);

CREATE TABLE IF NOT EXISTS workarea.capacity (
    capacity_id integer NOT NULL,
    reserved_bytes bigint NOT NULL,
    reserved_entries integer NOT NULL,
    active_builds integer NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT ck_workarea_capacity_builds CHECK ((active_builds >= 0)),
    CONSTRAINT ck_workarea_capacity_bytes CHECK ((reserved_bytes >= 0)),
    CONSTRAINT ck_workarea_capacity_entries CHECK ((reserved_entries >= 0)),
    CONSTRAINT ck_workarea_capacity_singleton CHECK ((capacity_id = 1)),
    CONSTRAINT capacity_pkey PRIMARY KEY (capacity_id)
);

CREATE TABLE IF NOT EXISTS workarea.generations (
    generation_id uuid NOT NULL,
    tenant_id character varying(128) NOT NULL,
    project_id uuid NOT NULL,
    model_id uuid NOT NULL,
    request_id uuid NOT NULL,
    origin_step_id uuid NOT NULL,
    relation_name character varying(63) NOT NULL,
    relation_kind character varying(32) NOT NULL,
    state character varying(16) NOT NULL,
    reserved_bytes bigint NOT NULL,
    row_count bigint,
    byte_count bigint,
    receipt_id uuid,
    created_at timestamp with time zone NOT NULL,
    finalized_at timestamp with time zone,
    orphan_purge_after timestamp with time zone,
    database_started_at timestamp with time zone,
    admit_until timestamp with time zone,
    purge_after timestamp with time zone,
    cleanup_claimed_at timestamp with time zone,
    cleanup_retry_after timestamp with time zone,
    semantic_fingerprint character varying(64),
    schema_fingerprint character varying(64),
    reserved_rows bigint,
    last_used_at timestamp with time zone,
    comparison_unavailable boolean DEFAULT false NOT NULL,
    owner_process_id uuid,
    CONSTRAINT ck_workarea_generation_bytes CHECK (((byte_count IS NULL) OR (byte_count >= 0))),
    CONSTRAINT ck_workarea_generation_relation_kind CHECK (relation_kind IN ('operand', 'composite_answer')),
    CONSTRAINT ck_workarea_generation_reserved_bytes CHECK ((reserved_bytes >= 0)),
    CONSTRAINT ck_workarea_generation_rows CHECK (((row_count IS NULL) OR (row_count >= 0))),
    CONSTRAINT ck_workarea_generation_state CHECK (state IN ('BUILDING', 'PUBLISHED', 'EVICTING', 'RETIRED')),
    CONSTRAINT generations_pkey PRIMARY KEY (generation_id),
    CONSTRAINT uq_workarea_generation_origin UNIQUE (request_id, origin_step_id),
    CONSTRAINT uq_workarea_generation_relation UNIQUE (relation_name),
    CONSTRAINT fk_workarea_generation_receipt FOREIGN KEY (receipt_id) REFERENCES receipts.execution_receipts(receipt_id)
)
"""

INDEXES = """
CREATE INDEX IF NOT EXISTS ix_execution_receipts_created_at ON receipts.execution_receipts USING btree (created_at);
CREATE INDEX IF NOT EXISTS ix_execution_receipts_scope ON receipts.execution_receipts USING btree (tenant_id, project_id, model_id, created_at);
CREATE INDEX IF NOT EXISTS ix_workarea_generation_cleanup ON workarea.generations USING btree (state, orphan_purge_after, purge_after, cleanup_retry_after);
CREATE INDEX IF NOT EXISTS ix_workarea_generation_reuse_lookup ON workarea.generations USING btree (tenant_id, project_id, model_id, semantic_fingerprint, state, admit_until)
"""

# The cleanup role may drop a working table only through this function, and only
# one that is already marked for removal.
DROP_ELIGIBLE_RELATION = """
CREATE OR REPLACE FUNCTION workarea.drop_eligible_relation(p_relation_name text) RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, workarea
AS $$
DECLARE
    eligible boolean;
BEGIN
    IF p_relation_name IS NULL OR p_relation_name !~ '^operand_[0-9a-f]{32}$' THEN
        RETURN false;
    END IF;

    SELECT true INTO eligible
      FROM workarea.generations
     WHERE relation_name = p_relation_name AND state = 'EVICTING'
       FOR UPDATE;
    IF NOT COALESCE(eligible, false) THEN
        RETURN false;
    END IF;

    EXECUTE format('DROP TABLE IF EXISTS %I.%I', 'workarea', p_relation_name);
    RETURN true;
END;
$$
"""

APP_GRANTS = (
    "USAGE ON SCHEMA receipts",
    "SELECT, INSERT ON TABLE receipts.execution_receipts",
    # Readiness compares the stored revision with the one the image needs.
    "SELECT ON TABLE receipts.alembic_version",
    "USAGE, CREATE ON SCHEMA workarea",
    "SELECT, INSERT, UPDATE ON TABLE workarea.capacity",
    "SELECT, INSERT, UPDATE ON TABLE workarea.generations",
)
CLEANUP_GRANTS = (
    "USAGE ON SCHEMA receipts",
    "SELECT, DELETE ON TABLE receipts.execution_receipts",
    "USAGE ON SCHEMA workarea",
    "SELECT, UPDATE ON TABLE workarea.capacity",
    "SELECT, UPDATE ON TABLE workarea.generations",
    "EXECUTE ON FUNCTION workarea.drop_eligible_relation(text)",
)


def _grant(setting: str, grants: tuple[str, ...]) -> None:
    """Grant to the role named by the setting, when this server has that role."""
    role = os.environ.get(setting, "").strip()
    known = sa.text("SELECT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = :role)")
    if role and op.get_bind().scalar(known, {"role": role}):
        for grant in grants:
            # Sent as written: a role name can contain a colon.
            op.get_bind().exec_driver_sql(
                f"GRANT {grant} TO {quote_identifier('postgresql', role)}"
            )


def upgrade() -> None:
    op.execute("CREATE SCHEMA IF NOT EXISTS workarea")
    for block in (TABLES, INDEXES):
        for statement in block.strip().split(";\n"):
            op.execute(statement)
    op.execute(
        "INSERT INTO workarea.capacity (capacity_id, reserved_bytes, reserved_entries, active_builds) "
        "VALUES (1, 0, 0, 0) ON CONFLICT (capacity_id) DO NOTHING"
    )
    op.execute(DROP_ELIGIBLE_RELATION)
    op.execute("REVOKE ALL ON FUNCTION workarea.drop_eligible_relation(text) FROM PUBLIC")
    _grant("RUNTIME_APP_ROLE", APP_GRANTS)
    _grant("RUNTIME_CLEANUP_ROLE", CLEANUP_GRANTS)


def downgrade() -> None:
    raise RuntimeError("The first step of a database cannot be undone. Restore a backup instead.")
