"""The complete system database structure of this release: the first step of its lineage.

A new database is created from this step. Later changes are ordinary migrations
that follow it. A database that is older than this step is refused by ``env.py``.

Revision ID: 0337_system_settings_loads
Revises:
"""
from alembic import op

revision = "0337_system_settings_loads"
down_revision = None
branch_labels = ("system",)
depends_on = None

TABLES = """
CREATE TABLE IF NOT EXISTS tess_system.browser_sessions (
    id uuid NOT NULL,
    tenant_id character varying(64) NOT NULL,
    subject text NOT NULL,
    expires_at timestamp with time zone NOT NULL,
    tenant_backed boolean DEFAULT false NOT NULL,
    CONSTRAINT browser_sessions_pkey PRIMARY KEY (id)
);

CREATE TABLE IF NOT EXISTS tess_system.login_address_failures (
    client_address character varying(45) NOT NULL,
    slot integer NOT NULL,
    expires_at timestamp with time zone NOT NULL,
    CONSTRAINT login_address_failures_pkey PRIMARY KEY (client_address, slot)
);

CREATE TABLE IF NOT EXISTS tess_system.login_lockouts (
    id uuid NOT NULL,
    scope_key character varying(128) NOT NULL,
    email_canonical character varying(255) NOT NULL,
    failed_count integer DEFAULT 0 NOT NULL,
    locked_until timestamp with time zone,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT login_lockouts_pkey PRIMARY KEY (id),
    CONSTRAINT uq_login_lockout_scope_email UNIQUE (scope_key, email_canonical)
);

CREATE TABLE IF NOT EXISTS tess_system.revoked_embed_tokens (
    jti uuid NOT NULL,
    tenant_id character varying(64) NOT NULL,
    revoked_at timestamp with time zone DEFAULT now(),
    revoked_by character varying(255),
    expires_at timestamp with time zone NOT NULL,
    CONSTRAINT revoked_embed_tokens_pkey PRIMARY KEY (jti, tenant_id)
);

CREATE TABLE IF NOT EXISTS tess_system.saml_assertion_replay (
    assertion_id character varying(255) NOT NULL,
    tenant_id character varying(64) NOT NULL,
    not_on_or_after timestamp with time zone NOT NULL,
    created_at timestamp with time zone DEFAULT now(),
    CONSTRAINT saml_assertion_replay_pkey PRIMARY KEY (assertion_id)
);

CREATE TABLE IF NOT EXISTS tess_system.scheduler_job_executions (
    id uuid NOT NULL,
    job_id character varying(128) NOT NULL,
    scheduled_fire_time timestamp with time zone,
    trigger_source character varying(16) DEFAULT 'scheduled'::character varying NOT NULL,
    status character varying(16) NOT NULL,
    started_at timestamp with time zone DEFAULT now() NOT NULL,
    finished_at timestamp with time zone,
    outcome text,
    error_text text,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    owner_process_ids uuid[],
    CONSTRAINT scheduler_job_executions_pkey PRIMARY KEY (id),
    CONSTRAINT uq_scheduler_job_executions_correlation UNIQUE (job_id, scheduled_fire_time, trigger_source)
);

CREATE TABLE IF NOT EXISTS tess_system.sso_states (
    state character varying(128) NOT NULL,
    tenant_id character varying(64) NOT NULL,
    flow_type character varying(16) NOT NULL,
    browser_nonce character varying(128),
    oidc_nonce character varying(128),
    request_id character varying(128),
    code_verifier character varying(128),
    created_at timestamp with time zone DEFAULT now(),
    expires_at timestamp with time zone NOT NULL,
    CONSTRAINT sso_states_pkey PRIMARY KEY (state)
);

CREATE TABLE IF NOT EXISTS tess_system.system_audit_events (
    id uuid NOT NULL,
    "timestamp" timestamp with time zone NOT NULL,
    actor_id uuid,
    actor_email text,
    action text NOT NULL,
    target_type text,
    target_id uuid,
    target_name text,
    tenant_slug character varying(64),
    severity text NOT NULL,
    detail jsonb,
    ip_address text,
    CONSTRAINT system_audit_events_pkey PRIMARY KEY (id)
);

CREATE TABLE IF NOT EXISTS tess_system.system_logs (
    id uuid NOT NULL,
    "timestamp" timestamp with time zone NOT NULL,
    service character varying(64) NOT NULL,
    level character varying(16) NOT NULL,
    logger character varying(255) NOT NULL,
    instance character varying(255) NOT NULL,
    message text NOT NULL,
    CONSTRAINT system_logs_pkey PRIMARY KEY (id)
);

CREATE TABLE IF NOT EXISTS tess_system.system_settings (
    key character varying(128) NOT NULL,
    value_json jsonb NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_by character varying(255),
    CONSTRAINT system_settings_pkey PRIMARY KEY (key)
);

CREATE TABLE IF NOT EXISTS tess_system.system_settings_loads (
    service character varying(64) NOT NULL,
    values_json jsonb NOT NULL,
    loaded_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT system_settings_loads_pkey PRIMARY KEY (service)
);

CREATE TABLE IF NOT EXISTS tess_system.tenants (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    slug character varying(64) NOT NULL,
    display_name character varying(255) NOT NULL,
    encrypted_db_url bytea NOT NULL,
    db_schema_prefix character varying(64) NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    is_active boolean DEFAULT true NOT NULL,
    deletion_started_at timestamp with time zone,
    is_builtin_demo boolean DEFAULT false NOT NULL,
    sessions_closing_since timestamp with time zone,
    CONSTRAINT tenants_pkey PRIMARY KEY (id),
    CONSTRAINT tenants_slug_key UNIQUE (slug)
)
"""

INDEXES = """
CREATE INDEX IF NOT EXISTS ix_saml_assertion_replay_not_on_or_after ON tess_system.saml_assertion_replay USING btree (not_on_or_after);
CREATE INDEX IF NOT EXISTS ix_scheduler_job_executions_job_started ON tess_system.scheduler_job_executions USING btree (job_id, started_at);
CREATE INDEX IF NOT EXISTS ix_sso_states_expires_at ON tess_system.sso_states USING btree (expires_at);
CREATE INDEX IF NOT EXISTS ix_system_audit_events_timestamp ON tess_system.system_audit_events USING btree ("timestamp");
CREATE INDEX IF NOT EXISTS ix_system_logs_errors_timestamp ON tess_system.system_logs USING btree ("timestamp") WHERE level IN ('ERROR', 'CRITICAL');
CREATE INDEX IF NOT EXISTS ix_system_logs_timestamp_id ON tess_system.system_logs USING btree ("timestamp", id);
CREATE INDEX IF NOT EXISTS ix_tess_system_browser_sessions_expires_at ON tess_system.browser_sessions USING btree (expires_at);
CREATE INDEX IF NOT EXISTS ix_tess_system_login_address_failures_expires_at ON tess_system.login_address_failures USING btree (expires_at);
CREATE INDEX IF NOT EXISTS ix_tess_system_revoked_embed_tokens_tenant_id ON tess_system.revoked_embed_tokens USING btree (tenant_id)
"""


def upgrade() -> None:
    for block in (TABLES, INDEXES):
        for statement in block.strip().split(";\n"):
            op.execute(statement)


def downgrade() -> None:
    raise RuntimeError("The first step of a database cannot be undone. Restore a backup instead.")
