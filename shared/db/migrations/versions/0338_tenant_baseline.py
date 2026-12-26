"""The complete tenant database structure of this release: the first step of its lineage.

A new database is created from this step. Later changes are ordinary migrations
that follow it. A database that is older than this step is refused by ``env.py``.

Revision ID: 0338_persona_users
Revises:
"""
from alembic import op
from shared.db.migration_guards import constraint_exists

revision = "0338_persona_users"
down_revision = None
branch_labels = ("tenant",)
depends_on = None

SEQUENCES = """
CREATE SEQUENCE IF NOT EXISTS kpi_eval_generation_seq;
CREATE SEQUENCE IF NOT EXISTS source_observation_mark
"""

TABLES = r"""
CREATE TABLE IF NOT EXISTS agent_conversations (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    project_id uuid NOT NULL,
    caller_kind character varying(32) NOT NULL,
    caller_ref character varying(255) NOT NULL,
    started_at timestamp with time zone DEFAULT now() NOT NULL,
    last_active_at timestamp with time zone DEFAULT now() NOT NULL,
    deleted_at timestamp with time zone,
    title character varying(200),
    pinned_at timestamp with time zone,
    persona_id uuid,
    pinned_model_id uuid,
    model_personas jsonb DEFAULT '{}'::jsonb NOT NULL,
    requires_persona_reselection boolean DEFAULT false NOT NULL,
    ai_history_start_turn_index integer DEFAULT 0 NOT NULL,
    CONSTRAINT agent_conversations_pkey PRIMARY KEY (id)
);

CREATE TABLE IF NOT EXISTS agent_cost_ledger (
    id uuid NOT NULL,
    project_id uuid NOT NULL,
    turn_id uuid,
    llm_config_id uuid,
    input_tokens integer DEFAULT 0 NOT NULL,
    output_tokens integer DEFAULT 0 NOT NULL,
    estimated_cost_usd numeric(10,6),
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    provider character varying(64),
    CONSTRAINT agent_cost_ledger_pkey PRIMARY KEY (id)
);

CREATE TABLE IF NOT EXISTS agent_judge_rubrics (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    project_id uuid NOT NULL,
    name character varying(255) NOT NULL,
    sections jsonb DEFAULT '[]'::jsonb NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT agent_judge_rubrics_pkey PRIMARY KEY (id)
);

CREATE TABLE IF NOT EXISTS agent_turns (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    conversation_id uuid NOT NULL,
    turn_index integer NOT NULL,
    user_message text NOT NULL,
    llm_plan jsonb,
    thought_summary text,
    semantic_query jsonb,
    recipe_id uuid,
    recipe_steps_executed jsonb,
    routed_sql text,
    route character varying(16),
    query_result_rows integer,
    answer_text text,
    citations jsonb,
    guardrail_actions jsonb DEFAULT '[]'::jsonb NOT NULL,
    judge_verdict character varying(32),
    judge_reasoning text,
    judge_metrics jsonb,
    user_feedback jsonb,
    usage_input_tokens integer DEFAULT 0 NOT NULL,
    usage_output_tokens integer DEFAULT 0 NOT NULL,
    latency_ms integer DEFAULT 0 NOT NULL,
    status character varying(32) DEFAULT 'ok'::character varying NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    prompt_messages json,
    llm_raw_response text,
    rendered_output text,
    chart_type character varying(32),
    calculation_steps jsonb,
    query_result_sample jsonb,
    idempotency_key character varying(64),
    result_meta jsonb,
    answer_output_format character varying(32),
    owner_process_ids uuid[],
    judge_pending_since timestamp with time zone,
    CONSTRAINT agent_turns_pkey PRIMARY KEY (id),
    CONSTRAINT uq_agent_turns_conversation_turn_index UNIQUE (conversation_id, turn_index)
);

CREATE TABLE IF NOT EXISTS agent_webhook_dlq (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    project_id uuid NOT NULL,
    conversation_id uuid,
    turn_id uuid,
    event_type character varying(64) NOT NULL,
    payload jsonb DEFAULT '{}'::jsonb NOT NULL,
    attempt_count integer DEFAULT 0 NOT NULL,
    last_status_code integer,
    last_error text,
    first_attempted_at timestamp with time zone DEFAULT now() NOT NULL,
    last_attempted_at timestamp with time zone DEFAULT now() NOT NULL,
    resolved_at timestamp with time zone,
    target_host text,
    CONSTRAINT agent_webhook_dlq_pkey PRIMARY KEY (id)
);

CREATE TABLE IF NOT EXISTS aggregate_columns (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    aggregate_definition_id uuid NOT NULL,
    measure_id uuid,
    physical_col_name character varying(255) NOT NULL,
    stat_type character varying(32) NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    aggregation_function character varying(32),
    CONSTRAINT aggregate_columns_pkey PRIMARY KEY (id)
);

CREATE TABLE IF NOT EXISTS aggregate_definitions (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    model_id uuid NOT NULL,
    target_id uuid NOT NULL,
    physical_table_name character varying(512) NOT NULL,
    target_schema character varying(255),
    status character varying(32) DEFAULT 'pending'::character varying NOT NULL,
    grain jsonb DEFAULT '[]'::jsonb NOT NULL,
    source_row_count bigint,
    agg_row_count bigint,
    estimated_hit_rate double precision,
    creation_reason character varying(32) DEFAULT 'manual'::character varying NOT NULL,
    include_quantiles boolean DEFAULT false NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    last_refreshed_at timestamp with time zone,
    retired_at timestamp with time zone,
    is_stale boolean DEFAULT false NOT NULL,
    grain_physical_cols jsonb,
    invalid_reason text,
    predictive_validated_at timestamp with time zone,
    hit_count bigint DEFAULT '0'::bigint NOT NULL,
    include_stats boolean DEFAULT false NOT NULL,
    physical_table_purged_at timestamp with time zone,
    storage_bytes bigint,
    grain_keys jsonb,
    attribute_edges jsonb,
    passenger_columns jsonb,
    active_refresh_run_id uuid,
    refresh_prior_status character varying(32),
    built_for_version_id uuid,
    built_for_epoch integer,
    built_for_storage_binding jsonb,
    built_for_source_binding jsonb,
    protected boolean DEFAULT false NOT NULL,
    built_for_population_fingerprint character varying(64),
    proven_as_of_watermark character varying(128),
    fact_group_id uuid,
    physical_table_manual_cleanup_at timestamp with time zone,
    built_from_source_tables jsonb,
    source_update_epoch bigint,
    source_invalidated_at timestamp with time zone,
    source_update_retry_at timestamp with time zone,
    source_update_build jsonb,
    built_from_source_connection_id uuid,
    source_update_was_servable boolean,
    reuse_version_id uuid,
    reuse_epoch integer,
    build_select_sql text,
    CONSTRAINT aggregate_definitions_pkey PRIMARY KEY (id)
);

CREATE TABLE IF NOT EXISTS aggregate_lifecycle_events (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    model_id uuid NOT NULL,
    aggregate_id uuid,
    event_type character varying(32) NOT NULL,
    reason character varying(64),
    payload jsonb DEFAULT '{}'::jsonb NOT NULL,
    occurred_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT aggregate_lifecycle_events_pkey PRIMARY KEY (id)
);

CREATE TABLE IF NOT EXISTS aggregate_refresh_policies (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    aggregate_definition_id uuid NOT NULL,
    refresh_mode character varying(32) DEFAULT 'scheduled'::character varying NOT NULL,
    cron_expression character varying(128),
    incremental_column character varying(255),
    incremental_lookback integer,
    is_enabled boolean DEFAULT true NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    incremental_append_only boolean DEFAULT false NOT NULL,
    full_rebuild_interval_days integer,
    incremental_column_id uuid,
    CONSTRAINT ck_aggregate_refresh_policy_full_rebuild_interval_positive CHECK (((full_rebuild_interval_days IS NULL) OR (full_rebuild_interval_days > 0))),
    CONSTRAINT aggregate_refresh_policies_aggregate_definition_id_key UNIQUE (aggregate_definition_id),
    CONSTRAINT aggregate_refresh_policies_pkey PRIMARY KEY (id)
);

CREATE TABLE IF NOT EXISTS aggregate_refresh_runs (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    aggregate_definition_id uuid NOT NULL,
    refresh_mode character varying(32) NOT NULL,
    status character varying(32) DEFAULT 'running'::character varying NOT NULL,
    started_at timestamp with time zone DEFAULT now() NOT NULL,
    completed_at timestamp with time zone,
    rows_written bigint,
    bytes_processed bigint,
    error_message text,
    triggered_by character varying(32) DEFAULT 'scheduler'::character varying NOT NULL,
    CONSTRAINT aggregate_refresh_runs_pkey PRIMARY KEY (id)
);

CREATE TABLE IF NOT EXISTS ai_aggregate_recommendations (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    model_id uuid NOT NULL,
    optimizer_run_id uuid NOT NULL,
    grain jsonb NOT NULL,
    measures jsonb NOT NULL,
    rationale text,
    addresses_fingerprints jsonb DEFAULT '[]'::jsonb NOT NULL,
    estimated_hit_rate double precision,
    priority integer DEFAULT 1 NOT NULL,
    status character varying(32) DEFAULT 'applied'::character varying NOT NULL,
    aggregate_definition_id uuid,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    queries_served integer,
    avg_latency_ms_improvement double precision,
    CONSTRAINT ai_aggregate_recommendations_pkey PRIMARY KEY (id)
);

CREATE TABLE IF NOT EXISTS ai_optimizer_runs (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    model_id uuid NOT NULL,
    triggered_by character varying(32) NOT NULL,
    status character varying(32) DEFAULT 'running'::character varying NOT NULL,
    is_dry_run boolean DEFAULT false NOT NULL,
    started_at timestamp with time zone DEFAULT now() NOT NULL,
    completed_at timestamp with time zone,
    llm_provider character varying(64),
    llm_model character varying(128),
    telemetry_snapshot_id uuid,
    recommendations_count integer DEFAULT 0 NOT NULL,
    aggregates_created integer DEFAULT 0 NOT NULL,
    aggregates_skipped integer DEFAULT 0 NOT NULL,
    error_message text,
    raw_llm_response text,
    diagnostics_log jsonb,
    input_tokens integer,
    output_tokens integer,
    claimed_by character varying(256),
    claimed_at timestamp with time zone,
    dispatch_attempts integer DEFAULT 0 NOT NULL,
    CONSTRAINT ai_optimizer_runs_pkey PRIMARY KEY (id)
);

CREATE TABLE IF NOT EXISTS audit_events (
    id uuid NOT NULL,
    "timestamp" timestamp with time zone NOT NULL,
    actor_id uuid,
    actor_email text,
    action text NOT NULL,
    target_type text,
    target_id uuid,
    target_name text,
    severity text NOT NULL,
    detail jsonb,
    ip_address text,
    CONSTRAINT audit_events_pkey PRIMARY KEY (id)
);

CREATE TABLE IF NOT EXISTS browser_sessions (
    id uuid NOT NULL,
    subject text NOT NULL,
    expires_at timestamp with time zone NOT NULL,
    CONSTRAINT browser_sessions_pkey PRIMARY KEY (id)
);

CREATE TABLE IF NOT EXISTS calendar_history_provenance (
    id uuid NOT NULL,
    token uuid NOT NULL,
    model_id uuid NOT NULL,
    data_source_id uuid NOT NULL,
    calendar_id uuid,
    physical_table character varying(512) NOT NULL,
    generated_metadata jsonb NOT NULL,
    created_at timestamp with time zone DEFAULT now(),
    updated_at timestamp with time zone DEFAULT now(),
    CONSTRAINT calendar_history_provenance_pkey PRIMARY KEY (id),
    CONSTRAINT calendar_history_provenance_token_key UNIQUE (token)
);

CREATE TABLE IF NOT EXISTS calendar_tables (
    id uuid NOT NULL,
    data_source_id uuid NOT NULL,
    table_name character varying(512) NOT NULL,
    dialect character varying(32) NOT NULL,
    date_column character varying(255),
    year_column character varying(255),
    half_column character varying(255),
    quarter_column character varying(255),
    month_column character varying(255),
    week_column character varying(255),
    day_column character varying(255),
    autocreated boolean DEFAULT false NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    fiscal_year_start_month integer DEFAULT 1 NOT NULL,
    calendar_type character varying(32) DEFAULT 'standard'::character varying NOT NULL,
    year_caption_column character varying(255),
    retail_week_pattern character varying(5),
    CONSTRAINT calendar_tables_pkey PRIMARY KEY (id),
    CONSTRAINT uq_calendar_data_source_table UNIQUE (data_source_id, table_name)
);

CREATE TABLE IF NOT EXISTS collibra_connections (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    project_id uuid NOT NULL,
    model_id uuid NOT NULL,
    display_name character varying(255) NOT NULL,
    base_url text NOT NULL,
    auth_type character varying(32) DEFAULT 'bearer_token'::character varying NOT NULL,
    encrypted_credentials bytea NOT NULL,
    community_id text,
    domain_id text,
    asset_type_mapping jsonb DEFAULT '{}'::jsonb NOT NULL,
    relation_type_mapping jsonb DEFAULT '{}'::jsonb NOT NULL,
    responsibility_mapping jsonb DEFAULT '{}'::jsonb NOT NULL,
    sync_scope character varying(32) DEFAULT 'model'::character varying NOT NULL,
    sync_mode character varying(32) DEFAULT 'rest_api'::character varying NOT NULL,
    is_active boolean DEFAULT true NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT collibra_connections_pkey PRIMARY KEY (id)
);

CREATE TABLE IF NOT EXISTS collibra_object_mappings (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    connection_id uuid NOT NULL,
    tessallite_object_type character varying(64) NOT NULL,
    tessallite_object_id text NOT NULL,
    tessallite_stable_key text NOT NULL,
    collibra_resource_type character varying(32) DEFAULT 'asset'::character varying NOT NULL,
    collibra_resource_id text,
    collibra_full_name text,
    last_payload_hash text NOT NULL,
    last_synced_at timestamp with time zone DEFAULT now() NOT NULL,
    last_sync_run_id uuid,
    is_deprecated boolean DEFAULT false NOT NULL,
    CONSTRAINT collibra_object_mappings_connection_id_tessallite_object_ty_key UNIQUE (connection_id, tessallite_object_type, tessallite_object_id, collibra_resource_type),
    CONSTRAINT collibra_object_mappings_pkey PRIMARY KEY (id)
);

CREATE TABLE IF NOT EXISTS collibra_sync_runs (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    connection_id uuid NOT NULL,
    project_id uuid NOT NULL,
    model_id uuid,
    mode character varying(32) NOT NULL,
    status character varying(32) NOT NULL,
    started_at timestamp with time zone DEFAULT now() NOT NULL,
    finished_at timestamp with time zone,
    tessallite_snapshot_hash text,
    collibra_import_job_id text,
    assets_total integer DEFAULT 0 NOT NULL,
    relations_total integer DEFAULT 0 NOT NULL,
    attributes_total integer DEFAULT 0 NOT NULL,
    responsibilities_total integer DEFAULT 0 NOT NULL,
    assets_created integer DEFAULT 0 NOT NULL,
    assets_updated integer DEFAULT 0 NOT NULL,
    relations_created integer DEFAULT 0 NOT NULL,
    relations_updated integer DEFAULT 0 NOT NULL,
    warnings_json jsonb DEFAULT '[]'::jsonb NOT NULL,
    result_json jsonb DEFAULT '{}'::jsonb NOT NULL,
    error_message text,
    CONSTRAINT collibra_sync_runs_pkey PRIMARY KEY (id)
);

CREATE TABLE IF NOT EXISTS conformed_dimensions (
    id uuid NOT NULL,
    project_id uuid NOT NULL,
    name character varying(255) NOT NULL,
    display_name character varying(255),
    created_at timestamp with time zone DEFAULT now(),
    updated_at timestamp with time zone DEFAULT now(),
    owner_model_id uuid,
    CONSTRAINT conformed_dimensions_pkey PRIMARY KEY (id),
    CONSTRAINT uq_conformed_dimensions_project_owner_name UNIQUE (project_id, owner_model_id, name)
);

CREATE TABLE IF NOT EXISTS data_quality_rules (
    id uuid NOT NULL,
    model_id uuid NOT NULL,
    name text NOT NULL,
    target_type text NOT NULL,
    target_id uuid NOT NULL,
    rule_type text NOT NULL,
    rule_config jsonb,
    severity text DEFAULT 'warn'::text NOT NULL,
    is_enabled boolean DEFAULT true NOT NULL,
    last_checked_at timestamp with time zone,
    last_violation_count integer,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    block_on_failure boolean DEFAULT false NOT NULL,
    CONSTRAINT data_quality_rules_pkey PRIMARY KEY (id),
    CONSTRAINT uq_data_quality_rule_name UNIQUE (model_id, name)
);

CREATE TABLE IF NOT EXISTS data_quality_violations (
    id uuid NOT NULL,
    rule_id uuid NOT NULL,
    detected_at timestamp with time zone NOT NULL,
    violation_count integer NOT NULL,
    sample_values jsonb,
    aggregate_id uuid,
    pocket_id uuid,
    CONSTRAINT data_quality_violations_pkey PRIMARY KEY (id)
);

CREATE TABLE IF NOT EXISTS data_sources (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    model_id uuid NOT NULL,
    project_connection_id uuid NOT NULL,
    source_type character varying(32) NOT NULL,
    display_name character varying(255) NOT NULL,
    config jsonb DEFAULT '{}'::jsonb NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    default_schema character varying(255),
    CONSTRAINT data_sources_pkey PRIMARY KEY (id)
);

CREATE TABLE IF NOT EXISTS data_tag_columns (
    tag_id uuid NOT NULL,
    model_column_id uuid NOT NULL,
    CONSTRAINT data_tag_columns_pkey PRIMARY KEY (tag_id, model_column_id)
);

CREATE TABLE IF NOT EXISTS data_tags (
    id uuid NOT NULL,
    model_id uuid NOT NULL,
    tag_name character varying(128) NOT NULL,
    description text,
    created_at timestamp with time zone DEFAULT now(),
    CONSTRAINT data_tags_pkey PRIMARY KEY (id),
    CONSTRAINT uq_data_tag_model_name UNIQUE (model_id, tag_name)
);

CREATE TABLE IF NOT EXISTS data_targets (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    model_id uuid NOT NULL,
    project_connection_id uuid NOT NULL,
    target_type character varying(32) NOT NULL,
    display_name character varying(255) NOT NULL,
    config jsonb DEFAULT '{}'::jsonb NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT data_targets_pkey PRIMARY KEY (id)
);

CREATE TABLE IF NOT EXISTS dimensions (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    model_id uuid NOT NULL,
    name character varying(255) NOT NULL,
    display_name character varying(255),
    source_column_id uuid,
    hierarchy jsonb,
    is_time_dim boolean DEFAULT false NOT NULL,
    time_grain character varying(32),
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    user_defined_attribute_id uuid,
    description text,
    display_folder character varying(255),
    is_invalid boolean DEFAULT false NOT NULL,
    invalid_reason text,
    calc_expression text,
    calc_expression_tables jsonb,
    CONSTRAINT ck_dimensions_single_backing CHECK (((source_column_id IS NULL) OR (user_defined_attribute_id IS NULL))),
    CONSTRAINT dimensions_model_id_name_key UNIQUE (model_id, name),
    CONSTRAINT dimensions_pkey PRIMARY KEY (id)
);

CREATE TABLE IF NOT EXISTS downstream_asset_columns (
    asset_id uuid NOT NULL,
    model_column_id uuid NOT NULL,
    CONSTRAINT downstream_asset_columns_pkey PRIMARY KEY (asset_id, model_column_id)
);

CREATE TABLE IF NOT EXISTS downstream_assets (
    id uuid NOT NULL,
    model_id uuid NOT NULL,
    asset_type character varying(32) NOT NULL,
    asset_name character varying(512) NOT NULL,
    asset_url text,
    owner character varying(255),
    notes text,
    created_at timestamp with time zone DEFAULT now(),
    updated_at timestamp with time zone DEFAULT now(),
    CONSTRAINT downstream_assets_pkey PRIMARY KEY (id)
);

CREATE TABLE IF NOT EXISTS drill_through_sets (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    measure_id uuid NOT NULL,
    source_table_id uuid,
    detail_columns jsonb,
    joined_dimension_ids jsonb,
    row_limit_override integer,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    source_join_path jsonb,
    CONSTRAINT drill_through_sets_measure_id_key UNIQUE (measure_id),
    CONSTRAINT drill_through_sets_pkey PRIMARY KEY (id)
);

CREATE TABLE IF NOT EXISTS embed_token_mints (
    jti uuid NOT NULL,
    actor_email character varying(255) NOT NULL,
    user_identity character varying(255) NOT NULL,
    persona_id character varying(64),
    project_ids jsonb,
    model_ids jsonb,
    capabilities jsonb NOT NULL,
    expires_at timestamp with time zone NOT NULL,
    revoked_at timestamp with time zone,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    project_persona_id character varying(64),
    CONSTRAINT embed_token_mints_pkey PRIMARY KEY (jti)
);

CREATE TABLE IF NOT EXISTS entity_translations (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    model_id uuid NOT NULL,
    entity_type character varying(32) NOT NULL,
    entity_id uuid NOT NULL,
    field_name character varying(64) NOT NULL,
    locale character varying(10) NOT NULL,
    translated_text text NOT NULL,
    source character varying(16) DEFAULT 'user'::character varying NOT NULL,
    created_at timestamp with time zone DEFAULT now(),
    updated_at timestamp with time zone DEFAULT now(),
    CONSTRAINT entity_translations_pkey PRIMARY KEY (id),
    CONSTRAINT uq_entity_translation UNIQUE (model_id, entity_type, entity_id, field_name, locale)
);

CREATE TABLE IF NOT EXISTS fact_group_dimension_bindings (
    id uuid NOT NULL,
    model_id uuid NOT NULL,
    fact_group_id uuid NOT NULL,
    dimension_id uuid NOT NULL,
    conformed_dimension_id uuid NOT NULL,
    created_at timestamp with time zone DEFAULT now(),
    updated_at timestamp with time zone DEFAULT now(),
    CONSTRAINT fact_group_dimension_bindings_pkey PRIMARY KEY (id),
    CONSTRAINT uq_fact_group_dimension_binding_identity_group UNIQUE (conformed_dimension_id, fact_group_id)
);

CREATE TABLE IF NOT EXISTS fact_group_table_bindings (
    id uuid NOT NULL,
    fact_group_id uuid NOT NULL,
    model_table_id uuid NOT NULL,
    created_at timestamp with time zone DEFAULT now(),
    updated_at timestamp with time zone DEFAULT now(),
    CONSTRAINT fact_group_table_bindings_pkey PRIMARY KEY (id),
    CONSTRAINT uq_fact_group_table_bindings_group_table UNIQUE (fact_group_id, model_table_id)
);

CREATE TABLE IF NOT EXISTS fact_groups (
    id uuid NOT NULL,
    model_id uuid NOT NULL,
    name character varying(255) NOT NULL,
    slug character varying(128) NOT NULL,
    created_at timestamp with time zone DEFAULT now(),
    updated_at timestamp with time zone DEFAULT now(),
    CONSTRAINT fact_groups_pkey PRIMARY KEY (id),
    CONSTRAINT uq_fact_groups_model_name UNIQUE (model_id, name),
    CONSTRAINT uq_fact_groups_model_slug UNIQUE (model_id, slug)
);

CREATE TABLE IF NOT EXISTS gateway_query_references (
    id uuid NOT NULL,
    model_id uuid NOT NULL,
    queried_table character varying(512) NOT NULL,
    query_user character varying(255),
    query_text_hash character varying(64) NOT NULL,
    last_seen_at timestamp with time zone DEFAULT now(),
    hit_count integer DEFAULT 1 NOT NULL,
    CONSTRAINT gateway_query_references_pkey PRIMARY KEY (id)
);

CREATE TABLE IF NOT EXISTS glossary_attachment (
    id uuid NOT NULL,
    entry_id uuid NOT NULL,
    target_type character varying(16) NOT NULL,
    target_id uuid,
    CONSTRAINT glossary_attachment_pkey PRIMARY KEY (id)
);

CREATE TABLE IF NOT EXISTS glossary_bootstrap_jobs (
    id uuid NOT NULL,
    project_id uuid NOT NULL,
    model_id uuid NOT NULL,
    status character varying(32) DEFAULT 'queued'::character varying NOT NULL,
    message text,
    result jsonb,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT glossary_bootstrap_jobs_pkey PRIMARY KEY (id)
);

CREATE TABLE IF NOT EXISTS glossary_entry (
    id uuid NOT NULL,
    model_id uuid NOT NULL,
    term character varying(255) NOT NULL,
    definition text NOT NULL,
    context_notes text,
    source character varying(16) NOT NULL,
    status character varying(16) DEFAULT 'pending_review'::character varying NOT NULL,
    version integer DEFAULT 1 NOT NULL,
    superseded_by uuid,
    created_by uuid,
    proposed_is_hidden boolean,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    visibility character varying(16),
    confidence character varying(16),
    sample_values jsonb,
    CONSTRAINT glossary_entry_pkey PRIMARY KEY (id)
);

CREATE TABLE IF NOT EXISTS glossary_share_token (
    id uuid NOT NULL,
    model_id uuid NOT NULL,
    created_by uuid,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    revoked_at timestamp with time zone,
    CONSTRAINT glossary_share_token_pkey PRIMARY KEY (id)
);

CREATE TABLE IF NOT EXISTS glossary_synonym (
    id uuid NOT NULL,
    entry_id uuid NOT NULL,
    synonym character varying(255) NOT NULL,
    CONSTRAINT glossary_synonym_pkey PRIMARY KEY (id)
);

CREATE TABLE IF NOT EXISTS hierarchy_definitions (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    model_id uuid NOT NULL,
    name character varying(255) NOT NULL,
    type character varying(20) NOT NULL,
    description text,
    segment_config jsonb,
    date_config jsonb,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    dimension_kind text,
    calendar_type character varying(20),
    fiscal_year_start_month integer,
    is_default_time boolean DEFAULT false NOT NULL,
    CONSTRAINT ck_hierarchy_definitions_type CHECK (type IN ('explicit', 'date_embedded', 'segment')),
    CONSTRAINT ck_hierarchy_definitions_calendar_type CHECK (((calendar_type IS NULL) OR calendar_type IN ('fiscal', 'hijri', 'iso_week', 'retail_445', 'standard', 'thai_buddhist'))),
    CONSTRAINT ck_hierarchy_definitions_fiscal_start_month CHECK (((fiscal_year_start_month IS NULL) OR ((fiscal_year_start_month >= 1) AND (fiscal_year_start_month <= 12)))),
    CONSTRAINT hierarchy_definitions_model_id_name_key UNIQUE (model_id, name),
    CONSTRAINT hierarchy_definitions_pkey PRIMARY KEY (id)
);

CREATE TABLE IF NOT EXISTS hierarchy_health_issues (
    id uuid NOT NULL,
    hierarchy_id uuid NOT NULL,
    model_id uuid NOT NULL,
    issue_type character varying(64) NOT NULL,
    severity character varying(16) NOT NULL,
    detail jsonb DEFAULT '{}'::jsonb NOT NULL,
    detected_at timestamp with time zone DEFAULT now(),
    resolved_at timestamp with time zone,
    CONSTRAINT hierarchy_health_issues_pkey PRIMARY KEY (id)
);

CREATE TABLE IF NOT EXISTS hierarchy_level_attributes (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    level_id uuid NOT NULL,
    attribute_id uuid NOT NULL,
    attribute_source character varying(30) NOT NULL,
    role character varying(10) NOT NULL,
    CONSTRAINT ck_hierarchy_level_attributes_attribute_source CHECK (attribute_source IN ('physical_column', 'user_defined_attribute')),
    CONSTRAINT ck_hierarchy_level_attributes_role CHECK (role IN ('display', 'filter', 'comparison')),
    CONSTRAINT hierarchy_level_attributes_level_id_attribute_id_key UNIQUE (level_id, attribute_id),
    CONSTRAINT hierarchy_level_attributes_pkey PRIMARY KEY (id)
);

CREATE TABLE IF NOT EXISTS hierarchy_levels (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    hierarchy_id uuid NOT NULL,
    name character varying(255) NOT NULL,
    ordinal integer NOT NULL,
    key_attribute_id uuid NOT NULL,
    key_attribute_source character varying(30) NOT NULL,
    description text,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    time_unit text,
    allowed_time_calcs jsonb DEFAULT '[]'::jsonb NOT NULL,
    key_encoding character varying(64),
    CONSTRAINT ck_hierarchy_levels_key_attribute_source CHECK (key_attribute_source IN ('physical_column', 'user_defined_attribute')),
    CONSTRAINT ck_hierarchy_levels_ordinal_nonnegative CHECK ((ordinal >= 0)),
    CONSTRAINT hierarchy_levels_hierarchy_id_key_attribute_id_key UNIQUE (hierarchy_id, key_attribute_id),
    CONSTRAINT hierarchy_levels_hierarchy_id_name_key UNIQUE (hierarchy_id, name),
    CONSTRAINT hierarchy_levels_hierarchy_id_ordinal_key UNIQUE (hierarchy_id, ordinal),
    CONSTRAINT hierarchy_levels_pkey PRIMARY KEY (id)
);

CREATE TABLE IF NOT EXISTS idp_group_role_mappings (
    id uuid NOT NULL,
    idp_group_name text NOT NULL,
    project_id uuid,
    role character varying(32) NOT NULL,
    created_at timestamp with time zone DEFAULT now(),
    CONSTRAINT idp_group_role_mappings_pkey PRIMARY KEY (id),
    CONSTRAINT uq_idp_group_project UNIQUE (idp_group_name, project_id)
);

CREATE TABLE IF NOT EXISTS impact_scan_progress (
    model_id uuid NOT NULL,
    cursor_created_at timestamp with time zone NOT NULL,
    cursor_log_id uuid NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT impact_scan_progress_pkey PRIMARY KEY (model_id)
);

CREATE TABLE IF NOT EXISTS join_path_checks (
    id uuid NOT NULL,
    model_id uuid NOT NULL,
    deployed_version_id uuid,
    deploy_epoch integer DEFAULT 0 NOT NULL,
    item_key character varying(64) NOT NULL,
    pair_key character varying(64) NOT NULL,
    fact_group_id character varying(64),
    anchor_table_id character varying(64) NOT NULL,
    target_table_id character varying(64) NOT NULL,
    planned_join_ids jsonb DEFAULT '[]'::jsonb NOT NULL,
    alternative_join_ids jsonb DEFAULT '[]'::jsonb NOT NULL,
    measured boolean DEFAULT false NOT NULL,
    equivalent boolean,
    metrics jsonb DEFAULT '{}'::jsonb NOT NULL,
    reason character varying(64),
    checked_at timestamp with time zone DEFAULT now(),
    CONSTRAINT join_path_checks_pkey PRIMARY KEY (id),
    CONSTRAINT uq_join_path_checks_model_pair UNIQUE (model_id, pair_key)
);

CREATE TABLE IF NOT EXISTS join_population_checks (
    id uuid NOT NULL,
    join_id uuid NOT NULL,
    model_id uuid NOT NULL,
    deployed_version_id uuid,
    deploy_epoch integer DEFAULT 0 NOT NULL,
    classification character varying(16) NOT NULL,
    population_participation character varying(32) NOT NULL,
    status character varying(16) NOT NULL,
    measured boolean DEFAULT false NOT NULL,
    row_loss_ratio double precision,
    row_mult_ratio double precision,
    row_effect_ratio double precision,
    reason character varying(64),
    inputs_fingerprint character varying(64),
    checked_at timestamp with time zone DEFAULT now() NOT NULL,
    join_label character varying(1024),
    left_table_name character varying(255),
    right_table_name character varying(255),
    left_column_name character varying(255),
    right_column_name character varying(255),
    CONSTRAINT join_population_checks_join_id_key UNIQUE (join_id),
    CONSTRAINT join_population_checks_pkey PRIMARY KEY (id)
);

CREATE TABLE IF NOT EXISTS joins (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    model_id uuid NOT NULL,
    left_table_id uuid NOT NULL,
    right_table_id uuid NOT NULL,
    join_type character varying(32) DEFAULT 'inner'::character varying NOT NULL,
    left_column_id uuid,
    right_column_id uuid,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    population_participation character varying(32) DEFAULT 'preserve_base_rows'::character varying NOT NULL,
    cardinality character varying(32),
    population_participation_source character varying(16) DEFAULT 'default'::character varying NOT NULL,
    key_pairs jsonb,
    CONSTRAINT ck_joins_population_participation_source CHECK (population_participation_source IN ('default', 'manual', 'auto')),
    CONSTRAINT joins_pkey PRIMARY KEY (id)
);

CREATE TABLE IF NOT EXISTS kpi_latest (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    model_id uuid NOT NULL,
    kpi_id uuid NOT NULL,
    kpi_name character varying(255) NOT NULL,
    value numeric,
    target numeric,
    status integer,
    status_label character varying(255),
    trend_pct numeric,
    formatted_value character varying(128),
    evaluated_at timestamp with time zone DEFAULT now() NOT NULL,
    evaluated_for_version_id uuid,
    evaluated_for_epoch integer,
    eval_started_at timestamp with time zone,
    eval_generation bigint,
    calculation_cutover_generation bigint,
    evaluated_for_data_epoch integer,
    evaluation_failed boolean,
    evaluation_failure_reason text,
    CONSTRAINT kpi_latest_pkey PRIMARY KEY (id),
    CONSTRAINT uq_kpi_latest_model_kpi UNIQUE (model_id, kpi_id)
);

CREATE TABLE IF NOT EXISTS kpi_snapshots (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    kpi_id uuid NOT NULL,
    snapshot_at timestamp with time zone DEFAULT now() NOT NULL,
    value numeric,
    target numeric,
    status integer,
    status_label character varying(255),
    trend_pct numeric,
    filters_applied jsonb,
    evaluation_ms integer,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT kpi_snapshots_pkey PRIMARY KEY (id)
);

CREATE TABLE IF NOT EXISTS kpi_usage (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    kpi_id uuid NOT NULL,
    workbook_id character varying(255),
    worksheet character varying(255),
    cell_reference character varying(64),
    usage_type character varying(32) NOT NULL,
    reported_by character varying(255),
    reported_at timestamp with time zone DEFAULT now() NOT NULL,
    actor_account_id uuid,
    CONSTRAINT kpi_usage_pkey PRIMARY KEY (id)
);

CREATE TABLE IF NOT EXISTS kpi_versions (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    kpi_id uuid NOT NULL,
    version_number integer NOT NULL,
    changed_by character varying(255),
    changed_at timestamp with time zone DEFAULT now() NOT NULL,
    change_summary text,
    snapshot jsonb NOT NULL,
    CONSTRAINT kpi_versions_pkey PRIMARY KEY (id),
    CONSTRAINT uq_kpi_version UNIQUE (kpi_id, version_number)
);

CREATE TABLE IF NOT EXISTS kpis (
    id uuid NOT NULL,
    model_id uuid NOT NULL,
    name character varying(255) NOT NULL,
    display_name character varying(255),
    description text,
    display_folder character varying(255),
    value_measure_id uuid,
    goal_measure_id uuid,
    status_expression text,
    status_graphic character varying(64) DEFAULT 'Traffic Light'::character varying NOT NULL,
    trend_graphic character varying(64) DEFAULT 'Standard Arrow'::character varying NOT NULL,
    weight double precision,
    parent_kpi_id uuid,
    created_at timestamp with time zone DEFAULT now(),
    updated_at timestamp with time zone DEFAULT now(),
    certification_status character varying(32) DEFAULT 'draft'::character varying NOT NULL,
    owner_user_id character varying(255),
    replacement_id uuid,
    kpi_type character varying(32),
    expression text,
    calc_agg_mode character varying(32) DEFAULT 'automatic'::character varying NOT NULL,
    inner_agg character varying(32),
    inner_grain character varying(128),
    outer_agg character varying(32),
    at_grain character varying(32),
    non_additive_agg character varying(16),
    carry_forward boolean DEFAULT false NOT NULL,
    target_type character varying(32),
    target_value numeric,
    target_measure_id uuid,
    target_expression text,
    target_period character varying(32),
    direction character varying(32) DEFAULT 'higher_is_better'::character varying NOT NULL,
    presentation_type character varying(32),
    presentation_meta jsonb,
    trend_period character varying(16) DEFAULT 'month'::character varying NOT NULL,
    trend_threshold numeric DEFAULT 0.01 NOT NULL,
    trend_sparkline_periods integer DEFAULT 12 NOT NULL,
    format_token character varying(32),
    format_custom character varying(128),
    unit_label character varying(32),
    null_display_value character varying(32) DEFAULT 'N/A'::character varying NOT NULL,
    indicator_type character varying(16) DEFAULT 'none'::character varying NOT NULL,
    evaluation_order integer,
    time_dimension_id uuid,
    is_deployed boolean DEFAULT false NOT NULL,
    deployed_at timestamp with time zone,
    snapshot_frequency character varying(128),
    snapshot_retention integer DEFAULT 90 NOT NULL,
    created_by character varying(255),
    business_definition jsonb,
    CONSTRAINT kpis_model_id_name_key UNIQUE (model_id, name),
    CONSTRAINT kpis_pkey PRIMARY KEY (id)
);

CREATE TABLE IF NOT EXISTS lineage_mappings (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    model_id uuid NOT NULL,
    semantic_field_name character varying(255) NOT NULL,
    semantic_field_type character varying(32) NOT NULL,
    aggregate_col_id uuid,
    source_column_id uuid,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT lineage_mappings_pkey PRIMARY KEY (id)
);

CREATE TABLE IF NOT EXISTS llm_provider_configs (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    provider character varying(32) NOT NULL,
    display_name character varying(255) NOT NULL,
    base_url text,
    encrypted_api_key bytea,
    model_name character varying(128) NOT NULL,
    max_tokens integer DEFAULT 4096 NOT NULL,
    temperature double precision DEFAULT '0.2'::double precision NOT NULL,
    timeout_seconds integer DEFAULT 60 NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    project_id uuid NOT NULL,
    config jsonb DEFAULT '{}'::jsonb NOT NULL,
    CONSTRAINT llm_provider_configs_pkey PRIMARY KEY (id),
    CONSTRAINT uq_llm_config_project_display_name UNIQUE (project_id, display_name)
);

CREATE TABLE IF NOT EXISTS local_users (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    username character varying(255) NOT NULL,
    email character varying(255) NOT NULL,
    hashed_password character varying(255) NOT NULL,
    is_active boolean DEFAULT true NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    role character varying(32) DEFAULT 'member'::character varying NOT NULL,
    auth_source character varying(32) DEFAULT 'local'::character varying NOT NULL,
    has_completed_onboarding boolean DEFAULT false NOT NULL,
    role_source character varying(16) DEFAULT 'manual'::character varying NOT NULL,
    token_version integer DEFAULT 0 NOT NULL,
    ntlm_password_hash_encrypted bytea,
    sso_token_attributes jsonb,
    recovery_password_hash character varying(255),
    recovery_password_expires_at timestamp with time zone,
    CONSTRAINT local_users_email_key UNIQUE (email),
    CONSTRAINT local_users_pkey PRIMARY KEY (id),
    CONSTRAINT local_users_username_key UNIQUE (username)
);

CREATE TABLE IF NOT EXISTS measures (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    model_id uuid NOT NULL,
    name character varying(255) NOT NULL,
    display_name character varying(255),
    source_column_id uuid,
    measure_type character varying(32) DEFAULT 'standard'::character varying NOT NULL,
    expression text,
    data_type character varying(32) DEFAULT 'numeric'::character varying NOT NULL,
    default_agg character varying(32) DEFAULT 'sum'::character varying NOT NULL,
    is_additive boolean DEFAULT true NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    user_defined_attribute_id uuid,
    description text,
    display_folder character varying(255),
    is_invalid boolean DEFAULT false NOT NULL,
    invalid_reason text,
    format text,
    variant_kind character varying(32),
    variant_of_measure_id uuid,
    variant_n integer,
    calc_agg_mode character varying(32),
    calendar_model_table_id uuid,
    semi_additive_behavior character varying(32),
    semi_additive_account_column_id uuid,
    cross_model_source_model_id uuid,
    cross_model_source_measure_id uuid,
    hierarchy_id uuid,
    resolved_calendar_id uuid,
    resolved_date_col_id uuid,
    date_dimension_column_id uuid,
    semantic_program_id uuid,
    date_dimension_uda_id uuid,
    non_additive_declared boolean,
    is_hidden boolean DEFAULT false NOT NULL,
    CONSTRAINT ck_measures_measure_type_declared CHECK (measure_type IN ('calculated', 'composite', 'standard')),
    CONSTRAINT ck_measures_one_default_date CHECK (((date_dimension_column_id IS NULL) OR (date_dimension_uda_id IS NULL))),
    CONSTRAINT measures_calc_agg_mode_values CHECK (((calc_agg_mode IS NULL) OR calc_agg_mode IN ('expression_as_written', 'per_row_then_aggregate'))),
    CONSTRAINT measures_variant_consistency CHECK ((((variant_kind IS NULL) AND (variant_of_measure_id IS NULL)) OR ((variant_kind IS NOT NULL) AND (variant_of_measure_id IS NOT NULL)))),
    CONSTRAINT measures_model_id_name_key UNIQUE (model_id, name),
    CONSTRAINT measures_pkey PRIMARY KEY (id)
);

CREATE TABLE IF NOT EXISTS model_ai_scheduler_config (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    model_id uuid NOT NULL,
    ai_enabled boolean DEFAULT false NOT NULL,
    cron_expression character varying(128) DEFAULT '0 5 * * *'::character varying NOT NULL,
    lookback_hours integer DEFAULT 168 NOT NULL,
    max_creates_per_run integer DEFAULT 3 NOT NULL,
    min_confidence double precision DEFAULT '0.5'::double precision NOT NULL,
    dry_run boolean DEFAULT false NOT NULL,
    enable_ai_aggregation boolean DEFAULT false NOT NULL,
    llm_config_id uuid,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    glossary_llm_config_id uuid,
    CONSTRAINT model_ai_scheduler_config_model_id_key UNIQUE (model_id),
    CONSTRAINT model_ai_scheduler_config_pkey PRIMARY KEY (id)
);

CREATE TABLE IF NOT EXISTS model_alerts (
    id uuid NOT NULL,
    model_id uuid NOT NULL,
    severity character varying(16) NOT NULL,
    category character varying(32) NOT NULL,
    title character varying(255) NOT NULL,
    detail text,
    related_object_type character varying(32),
    related_object_id uuid,
    first_seen_at timestamp with time zone DEFAULT now() NOT NULL,
    last_seen_at timestamp with time zone DEFAULT now() NOT NULL,
    occurrence_count integer DEFAULT 1 NOT NULL,
    resolved_at timestamp with time zone,
    dismissed_at timestamp with time zone,
    dismissed_by uuid,
    detail_hash character varying(64),
    CONSTRAINT model_alerts_pkey PRIMARY KEY (id)
);

CREATE TABLE IF NOT EXISTS model_alias_maps (
    model_id uuid NOT NULL,
    alias_map jsonb DEFAULT '{}'::jsonb NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT model_alias_maps_pkey PRIMARY KEY (model_id)
);

CREATE TABLE IF NOT EXISTS model_assistant_decisions (
    id uuid NOT NULL,
    model_id uuid NOT NULL,
    item_key character varying(64) NOT NULL,
    item_kind character varying(64) NOT NULL,
    option_code character varying(64) NOT NULL,
    option jsonb DEFAULT '{}'::jsonb NOT NULL,
    evidence jsonb DEFAULT '{}'::jsonb NOT NULL,
    decided_by character varying(255) NOT NULL,
    decided_at timestamp with time zone DEFAULT now(),
    CONSTRAINT model_assistant_decisions_pkey PRIMARY KEY (id)
);

CREATE TABLE IF NOT EXISTS model_columns (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    model_table_id uuid NOT NULL,
    column_name character varying(255) NOT NULL,
    data_type character varying(64) NOT NULL,
    is_nullable boolean DEFAULT true NOT NULL,
    cardinality_estimate bigint,
    last_stats_at timestamp with time zone,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    description text,
    display_name character varying(255),
    is_hidden boolean DEFAULT false NOT NULL,
    drift_removed boolean DEFAULT false NOT NULL,
    is_primary_key boolean DEFAULT false NOT NULL,
    hidden_reason character varying(16),
    alias_of_column_id uuid,
    source_collation character varying(128) DEFAULT '__unknown__'::character varying,
    CONSTRAINT model_columns_model_table_id_column_name_key UNIQUE (model_table_id, column_name),
    CONSTRAINT model_columns_pkey PRIMARY KEY (id),
    CONSTRAINT uq_model_columns_alias_source UNIQUE (model_table_id, alias_of_column_id)
);

CREATE TABLE IF NOT EXISTS model_parameters (
    id uuid NOT NULL,
    model_id uuid NOT NULL,
    name character varying(128) NOT NULL,
    display_name character varying(255),
    param_type character varying(32) NOT NULL,
    default_value jsonb,
    allowed_values jsonb,
    description text,
    created_at timestamp with time zone DEFAULT now(),
    updated_at timestamp with time zone DEFAULT now(),
    CONSTRAINT model_parameters_pkey PRIMARY KEY (id),
    CONSTRAINT uq_model_parameters_model_name UNIQUE (model_id, name)
);

CREATE TABLE IF NOT EXISTS model_settings (
    model_id uuid NOT NULL,
    key character varying(128) NOT NULL,
    value_json jsonb NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_by character varying(255),
    CONSTRAINT model_settings_pkey PRIMARY KEY (model_id, key)
);

CREATE TABLE IF NOT EXISTS model_tables (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    model_id uuid NOT NULL,
    source_id uuid NOT NULL,
    table_type character varying(16) NOT NULL,
    physical_name character varying(512) NOT NULL,
    alias character varying(255) NOT NULL,
    display_name character varying(255) NOT NULL,
    row_count_estimate bigint,
    last_stats_at timestamp with time zone,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    description text,
    calendar_table_id uuid,
    alias_of_table_id uuid,
    CONSTRAINT model_tables_pkey PRIMARY KEY (id),
    CONSTRAINT uq_model_tables_model_id_alias UNIQUE (model_id, alias)
);

CREATE TABLE IF NOT EXISTS model_telemetry_snapshots (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    model_id uuid NOT NULL,
    snapshot_at timestamp with time zone DEFAULT now() NOT NULL,
    lookback_hours integer NOT NULL,
    snapshot_json jsonb NOT NULL,
    total_miss_patterns integer DEFAULT 0 NOT NULL,
    total_miss_occurrences integer DEFAULT 0 NOT NULL,
    top_cost_score double precision,
    triggered_by character varying(32) DEFAULT 'scheduler'::character varying NOT NULL,
    CONSTRAINT model_telemetry_snapshots_pkey PRIMARY KEY (id)
);

CREATE TABLE IF NOT EXISTS model_versions (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    model_id uuid NOT NULL,
    version_number integer NOT NULL,
    snapshot_json jsonb NOT NULL,
    summary text,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    created_by character varying(255) NOT NULL,
    snapshot_unavailable boolean DEFAULT false NOT NULL,
    git_save_status character varying(20) DEFAULT 'unknown'::character varying NOT NULL,
    git_save_error character varying(32),
    git_save_attempts integer DEFAULT 0 NOT NULL,
    git_deploy_status character varying(20) DEFAULT 'unknown'::character varying NOT NULL,
    git_deploy_error character varying(32),
    git_deploy_attempts integer DEFAULT 0 NOT NULL,
    CONSTRAINT model_versions_model_id_version_number_key UNIQUE (model_id, version_number),
    CONSTRAINT model_versions_pkey PRIMARY KEY (id)
);

CREATE TABLE IF NOT EXISTS models (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    project_id uuid NOT NULL,
    slug character varying(64) NOT NULL,
    display_name character varying(255) NOT NULL,
    description text,
    target_id uuid,
    refresh_strategy character varying(32) DEFAULT 'scheduled'::character varying NOT NULL,
    status character varying(32) DEFAULT 'active'::character varying NOT NULL,
    aggregations_enabled boolean DEFAULT true NOT NULL,
    seed character varying(64) NOT NULL,
    max_aggregates integer DEFAULT 50 NOT NULL,
    miss_threshold_daily integer DEFAULT 3 NOT NULL,
    miss_threshold_weekly integer DEFAULT 5 NOT NULL,
    schema_drift_interval_hours integer DEFAULT 24 NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    llm_config_id uuid,
    max_ai_recommendations integer DEFAULT 5 NOT NULL,
    canvas_layout jsonb DEFAULT '{}'::jsonb NOT NULL,
    deployed_version_id uuid,
    last_deployed_at timestamp with time zone,
    predictive_eviction_policy character varying(32) DEFAULT 'predicted_first'::character varying NOT NULL,
    predictive_storage_budget_bytes bigint,
    predictive_storage_budget_count integer,
    predictive_requires_approval boolean DEFAULT false NOT NULL,
    predictive_built_for_version_id uuid,
    pocket_size_budget_bytes bigint,
    glossary_max_distinct integer DEFAULT 50 NOT NULL,
    include_all_measures boolean DEFAULT true NOT NULL,
    expose_kpis_inline boolean DEFAULT false NOT NULL,
    fiscal_year_start_month integer,
    deploy_epoch integer DEFAULT 0 NOT NULL,
    dependency_revision bigint DEFAULT 0 NOT NULL,
    data_epoch integer DEFAULT 0 NOT NULL,
    predictive_built_for_epoch integer,
    data_refreshed_at timestamp with time zone,
    catalog_import_provenance jsonb DEFAULT '[]'::jsonb NOT NULL,
    default_drill_dimension_ids jsonb,
    public_glossary_policy jsonb DEFAULT '{}'::jsonb NOT NULL,
    require_persona boolean DEFAULT false NOT NULL,
    last_published_version_id uuid,
    source_update_epoch bigint DEFAULT '0'::bigint NOT NULL,
    security_epoch bigint DEFAULT '0'::bigint NOT NULL,
    CONSTRAINT ck_models_fiscal_start_month CHECK (((fiscal_year_start_month IS NULL) OR ((fiscal_year_start_month >= 1) AND (fiscal_year_start_month <= 12)))),
    CONSTRAINT models_pkey PRIMARY KEY (id),
    CONSTRAINT models_project_id_slug_key UNIQUE (project_id, slug)
);

CREATE TABLE IF NOT EXISTS named_queries (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    model_id uuid NOT NULL,
    name character varying(255) NOT NULL,
    display_name character varying(255),
    description text,
    display_folder character varying(255),
    definition_sql text NOT NULL,
    output_columns jsonb,
    shape character varying(16) DEFAULT 'projection'::character varying NOT NULL,
    row_cap integer,
    column_cap integer,
    certification_status character varying(32) DEFAULT 'draft'::character varying NOT NULL,
    created_by character varying(255),
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT named_queries_pkey PRIMARY KEY (id)
);

CREATE TABLE IF NOT EXISTS named_query_artifacts (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    named_query_id uuid NOT NULL,
    target_id uuid NOT NULL,
    physical_table_name character varying(512) NOT NULL,
    target_schema character varying(255),
    row_manifest jsonb,
    row_count bigint,
    status character varying(32) DEFAULT 'stale'::character varying NOT NULL,
    failure_reason text,
    active_refresh_run_id uuid,
    last_refresh_at timestamp with time zone,
    retired_at timestamp with time zone,
    built_for_version_id uuid,
    built_for_epoch integer,
    proven_as_of_watermark character varying(128),
    built_from_source_tables jsonb,
    source_update_epoch bigint,
    source_invalidated_at timestamp with time zone,
    source_update_retry_at timestamp with time zone,
    source_update_build jsonb,
    built_from_source_connection_id uuid,
    source_update_was_servable boolean,
    source_update_previous_manifest jsonb,
    reuse_version_id uuid,
    reuse_epoch integer,
    build_select_sql text,
    publication_rebuild boolean DEFAULT false NOT NULL,
    CONSTRAINT ck_named_query_artifacts_status CHECK (status IN ('fresh', 'stale', 'invalidating', 'failed')),
    CONSTRAINT named_query_artifacts_pkey PRIMARY KEY (id)
);

CREATE TABLE IF NOT EXISTS named_query_refresh_policies (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    named_query_id uuid NOT NULL,
    cron_expression character varying(128),
    is_enabled boolean DEFAULT false NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT named_query_refresh_policies_named_query_id_key UNIQUE (named_query_id),
    CONSTRAINT named_query_refresh_policies_pkey PRIMARY KEY (id)
);

CREATE TABLE IF NOT EXISTS named_query_refresh_runs (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    named_query_id uuid NOT NULL,
    refresh_mode character varying(32) NOT NULL,
    status character varying(32) DEFAULT 'running'::character varying NOT NULL,
    started_at timestamp with time zone DEFAULT now() NOT NULL,
    completed_at timestamp with time zone,
    rows_written bigint,
    bytes_processed bigint,
    error_message text,
    triggered_by character varying(32) DEFAULT 'scheduler'::character varying NOT NULL,
    CONSTRAINT named_query_refresh_runs_pkey PRIMARY KEY (id)
);

CREATE TABLE IF NOT EXISTS named_set_deleted_certifications (
    model_id uuid NOT NULL,
    named_set_id uuid NOT NULL,
    certification_status character varying(32) NOT NULL,
    snapshot jsonb NOT NULL,
    recorded_at timestamp with time zone DEFAULT now(),
    CONSTRAINT named_set_deleted_certifications_pkey PRIMARY KEY (model_id, named_set_id)
);

CREATE TABLE IF NOT EXISTS named_set_deletions (
    token uuid NOT NULL,
    model_id uuid NOT NULL,
    named_set_id uuid NOT NULL,
    actor_id character varying(255) NOT NULL,
    expires_at timestamp with time zone NOT NULL,
    snapshot jsonb NOT NULL,
    CONSTRAINT named_set_deletions_pkey PRIMARY KEY (token)
);

CREATE TABLE IF NOT EXISTS named_set_usage (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    named_set_id uuid NOT NULL,
    workbook_id character varying(255),
    worksheet character varying(255),
    cell_reference character varying(64),
    usage_type character varying(32) NOT NULL,
    reported_by character varying(255),
    reported_at timestamp with time zone DEFAULT now() NOT NULL,
    actor_account_id uuid,
    CONSTRAINT named_set_usage_pkey PRIMARY KEY (id)
);

CREATE TABLE IF NOT EXISTS named_set_versions (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    named_set_id uuid NOT NULL,
    version_number integer NOT NULL,
    changed_by character varying(255),
    changed_at timestamp with time zone DEFAULT now() NOT NULL,
    change_summary text,
    snapshot jsonb NOT NULL,
    CONSTRAINT named_set_versions_pkey PRIMARY KEY (id),
    CONSTRAINT uq_named_set_version_number UNIQUE (named_set_id, version_number)
);

CREATE TABLE IF NOT EXISTS named_sets (
    id uuid NOT NULL,
    model_id uuid NOT NULL,
    name character varying(255) NOT NULL,
    display_name character varying(255),
    description text,
    display_folder character varying(255),
    scope integer DEFAULT 1 NOT NULL,
    expression text NOT NULL,
    dimensions text,
    created_at timestamp with time zone DEFAULT now(),
    updated_at timestamp with time zone DEFAULT now(),
    builder_definition jsonb,
    list_type character varying(32) DEFAULT 'advanced_mdx'::character varying,
    certification_status character varying(32) DEFAULT 'draft'::character varying NOT NULL,
    owner_user_id character varying(255),
    replacement_id uuid,
    CONSTRAINT named_sets_model_id_name_key UNIQUE (model_id, name),
    CONSTRAINT named_sets_pkey PRIMARY KEY (id)
);

CREATE TABLE IF NOT EXISTS notification_deliveries (
    id uuid NOT NULL,
    route_id uuid,
    project_id uuid,
    event_type character varying(64) NOT NULL,
    channel_type character varying(16) NOT NULL,
    target text,
    status character varying(16) NOT NULL,
    error_message text,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    subject text,
    message text,
    dedup_key character varying(512),
    attempts integer DEFAULT 1 NOT NULL,
    next_attempt_at timestamp with time zone,
    CONSTRAINT notification_deliveries_pkey PRIMARY KEY (id)
);

CREATE TABLE IF NOT EXISTS notification_dispatch_dedup (
    dedup_key character varying(512) NOT NULL,
    last_dispatched_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT notification_dispatch_dedup_pkey PRIMARY KEY (dedup_key)
);

CREATE TABLE IF NOT EXISTS notification_routes (
    id uuid NOT NULL,
    event_type character varying(64) NOT NULL,
    channel_type character varying(16) NOT NULL,
    channel_config jsonb NOT NULL,
    enabled boolean DEFAULT true NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    project_id uuid,
    CONSTRAINT notification_routes_pkey PRIMARY KEY (id)
);

CREATE TABLE IF NOT EXISTS pending_kpi_reeval (
    id uuid NOT NULL,
    model_id uuid NOT NULL,
    project_id uuid NOT NULL,
    requested_for_epoch integer NOT NULL,
    requested_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT pending_kpi_reeval_pkey PRIMARY KEY (id),
    CONSTRAINT uq_pending_kpi_reeval_model UNIQUE (model_id)
);

CREATE TABLE IF NOT EXISTS persona_tag_restrictions (
    persona_id uuid NOT NULL,
    data_tag_id uuid NOT NULL,
    CONSTRAINT persona_tag_restrictions_pkey PRIMARY KEY (persona_id, data_tag_id)
);

CREATE TABLE IF NOT EXISTS persona_users (
    persona_id uuid NOT NULL,
    user_id uuid NOT NULL,
    CONSTRAINT persona_users_pkey PRIMARY KEY (persona_id, user_id)
);

CREATE TABLE IF NOT EXISTS personal_access_tokens (
    id uuid NOT NULL,
    user_id uuid NOT NULL,
    token_hash character varying(255) NOT NULL,
    token_prefix character varying(32) NOT NULL,
    label character varying(255) DEFAULT ''::character varying NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    expires_at timestamp with time zone NOT NULL,
    last_used_at timestamp with time zone,
    revoked_at timestamp with time zone,
    ntlm_hash_encrypted bytea,
    CONSTRAINT personal_access_tokens_pkey PRIMARY KEY (id)
);

CREATE TABLE IF NOT EXISTS personas (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    model_id uuid NOT NULL,
    name character varying(255) NOT NULL,
    description text,
    included_measure_ids jsonb DEFAULT '[]'::jsonb NOT NULL,
    included_dimension_ids jsonb DEFAULT '[]'::jsonb NOT NULL,
    included_hierarchy_ids jsonb DEFAULT '[]'::jsonb NOT NULL,
    audience_roles jsonb DEFAULT '[]'::jsonb NOT NULL,
    default_filters_by_id jsonb DEFAULT '{}'::jsonb NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    bypass_row_security boolean DEFAULT false NOT NULL,
    slug character varying(64) NOT NULL,
    includes_hidden_columns boolean DEFAULT false NOT NULL,
    no_dimension_access boolean DEFAULT false NOT NULL,
    no_measure_access boolean DEFAULT false NOT NULL,
    no_hierarchy_access boolean DEFAULT false NOT NULL,
    is_builtin_technical boolean DEFAULT false NOT NULL,
    CONSTRAINT ck_persona_technical_hidden_columns CHECK (((NOT includes_hidden_columns) OR is_builtin_technical)),
    CONSTRAINT perspectives_pkey PRIMARY KEY (id),
    CONSTRAINT uq_persona_model_name UNIQUE (model_id, name),
    CONSTRAINT uq_persona_model_slug UNIQUE (model_id, slug)
);

CREATE TABLE IF NOT EXISTS physical_cleanup_tasks (
    id uuid NOT NULL,
    artifact_kind character varying(16) NOT NULL,
    artifact_id uuid NOT NULL,
    model_id uuid NOT NULL,
    project_id uuid NOT NULL,
    connection_id uuid NOT NULL,
    connection_type character varying(32) NOT NULL,
    connection_display_name character varying(255) NOT NULL,
    encrypted_credentials bytea NOT NULL,
    connection_config jsonb DEFAULT '{}'::jsonb NOT NULL,
    target_schema character varying(512) NOT NULL,
    qualified_table_name character varying(1024) NOT NULL,
    requested_by character varying(32) NOT NULL,
    status character varying(16) DEFAULT 'pending'::character varying NOT NULL,
    attempts integer DEFAULT 0 NOT NULL,
    requested_at timestamp with time zone DEFAULT now() NOT NULL,
    last_attempt_at timestamp with time zone,
    next_attempt_at timestamp with time zone,
    completed_at timestamp with time zone,
    error_message text,
    CONSTRAINT ck_physical_cleanup_tasks_artifact_kind CHECK (artifact_kind IN ('aggregate', 'pocket', 'named_query')),
    CONSTRAINT ck_physical_cleanup_tasks_status CHECK (status IN ('pending', 'failed', 'succeeded')),
    CONSTRAINT physical_cleanup_tasks_pkey PRIMARY KEY (id)
);

CREATE TABLE IF NOT EXISTS pocket_definitions (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    model_id uuid NOT NULL,
    target_id uuid NOT NULL,
    physical_table_name character varying(512) NOT NULL,
    target_schema character varying(255),
    defining_sql text NOT NULL,
    query_fingerprint character varying(64) NOT NULL,
    row_count bigint,
    storage_bytes bigint,
    refresh_policy character varying(32) DEFAULT 'schedule'::character varying NOT NULL,
    refresh_cron character varying(128),
    incremental_column character varying(255),
    incremental_lookback_hours integer,
    ttl_days integer DEFAULT 14 NOT NULL,
    status character varying(32) DEFAULT 'fresh'::character varying NOT NULL,
    failure_reason text,
    last_refresh_at timestamp with time zone,
    last_access_at timestamp with time zone,
    last_match_at timestamp with time zone,
    hit_count bigint DEFAULT '0'::bigint NOT NULL,
    time_saved_ms_total bigint DEFAULT '0'::bigint NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    retired_at timestamp with time zone,
    predicate_set_hash character varying(64) NOT NULL,
    persona_id uuid,
    row_manifest jsonb,
    active_refresh_run_id uuid,
    built_for_version_id uuid,
    built_for_epoch integer,
    include_fact_key boolean DEFAULT false NOT NULL,
    population_eligibility character varying(16) DEFAULT 'unknown'::character varying NOT NULL,
    population_eligibility_reason text,
    population_proof_fingerprint character varying(64),
    proven_as_of_watermark character varying(128),
    creation_origin character varying(16) DEFAULT 'unknown'::character varying NOT NULL,
    built_for_storage_binding jsonb DEFAULT '{}'::jsonb,
    fact_group_id uuid,
    created_by uuid,
    population_predicates jsonb,
    built_from_source_tables jsonb,
    source_update_epoch bigint,
    source_invalidated_at timestamp with time zone,
    source_update_retry_at timestamp with time zone,
    source_update_build jsonb,
    built_from_source_connection_id uuid,
    source_update_was_servable boolean,
    source_update_previous_manifest jsonb,
    invalidation_reason text,
    reuse_version_id uuid,
    reuse_epoch integer,
    build_select_sql text,
    publication_rebuild boolean DEFAULT false NOT NULL,
    CONSTRAINT ck_pocket_definitions_population_eligibility CHECK (population_eligibility IN ('unknown', 'eligible', 'ineligible')),
    CONSTRAINT ck_pocket_definitions_status CHECK (status IN ('fresh', 'stale', 'invalidating', 'failed', 'ineligible')),
    CONSTRAINT pocket_definitions_pkey PRIMARY KEY (id)
);

CREATE TABLE IF NOT EXISTS pocket_predicates (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    pocket_definition_id uuid NOT NULL,
    column_name character varying(255) NOT NULL,
    operator character varying(16) NOT NULL,
    value_json jsonb NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT pocket_predicates_pkey PRIMARY KEY (id),
    CONSTRAINT pocket_predicates_pocket_definition_id_column_name_operator_key UNIQUE (pocket_definition_id, column_name, operator, value_json)
);

CREATE TABLE IF NOT EXISTS pocket_refresh_policies (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    pocket_definition_id uuid NOT NULL,
    cron_expression character varying(128),
    is_enabled boolean DEFAULT false NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT pocket_refresh_policies_pkey PRIMARY KEY (id),
    CONSTRAINT pocket_refresh_policies_pocket_definition_id_key UNIQUE (pocket_definition_id)
);

CREATE TABLE IF NOT EXISTS pocket_refresh_runs (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    pocket_definition_id uuid NOT NULL,
    refresh_mode character varying(32) NOT NULL,
    status character varying(32) DEFAULT 'running'::character varying NOT NULL,
    started_at timestamp with time zone DEFAULT now() NOT NULL,
    completed_at timestamp with time zone,
    rows_written bigint,
    bytes_processed bigint,
    error_message text,
    triggered_by character varying(32) DEFAULT 'scheduler'::character varying NOT NULL,
    CONSTRAINT pocket_refresh_runs_pkey PRIMARY KEY (id)
);

CREATE TABLE IF NOT EXISTS project_agent_configs (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    project_id uuid NOT NULL,
    enabled boolean DEFAULT false NOT NULL,
    display_name character varying(255),
    project_brief text,
    agent_role text DEFAULT 'data analyst'::text NOT NULL,
    tone_preset character varying(32) DEFAULT 'professional'::character varying NOT NULL,
    tone_overrides text,
    brand_guidelines text,
    safety_policy text,
    content_rules text,
    default_locale character varying(16),
    disclosure_text text,
    webhook_url text,
    webhook_signing_secret bytea,
    primary_model_id uuid,
    answer_llm_config_id uuid,
    judge_llm_config_id uuid,
    judge_mode character varying(16) DEFAULT 'sync'::character varying NOT NULL,
    judge_rubric_id uuid,
    judge_block_visibility character varying(16) DEFAULT 'transparent'::character varying NOT NULL,
    show_thought_process boolean DEFAULT true NOT NULL,
    show_semantic_query boolean DEFAULT true NOT NULL,
    show_physical_query boolean DEFAULT true NOT NULL,
    feedback_enabled boolean DEFAULT true NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    conversation_retention_days integer DEFAULT 30 NOT NULL,
    enable_agent_log_screen boolean DEFAULT false NOT NULL,
    session_history_depth integer DEFAULT 20 NOT NULL,
    daily_token_budget integer DEFAULT 0 NOT NULL,
    daily_cost_budget_usd numeric(10,2) DEFAULT '0'::numeric NOT NULL,
    max_query_complexity integer DEFAULT 0 NOT NULL,
    agent_output_format text DEFAULT 'json'::text NOT NULL,
    chart_type_selector text DEFAULT 'auto'::text NOT NULL,
    chart_max_rows integer DEFAULT 500 NOT NULL,
    chart_color_palette text DEFAULT 'default'::text NOT NULL,
    chart_size text DEFAULT 'md'::text NOT NULL,
    include_data_table boolean DEFAULT true NOT NULL,
    aggregate_llm_config_id uuid,
    glossary_llm_config_id uuid,
    chart_renderer text DEFAULT 'echarts'::text NOT NULL,
    webhook_event_filters jsonb DEFAULT '["*"]'::jsonb,
    query_shapes jsonb,
    planner_guidance text,
    CONSTRAINT ck_project_agent_configs_judge_mode CHECK (judge_mode IN ('sync', 'async', 'off')),
    CONSTRAINT project_agent_configs_pkey PRIMARY KEY (id),
    CONSTRAINT project_agent_configs_project_id_key UNIQUE (project_id)
);

CREATE TABLE IF NOT EXISTS project_agent_model_contexts (
    project_id uuid NOT NULL,
    model_id uuid NOT NULL,
    model_overview text,
    analytical_capabilities text,
    abbreviation_conflict_rules text,
    example_questions jsonb DEFAULT '[]'::jsonb NOT NULL,
    calendar_aliases jsonb DEFAULT '[]'::jsonb NOT NULL,
    dimension_aliases jsonb DEFAULT '[]'::jsonb NOT NULL,
    derived_at timestamp with time zone,
    published_at timestamp with time zone,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT project_agent_model_contexts_pkey PRIMARY KEY (project_id, model_id)
);

CREATE TABLE IF NOT EXISTS project_agent_models (
    project_id uuid NOT NULL,
    model_id uuid NOT NULL,
    added_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT project_agent_models_pkey PRIMARY KEY (project_id, model_id)
);

CREATE TABLE IF NOT EXISTS project_connections (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    project_id uuid NOT NULL,
    display_name character varying(255) NOT NULL,
    connection_type character varying(32) NOT NULL,
    encrypted_credentials bytea NOT NULL,
    config jsonb DEFAULT '{}'::jsonb NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT project_connections_pkey PRIMARY KEY (id)
);

CREATE TABLE IF NOT EXISTS project_cross_model_recipes (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    project_id uuid NOT NULL,
    name character varying(255) NOT NULL,
    description text,
    parameters jsonb DEFAULT '[]'::jsonb NOT NULL,
    steps jsonb DEFAULT '[]'::jsonb NOT NULL,
    notes text,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    combine jsonb,
    semantic_program jsonb,
    CONSTRAINT project_cross_model_recipes_pkey PRIMARY KEY (id),
    CONSTRAINT uq_cross_model_recipe_project_name UNIQUE (project_id, name)
);

CREATE TABLE IF NOT EXISTS project_persona_model_scopes (
    id uuid NOT NULL,
    project_persona_id uuid NOT NULL,
    model_id uuid NOT NULL,
    included_measure_ids jsonb DEFAULT '[]'::jsonb NOT NULL,
    included_dimension_ids jsonb DEFAULT '[]'::jsonb NOT NULL,
    CONSTRAINT project_persona_model_scopes_pkey PRIMARY KEY (id),
    CONSTRAINT uq_project_persona_model_scope UNIQUE (project_persona_id, model_id)
);

CREATE TABLE IF NOT EXISTS project_personas (
    id uuid NOT NULL,
    project_id uuid NOT NULL,
    name character varying(255) NOT NULL,
    slug character varying(64) NOT NULL,
    description text,
    created_at timestamp with time zone DEFAULT now(),
    updated_at timestamp with time zone DEFAULT now(),
    CONSTRAINT project_personas_pkey PRIMARY KEY (id),
    CONSTRAINT uq_project_persona_name UNIQUE (project_id, name),
    CONSTRAINT uq_project_persona_slug UNIQUE (project_id, slug)
);

CREATE TABLE IF NOT EXISTS project_settings (
    project_id uuid NOT NULL,
    key character varying(128) NOT NULL,
    value_json jsonb NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_by character varying(255),
    CONSTRAINT project_settings_pkey PRIMARY KEY (project_id, key)
);

CREATE TABLE IF NOT EXISTS projects (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    slug character varying(64) NOT NULL,
    display_name character varying(255) NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    is_active boolean DEFAULT true NOT NULL,
    pocket_size_budget_bytes bigint,
    CONSTRAINT projects_pkey PRIMARY KEY (id),
    CONSTRAINT projects_slug_key UNIQUE (slug)
);

CREATE TABLE IF NOT EXISTS quantile_coverage (
    id uuid NOT NULL,
    aggregate_column_id uuid NOT NULL,
    aggregate_definition_id uuid NOT NULL,
    measure_id uuid,
    semantic_measure_name character varying(255) NOT NULL,
    input_expression_fingerprint character varying(512) NOT NULL,
    fraction character varying(64) NOT NULL,
    method character varying(16) NOT NULL,
    order_direction character varying(4) DEFAULT 'asc'::character varying NOT NULL,
    null_policy character varying(16) DEFAULT 'ignore_nulls'::character varying NOT NULL,
    value_type character varying(64),
    value_collation character varying(64),
    timezone character varying(64),
    exactness character varying(24) DEFAULT 'unknown'::character varying NOT NULL,
    algorithm character varying(32),
    algorithm_version character varying(32),
    build_source_dialect character varying(32),
    build_model_version character varying(64),
    refresh_run_id uuid,
    coverage_schema_version integer DEFAULT 1 NOT NULL,
    created_at timestamp with time zone DEFAULT now(),
    updated_at timestamp with time zone DEFAULT now(),
    CONSTRAINT ck_quantile_coverage_direction CHECK (order_direction IN ('asc', 'desc')),
    CONSTRAINT ck_quantile_coverage_exactness CHECK (exactness IN ('exact', 'bounded_approximate', 'unknown')),
    CONSTRAINT ck_quantile_coverage_fraction_format CHECK (((fraction)::text ~ '^[0-9]+(\.[0-9]+)?$'::text)),
    CONSTRAINT ck_quantile_coverage_method CHECK (method IN ('continuous', 'discrete')),
    CONSTRAINT ck_quantile_coverage_null_policy CHECK (null_policy IN ('ignore_nulls', 'respect_nulls')),
    CONSTRAINT quantile_coverage_pkey PRIMARY KEY (id),
    CONSTRAINT uq_quantile_coverage_column UNIQUE (aggregate_column_id)
);

CREATE TABLE IF NOT EXISTS query_logs (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    model_id uuid,
    user_identity character varying(255),
    protocol character varying(16) NOT NULL,
    raw_query text NOT NULL,
    query_fingerprint character varying(64) NOT NULL,
    route_type character varying(32) NOT NULL,
    aggregate_id uuid,
    rewritten_query text,
    execution_ms integer,
    rows_returned bigint,
    bytes_processed bigint,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    pocket_id uuid,
    persona_id uuid,
    security_rules_applied jsonb,
    status character varying(16) DEFAULT 'success'::character varying NOT NULL,
    error_type character varying(64),
    error_detail text,
    client_kind character varying(32),
    cache_status character varying(16),
    named_query_id uuid,
    named_query_fallback_reason character varying(128),
    response_ms integer,
    parent_log_id uuid,
    required_grain jsonb,
    requires_exact_grain boolean,
    fact_group_id text,
    actor_identity character varying(255),
    display_identity character varying(255),
    actor_account_id uuid,
    CONSTRAINT query_logs_pkey PRIMARY KEY (id)
);

CREATE TABLE IF NOT EXISTS query_miss_logs (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    model_id uuid,
    query_fingerprint character varying(64) NOT NULL,
    miss_reason text NOT NULL,
    normalized_query text,
    requested_dimensions jsonb,
    requested_measures jsonb,
    requested_grain jsonb,
    occurrence_count integer DEFAULT 1 NOT NULL,
    first_seen_at timestamp with time zone DEFAULT now() NOT NULL,
    last_seen_at timestamp with time zone DEFAULT now() NOT NULL,
    candidate_aggregate_id uuid,
    persona_id uuid,
    predicates_json jsonb,
    has_unresolvable_where boolean DEFAULT false NOT NULL,
    has_complex_sql boolean DEFAULT false NOT NULL,
    predicate_variants_json jsonb,
    miss_reason_counts_json jsonb,
    served_version_id uuid,
    served_deploy_epoch integer,
    CONSTRAINT query_miss_logs_pkey PRIMARY KEY (id),
    CONSTRAINT uq_query_miss_logs_model_fingerprint_persona UNIQUE NULLS NOT DISTINCT (model_id, query_fingerprint, persona_id)
);

CREATE TABLE IF NOT EXISTS refresh_batches (
    id uuid NOT NULL,
    tenant_id text NOT NULL,
    project_id uuid NOT NULL,
    model_id uuid NOT NULL,
    actor text NOT NULL,
    owner_process_id uuid NOT NULL,
    status text NOT NULL,
    children jsonb NOT NULL,
    lease_until timestamp with time zone NOT NULL,
    finished_at timestamp with time zone,
    error_text text,
    CONSTRAINT refresh_batches_pkey PRIMARY KEY (id)
);

CREATE TABLE IF NOT EXISTS refresh_dependencies (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    upstream_aggregate_id uuid NOT NULL,
    downstream_aggregate_id uuid NOT NULL,
    created_at timestamp with time zone DEFAULT now(),
    CONSTRAINT refresh_dependencies_pkey PRIMARY KEY (id),
    CONSTRAINT uq_refresh_dep UNIQUE (upstream_aggregate_id, downstream_aggregate_id)
);

CREATE TABLE IF NOT EXISTS refresh_sla_configs (
    id uuid NOT NULL,
    model_id uuid NOT NULL,
    target_completion_time character varying(5) NOT NULL,
    grace_period_minutes integer DEFAULT 15 NOT NULL,
    max_retries integer DEFAULT 1 NOT NULL,
    alert_on_breach boolean DEFAULT true NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    last_breach_alerted_on date,
    last_breach_resolved_at timestamp with time zone,
    last_breach_episode_opened_on date,
    CONSTRAINT refresh_sla_configs_model_id_key UNIQUE (model_id),
    CONSTRAINT refresh_sla_configs_pkey PRIMARY KEY (id)
);

CREATE TABLE IF NOT EXISTS route_logs (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    query_log_id uuid,
    route_stage character varying(64) NOT NULL,
    detail jsonb,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT route_logs_pkey PRIMARY KEY (id)
);

CREATE TABLE IF NOT EXISTS row_security_rules (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    model_id uuid NOT NULL,
    name character varying(255) NOT NULL,
    dimension_path character varying(255) NOT NULL,
    rule_type character varying(16) NOT NULL,
    predicate_expression text,
    applies_to_roles jsonb,
    mapping_table_id uuid,
    mapping_user_column character varying(255),
    mapping_value_column character varying(255),
    is_enabled boolean DEFAULT true NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    attribute_source text DEFAULT 'jwt_role'::text NOT NULL,
    attribute_claim_name text,
    CONSTRAINT row_security_rules_shape_check CHECK (((((rule_type)::text = 'role_predicate'::text) AND (predicate_expression IS NOT NULL) AND (applies_to_roles IS NOT NULL) AND (mapping_table_id IS NULL) AND (mapping_user_column IS NULL) AND (mapping_value_column IS NULL)) OR (((rule_type)::text = 'user_mapping'::text) AND (predicate_expression IS NULL) AND (applies_to_roles IS NULL) AND (mapping_table_id IS NOT NULL) AND (mapping_user_column IS NOT NULL) AND (mapping_value_column IS NOT NULL)))),
    CONSTRAINT row_security_rules_pkey PRIMARY KEY (id),
    CONSTRAINT uq_row_security_rules_model_name UNIQUE (model_id, name)
);

CREATE TABLE IF NOT EXISTS saved_pivot_views (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    model_id uuid NOT NULL,
    name character varying(255) NOT NULL,
    measure_id character varying(36) NOT NULL,
    row_dim_ids text DEFAULT '[]'::text NOT NULL,
    col_dim_ids text DEFAULT '[]'::text NOT NULL,
    config_json text,
    created_by character varying(255) NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    is_shared boolean DEFAULT false NOT NULL,
    CONSTRAINT saved_pivot_views_pkey PRIMARY KEY (id)
);

CREATE TABLE IF NOT EXISTS saved_queries (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    model_id uuid NOT NULL,
    name character varying(255) NOT NULL,
    description text,
    query_text text NOT NULL,
    query_type character varying(16) DEFAULT 'sql'::character varying NOT NULL,
    created_by character varying(255) NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    is_shared boolean DEFAULT false NOT NULL,
    CONSTRAINT saved_queries_pkey PRIMARY KEY (id)
);

CREATE TABLE IF NOT EXISTS schema_change_events (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    model_id uuid NOT NULL,
    source_id uuid,
    table_name character varying(512),
    change_type character varying(32) NOT NULL,
    is_breaking boolean DEFAULT false NOT NULL,
    detail jsonb DEFAULT '{}'::jsonb NOT NULL,
    detected_at timestamp with time zone DEFAULT now() NOT NULL,
    acknowledged_at timestamp with time zone,
    CONSTRAINT schema_change_events_pkey PRIMARY KEY (id)
);

CREATE TABLE IF NOT EXISTS scratchpad_measures (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    model_id uuid NOT NULL,
    name character varying(255) NOT NULL,
    display_name character varying(255),
    expression text NOT NULL,
    data_type character varying(32) DEFAULT 'numeric'::character varying NOT NULL,
    format text,
    created_by character varying(255) NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT scratchpad_measures_pkey PRIMARY KEY (id),
    CONSTRAINT uq_scratchpad_measure UNIQUE (model_id, created_by, name)
);

CREATE TABLE IF NOT EXISTS solidatus_connections (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    project_id uuid NOT NULL,
    model_id uuid NOT NULL,
    display_name character varying(255) NOT NULL,
    base_url text NOT NULL,
    auth_type character varying(32) DEFAULT 'bearer_token'::character varying NOT NULL,
    encrypted_credentials bytea NOT NULL,
    workspace_id text,
    model_ref text,
    sync_scope character varying(32) DEFAULT 'model'::character varying NOT NULL,
    is_active boolean DEFAULT true NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT solidatus_connections_pkey PRIMARY KEY (id)
);

CREATE TABLE IF NOT EXISTS solidatus_object_mappings (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    connection_id uuid NOT NULL,
    tessallite_object_type character varying(64) NOT NULL,
    tessallite_object_id text NOT NULL,
    tessallite_stable_key text NOT NULL,
    solidatus_object_id text,
    solidatus_object_ref text,
    last_payload_hash text NOT NULL,
    last_synced_at timestamp with time zone DEFAULT now() NOT NULL,
    last_sync_run_id uuid,
    is_deprecated boolean DEFAULT false NOT NULL,
    CONSTRAINT solidatus_object_mappings_connection_id_tessallite_object_t_key UNIQUE (connection_id, tessallite_object_type, tessallite_object_id),
    CONSTRAINT solidatus_object_mappings_pkey PRIMARY KEY (id)
);

CREATE TABLE IF NOT EXISTS solidatus_sync_runs (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    connection_id uuid NOT NULL,
    project_id uuid NOT NULL,
    model_id uuid,
    mode character varying(32) NOT NULL,
    status character varying(32) NOT NULL,
    started_at timestamp with time zone DEFAULT now() NOT NULL,
    finished_at timestamp with time zone,
    tessallite_snapshot_hash text,
    solidatus_target_ref text,
    nodes_total integer DEFAULT 0 NOT NULL,
    edges_total integer DEFAULT 0 NOT NULL,
    nodes_created integer DEFAULT 0 NOT NULL,
    nodes_updated integer DEFAULT 0 NOT NULL,
    edges_created integer DEFAULT 0 NOT NULL,
    edges_updated integer DEFAULT 0 NOT NULL,
    error_message text,
    result_json jsonb DEFAULT '{}'::jsonb NOT NULL,
    CONSTRAINT solidatus_sync_runs_pkey PRIMARY KEY (id)
);

CREATE TABLE IF NOT EXISTS source_column_statistics (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    source_statistics_id uuid NOT NULL,
    model_column_id uuid NOT NULL,
    distinct_count bigint,
    null_ratio double precision,
    min_value text,
    max_value text,
    top_values jsonb DEFAULT '[]'::jsonb NOT NULL,
    computed_at timestamp with time zone DEFAULT now(),
    sample_rows bigint,
    sample_covers_table boolean,
    last_error text,
    distinct_count_estimated boolean,
    CONSTRAINT source_column_statistics_pkey PRIMARY KEY (id),
    CONSTRAINT uq_source_column_statistics_table_column UNIQUE (source_statistics_id, model_column_id)
);

CREATE TABLE IF NOT EXISTS source_join_statistics (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    data_source_id uuid NOT NULL,
    join_id uuid NOT NULL,
    selectivity double precision,
    left_distinct_count bigint,
    right_distinct_count bigint,
    match_ratio double precision,
    computed_at timestamp with time zone DEFAULT now(),
    last_error text,
    CONSTRAINT source_join_statistics_join_id_key UNIQUE (join_id),
    CONSTRAINT source_join_statistics_pkey PRIMARY KEY (id)
);

CREATE TABLE IF NOT EXISTS source_observations (
    source_id uuid NOT NULL,
    physical_name character varying(512) NOT NULL,
    answered_by bigint NOT NULL,
    present boolean NOT NULL,
    CONSTRAINT source_observations_pkey PRIMARY KEY (source_id, physical_name)
);

CREATE TABLE IF NOT EXISTS source_statistics (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    data_source_id uuid NOT NULL,
    model_table_id uuid NOT NULL,
    row_count bigint,
    table_size_bytes bigint,
    refresh_cadence character varying(16) DEFAULT 'manual'::character varying NOT NULL,
    last_refreshed_at timestamp with time zone,
    next_refresh_at timestamp with time zone,
    last_error text,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    row_count_estimated boolean,
    CONSTRAINT source_statistics_pkey PRIMARY KEY (id),
    CONSTRAINT uq_source_statistics_source_table UNIQUE (data_source_id, model_table_id)
);

CREATE TABLE IF NOT EXISTS source_update_tokens (
    id uuid NOT NULL,
    token_hash character varying(64) NOT NULL,
    label character varying(255) NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    revoked_at timestamp with time zone,
    CONSTRAINT source_update_tokens_pkey PRIMARY KEY (id),
    CONSTRAINT source_update_tokens_token_hash_key UNIQUE (token_hash)
);

CREATE TABLE IF NOT EXISTS tenant_settings (
    key character varying(128) NOT NULL,
    value_json jsonb NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_by character varying(255),
    CONSTRAINT tenant_settings_pkey PRIMARY KEY (key)
);

CREATE TABLE IF NOT EXISTS user_access_bindings (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    user_identity character varying(255) NOT NULL,
    role character varying(32) NOT NULL,
    project_id uuid,
    model_id uuid,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    source character varying(16) DEFAULT 'manual'::character varying NOT NULL,
    CONSTRAINT uq_access_binding_scope UNIQUE (user_identity, project_id, model_id),
    CONSTRAINT user_access_bindings_pkey PRIMARY KEY (id)
);

CREATE TABLE IF NOT EXISTS user_defined_attribute_column_refs (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    attribute_id uuid NOT NULL,
    column_id uuid NOT NULL,
    CONSTRAINT user_defined_attribute_column_refs_attribute_id_column_id_key UNIQUE (attribute_id, column_id),
    CONSTRAINT user_defined_attribute_column_refs_pkey PRIMARY KEY (id)
);

CREATE TABLE IF NOT EXISTS user_defined_attributes (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    model_id uuid NOT NULL,
    table_id uuid NOT NULL,
    name character varying(255) NOT NULL,
    expression text NOT NULL,
    output_data_type character varying(20) NOT NULL,
    description text,
    validated boolean DEFAULT false NOT NULL,
    validation_error text,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    is_generated boolean DEFAULT false NOT NULL,
    CONSTRAINT user_defined_attributes_model_id_table_id_name_key UNIQUE (model_id, table_id, name),
    CONSTRAINT user_defined_attributes_pkey PRIMARY KEY (id)
);

CREATE TABLE IF NOT EXISTS user_entity_preferences (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    user_id character varying(255) NOT NULL,
    model_id uuid NOT NULL,
    entity_type character varying(32) NOT NULL,
    entity_id uuid NOT NULL,
    preference_type character varying(32) NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT uq_user_entity_pref UNIQUE (user_id, model_id, entity_type, entity_id, preference_type),
    CONSTRAINT user_entity_preferences_pkey PRIMARY KEY (id)
);

CREATE TABLE IF NOT EXISTS webhook_deliveries (
    id uuid NOT NULL,
    endpoint_id uuid NOT NULL,
    event_type character varying(64) NOT NULL,
    payload jsonb NOT NULL,
    status character varying(16) DEFAULT 'pending'::character varying NOT NULL,
    attempts integer DEFAULT 0 NOT NULL,
    last_attempt_at timestamp with time zone,
    response_code integer,
    error_message text,
    created_at timestamp with time zone DEFAULT now(),
    next_attempt_at timestamp with time zone,
    signing_secret_snapshot bytea,
    destination_url_snapshot text,
    CONSTRAINT webhook_deliveries_pkey PRIMARY KEY (id)
);

CREATE TABLE IF NOT EXISTS webhook_endpoints (
    id uuid NOT NULL,
    name character varying(255) NOT NULL,
    url text NOT NULL,
    signing_secret bytea,
    event_filters jsonb DEFAULT '["*"]'::jsonb NOT NULL,
    is_active boolean DEFAULT true NOT NULL,
    created_at timestamp with time zone DEFAULT now(),
    updated_at timestamp with time zone DEFAULT now(),
    CONSTRAINT webhook_endpoints_pkey PRIMARY KEY (id)
);

CREATE TABLE IF NOT EXISTS xmla_legacy_kpi_publications (
    model_id uuid NOT NULL,
    members jsonb NOT NULL,
    CONSTRAINT xmla_legacy_kpi_publications_pkey PRIMARY KEY (model_id)
)
"""

# (table, constraint, definition); added last because some tables refer to each other.
FOREIGN_KEYS = (
    ("agent_conversations", "agent_conversations_persona_id_fkey",
     "FOREIGN KEY (persona_id) REFERENCES project_personas(id) ON DELETE SET NULL"),
    ("agent_conversations", "agent_conversations_pinned_model_id_fkey",
     "FOREIGN KEY (pinned_model_id) REFERENCES models(id) ON DELETE SET NULL"),
    ("agent_conversations", "agent_conversations_project_id_fkey",
     "FOREIGN KEY (project_id) REFERENCES projects(id) ON DELETE CASCADE"),
    ("agent_cost_ledger", "agent_cost_ledger_llm_config_id_fkey",
     "FOREIGN KEY (llm_config_id) REFERENCES llm_provider_configs(id) ON DELETE SET NULL"),
    ("agent_cost_ledger", "agent_cost_ledger_project_id_fkey",
     "FOREIGN KEY (project_id) REFERENCES projects(id) ON DELETE CASCADE"),
    ("agent_cost_ledger", "agent_cost_ledger_turn_id_fkey",
     "FOREIGN KEY (turn_id) REFERENCES agent_turns(id) ON DELETE SET NULL"),
    ("agent_judge_rubrics", "agent_judge_rubrics_project_id_fkey",
     "FOREIGN KEY (project_id) REFERENCES projects(id) ON DELETE CASCADE"),
    ("agent_turns", "agent_turns_conversation_id_fkey",
     "FOREIGN KEY (conversation_id) REFERENCES agent_conversations(id) ON DELETE CASCADE"),
    ("agent_turns", "agent_turns_recipe_id_fkey",
     "FOREIGN KEY (recipe_id) REFERENCES project_cross_model_recipes(id) ON DELETE SET NULL"),
    ("agent_webhook_dlq", "agent_webhook_dlq_conversation_id_fkey",
     "FOREIGN KEY (conversation_id) REFERENCES agent_conversations(id) ON DELETE SET NULL"),
    ("agent_webhook_dlq", "agent_webhook_dlq_project_id_fkey",
     "FOREIGN KEY (project_id) REFERENCES projects(id) ON DELETE CASCADE"),
    ("agent_webhook_dlq", "agent_webhook_dlq_turn_id_fkey",
     "FOREIGN KEY (turn_id) REFERENCES agent_turns(id) ON DELETE SET NULL"),
    ("aggregate_columns", "aggregate_columns_aggregate_definition_id_fkey",
     "FOREIGN KEY (aggregate_definition_id) REFERENCES aggregate_definitions(id) ON DELETE CASCADE"),
    ("aggregate_definitions", "aggregate_definitions_model_id_fkey",
     "FOREIGN KEY (model_id) REFERENCES models(id) ON DELETE CASCADE"),
    ("aggregate_definitions", "aggregate_definitions_target_id_fkey",
     "FOREIGN KEY (target_id) REFERENCES data_targets(id)"),
    ("aggregate_lifecycle_events", "aggregate_lifecycle_events_aggregate_id_fkey",
     "FOREIGN KEY (aggregate_id) REFERENCES aggregate_definitions(id) ON DELETE SET NULL"),
    ("aggregate_lifecycle_events", "aggregate_lifecycle_events_model_id_fkey",
     "FOREIGN KEY (model_id) REFERENCES models(id) ON DELETE CASCADE"),
    ("aggregate_refresh_policies", "aggregate_refresh_policies_aggregate_definition_id_fkey",
     "FOREIGN KEY (aggregate_definition_id) REFERENCES aggregate_definitions(id) ON DELETE CASCADE"),
    ("aggregate_refresh_runs", "aggregate_refresh_runs_aggregate_definition_id_fkey",
     "FOREIGN KEY (aggregate_definition_id) REFERENCES aggregate_definitions(id) ON DELETE CASCADE"),
    ("ai_aggregate_recommendations", "ai_aggregate_recommendations_aggregate_definition_id_fkey",
     "FOREIGN KEY (aggregate_definition_id) REFERENCES aggregate_definitions(id) ON DELETE SET NULL"),
    ("ai_aggregate_recommendations", "ai_aggregate_recommendations_model_id_fkey",
     "FOREIGN KEY (model_id) REFERENCES models(id) ON DELETE CASCADE"),
    ("ai_aggregate_recommendations", "ai_aggregate_recommendations_optimizer_run_id_fkey",
     "FOREIGN KEY (optimizer_run_id) REFERENCES ai_optimizer_runs(id) ON DELETE CASCADE"),
    ("ai_optimizer_runs", "ai_optimizer_runs_model_id_fkey",
     "FOREIGN KEY (model_id) REFERENCES models(id) ON DELETE CASCADE"),
    ("ai_optimizer_runs", "ai_optimizer_runs_telemetry_snapshot_id_fkey",
     "FOREIGN KEY (telemetry_snapshot_id) REFERENCES model_telemetry_snapshots(id)"),
    ("calendar_history_provenance", "calendar_history_provenance_data_source_id_fkey",
     "FOREIGN KEY (data_source_id) REFERENCES data_sources(id) ON DELETE CASCADE"),
    ("calendar_history_provenance", "calendar_history_provenance_model_id_fkey",
     "FOREIGN KEY (model_id) REFERENCES models(id) ON DELETE CASCADE"),
    ("calendar_tables", "calendar_tables_data_source_id_fkey",
     "FOREIGN KEY (data_source_id) REFERENCES data_sources(id) ON DELETE CASCADE"),
    ("collibra_connections", "collibra_connections_model_id_fkey",
     "FOREIGN KEY (model_id) REFERENCES models(id) ON DELETE CASCADE"),
    ("collibra_connections", "collibra_connections_project_id_fkey",
     "FOREIGN KEY (project_id) REFERENCES projects(id) ON DELETE CASCADE"),
    ("collibra_object_mappings", "collibra_object_mappings_connection_id_fkey",
     "FOREIGN KEY (connection_id) REFERENCES collibra_connections(id) ON DELETE CASCADE"),
    ("collibra_object_mappings", "collibra_object_mappings_last_sync_run_id_fkey",
     "FOREIGN KEY (last_sync_run_id) REFERENCES collibra_sync_runs(id) ON DELETE SET NULL"),
    ("collibra_sync_runs", "collibra_sync_runs_connection_id_fkey",
     "FOREIGN KEY (connection_id) REFERENCES collibra_connections(id) ON DELETE CASCADE"),
    ("collibra_sync_runs", "collibra_sync_runs_model_id_fkey",
     "FOREIGN KEY (model_id) REFERENCES models(id) ON DELETE CASCADE"),
    ("collibra_sync_runs", "collibra_sync_runs_project_id_fkey",
     "FOREIGN KEY (project_id) REFERENCES projects(id) ON DELETE CASCADE"),
    ("conformed_dimensions", "conformed_dimensions_project_id_fkey",
     "FOREIGN KEY (project_id) REFERENCES projects(id) ON DELETE CASCADE"),
    ("data_quality_rules", "data_quality_rules_model_id_fkey",
     "FOREIGN KEY (model_id) REFERENCES models(id) ON DELETE CASCADE"),
    ("data_quality_violations", "data_quality_violations_rule_id_fkey",
     "FOREIGN KEY (rule_id) REFERENCES data_quality_rules(id) ON DELETE CASCADE"),
    ("data_sources", "data_sources_model_id_fkey",
     "FOREIGN KEY (model_id) REFERENCES models(id) ON DELETE CASCADE"),
    ("data_sources", "data_sources_project_connection_id_fkey",
     "FOREIGN KEY (project_connection_id) REFERENCES project_connections(id)"),
    ("data_tag_columns", "data_tag_columns_model_column_id_fkey",
     "FOREIGN KEY (model_column_id) REFERENCES model_columns(id) ON DELETE CASCADE"),
    ("data_tag_columns", "data_tag_columns_tag_id_fkey",
     "FOREIGN KEY (tag_id) REFERENCES data_tags(id) ON DELETE CASCADE"),
    ("data_tags", "data_tags_model_id_fkey",
     "FOREIGN KEY (model_id) REFERENCES models(id) ON DELETE CASCADE"),
    ("data_targets", "data_targets_project_connection_id_fkey",
     "FOREIGN KEY (project_connection_id) REFERENCES project_connections(id)"),
    ("dimensions", "dimensions_model_id_fkey",
     "FOREIGN KEY (model_id) REFERENCES models(id) ON DELETE CASCADE"),
    ("dimensions", "dimensions_source_column_id_fkey",
     "FOREIGN KEY (source_column_id) REFERENCES model_columns(id) ON DELETE SET NULL"),
    ("dimensions", "dimensions_user_defined_attribute_id_fkey",
     "FOREIGN KEY (user_defined_attribute_id) REFERENCES user_defined_attributes(id) ON DELETE SET NULL"),
    ("downstream_asset_columns", "downstream_asset_columns_asset_id_fkey",
     "FOREIGN KEY (asset_id) REFERENCES downstream_assets(id) ON DELETE CASCADE"),
    ("downstream_asset_columns", "downstream_asset_columns_model_column_id_fkey",
     "FOREIGN KEY (model_column_id) REFERENCES model_columns(id) ON DELETE CASCADE"),
    ("downstream_assets", "downstream_assets_model_id_fkey",
     "FOREIGN KEY (model_id) REFERENCES models(id) ON DELETE CASCADE"),
    ("drill_through_sets", "drill_through_sets_measure_id_fkey",
     "FOREIGN KEY (measure_id) REFERENCES measures(id) ON DELETE CASCADE"),
    ("drill_through_sets", "drill_through_sets_source_table_id_fkey",
     "FOREIGN KEY (source_table_id) REFERENCES model_tables(id) ON DELETE SET NULL"),
    ("entity_translations", "entity_translations_model_id_fkey",
     "FOREIGN KEY (model_id) REFERENCES models(id) ON DELETE CASCADE"),
    ("fact_group_dimension_bindings", "fact_group_dimension_bindings_conformed_dimension_id_fkey",
     "FOREIGN KEY (conformed_dimension_id) REFERENCES conformed_dimensions(id) ON DELETE RESTRICT"),
    ("fact_group_dimension_bindings", "fact_group_dimension_bindings_dimension_id_fkey",
     "FOREIGN KEY (dimension_id) REFERENCES dimensions(id) ON DELETE CASCADE"),
    ("fact_group_dimension_bindings", "fact_group_dimension_bindings_fact_group_id_fkey",
     "FOREIGN KEY (fact_group_id) REFERENCES fact_groups(id) ON DELETE CASCADE"),
    ("fact_group_dimension_bindings", "fact_group_dimension_bindings_model_id_fkey",
     "FOREIGN KEY (model_id) REFERENCES models(id) ON DELETE CASCADE"),
    ("fact_group_table_bindings", "fact_group_table_bindings_fact_group_id_fkey",
     "FOREIGN KEY (fact_group_id) REFERENCES fact_groups(id) ON DELETE CASCADE"),
    ("fact_group_table_bindings", "fact_group_table_bindings_model_table_id_fkey",
     "FOREIGN KEY (model_table_id) REFERENCES model_tables(id) ON DELETE RESTRICT"),
    ("fact_groups", "fact_groups_model_id_fkey",
     "FOREIGN KEY (model_id) REFERENCES models(id) ON DELETE CASCADE"),
    ("aggregate_definitions", "fk_aggregate_definitions_active_refresh_run",
     "FOREIGN KEY (active_refresh_run_id) REFERENCES aggregate_refresh_runs(id) ON DELETE SET NULL"),
    ("conformed_dimensions", "fk_conformed_dimensions_owner_model_id",
     "FOREIGN KEY (owner_model_id) REFERENCES models(id) ON DELETE SET NULL DEFERRABLE INITIALLY DEFERRED"),
    ("data_targets", "fk_data_targets_model",
     "FOREIGN KEY (model_id) REFERENCES models(id) ON DELETE CASCADE"),
    ("data_quality_violations", "fk_dq_violation_pocket",
     "FOREIGN KEY (pocket_id) REFERENCES pocket_definitions(id) ON DELETE SET NULL"),
    ("kpis", "fk_kpis_replacement_id",
     "FOREIGN KEY (replacement_id) REFERENCES kpis(id) ON DELETE SET NULL"),
    ("kpis", "fk_kpis_target_measure_id_measures",
     "FOREIGN KEY (target_measure_id) REFERENCES measures(id) ON DELETE SET NULL"),
    ("kpis", "fk_kpis_time_dimension_id_dimensions",
     "FOREIGN KEY (time_dimension_id) REFERENCES dimensions(id) ON DELETE SET NULL"),
    ("llm_provider_configs", "fk_llm_provider_configs_project_id",
     "FOREIGN KEY (project_id) REFERENCES projects(id) ON DELETE CASCADE"),
    ("measures", "fk_measure_date_dim_col",
     "FOREIGN KEY (date_dimension_column_id) REFERENCES model_columns(id) ON DELETE SET NULL"),
    ("measures", "fk_measure_hierarchy",
     "FOREIGN KEY (hierarchy_id) REFERENCES hierarchy_definitions(id) ON DELETE SET NULL"),
    ("measures", "fk_measure_resolved_cal",
     "FOREIGN KEY (resolved_calendar_id) REFERENCES calendar_tables(id) ON DELETE SET NULL"),
    ("measures", "fk_measure_resolved_date_col",
     "FOREIGN KEY (resolved_date_col_id) REFERENCES model_columns(id) ON DELETE SET NULL"),
    ("measures", "fk_measures_date_dimension_uda_id",
     "FOREIGN KEY (date_dimension_uda_id) REFERENCES user_defined_attributes(id) ON DELETE SET NULL"),
    ("measures", "fk_measures_semantic_program_id",
     "FOREIGN KEY (semantic_program_id) REFERENCES project_cross_model_recipes(id) ON DELETE RESTRICT DEFERRABLE INITIALLY DEFERRED"),
    ("model_ai_scheduler_config", "fk_model_ai_scheduler_config_glossary_llm_config",
     "FOREIGN KEY (glossary_llm_config_id) REFERENCES llm_provider_configs(id) ON DELETE SET NULL"),
    ("model_columns", "fk_model_columns_alias_source",
     "FOREIGN KEY (alias_of_column_id) REFERENCES model_columns(id) ON DELETE CASCADE"),
    ("model_tables", "fk_model_tables_alias_of_table_id",
     "FOREIGN KEY (alias_of_table_id) REFERENCES model_tables(id) ON DELETE RESTRICT"),
    ("models", "fk_models_predictive_built_for_version_id_model_versions",
     "FOREIGN KEY (predictive_built_for_version_id) REFERENCES model_versions(id) ON DELETE SET NULL"),
    ("named_sets", "fk_named_sets_replacement_id",
     "FOREIGN KEY (replacement_id) REFERENCES named_sets(id) ON DELETE SET NULL"),
    ("pocket_definitions", "fk_pocket_definitions_active_refresh_run",
     "FOREIGN KEY (active_refresh_run_id) REFERENCES pocket_refresh_runs(id) ON DELETE SET NULL"),
    ("pocket_definitions", "fk_pocket_definitions_persona_id",
     "FOREIGN KEY (persona_id) REFERENCES personas(id) ON DELETE SET NULL"),
    ("project_agent_configs", "fk_project_agent_configs_aggregate_llm_config",
     "FOREIGN KEY (aggregate_llm_config_id) REFERENCES llm_provider_configs(id) ON DELETE SET NULL"),
    ("project_agent_configs", "fk_project_agent_configs_glossary_llm_config",
     "FOREIGN KEY (glossary_llm_config_id) REFERENCES llm_provider_configs(id) ON DELETE SET NULL"),
    ("project_agent_configs", "fk_project_agent_configs_judge_rubric",
     "FOREIGN KEY (judge_rubric_id) REFERENCES agent_judge_rubrics(id) ON DELETE SET NULL"),
    ("user_entity_preferences", "fk_user_entity_pref_model_id",
     "FOREIGN KEY (model_id) REFERENCES models(id) ON DELETE CASCADE"),
    ("gateway_query_references", "gateway_query_references_model_id_fkey",
     "FOREIGN KEY (model_id) REFERENCES models(id) ON DELETE CASCADE"),
    ("glossary_attachment", "glossary_attachment_entry_id_fkey",
     "FOREIGN KEY (entry_id) REFERENCES glossary_entry(id) ON DELETE CASCADE"),
    ("glossary_bootstrap_jobs", "glossary_bootstrap_jobs_model_id_fkey",
     "FOREIGN KEY (model_id) REFERENCES models(id) ON DELETE CASCADE"),
    ("glossary_entry", "glossary_entry_model_id_fkey",
     "FOREIGN KEY (model_id) REFERENCES models(id) ON DELETE CASCADE"),
    ("glossary_entry", "glossary_entry_superseded_by_fkey",
     "FOREIGN KEY (superseded_by) REFERENCES glossary_entry(id) ON DELETE SET NULL"),
    ("glossary_share_token", "glossary_share_token_model_id_fkey",
     "FOREIGN KEY (model_id) REFERENCES models(id) ON DELETE CASCADE"),
    ("glossary_synonym", "glossary_synonym_entry_id_fkey",
     "FOREIGN KEY (entry_id) REFERENCES glossary_entry(id) ON DELETE CASCADE"),
    ("hierarchy_definitions", "hierarchy_definitions_model_id_fkey",
     "FOREIGN KEY (model_id) REFERENCES models(id) ON DELETE CASCADE"),
    ("hierarchy_health_issues", "hierarchy_health_issues_hierarchy_id_fkey",
     "FOREIGN KEY (hierarchy_id) REFERENCES hierarchy_definitions(id) ON DELETE CASCADE"),
    ("hierarchy_health_issues", "hierarchy_health_issues_model_id_fkey",
     "FOREIGN KEY (model_id) REFERENCES models(id) ON DELETE CASCADE"),
    ("hierarchy_level_attributes", "hierarchy_level_attributes_level_id_fkey",
     "FOREIGN KEY (level_id) REFERENCES hierarchy_levels(id) ON DELETE CASCADE"),
    ("hierarchy_levels", "hierarchy_levels_hierarchy_id_fkey",
     "FOREIGN KEY (hierarchy_id) REFERENCES hierarchy_definitions(id) ON DELETE CASCADE"),
    ("impact_scan_progress", "impact_scan_progress_model_id_fkey",
     "FOREIGN KEY (model_id) REFERENCES models(id) ON DELETE CASCADE"),
    ("join_path_checks", "join_path_checks_deployed_version_id_fkey",
     "FOREIGN KEY (deployed_version_id) REFERENCES model_versions(id) ON DELETE SET NULL"),
    ("join_path_checks", "join_path_checks_model_id_fkey",
     "FOREIGN KEY (model_id) REFERENCES models(id) ON DELETE CASCADE"),
    ("join_population_checks", "join_population_checks_deployed_version_id_fkey",
     "FOREIGN KEY (deployed_version_id) REFERENCES model_versions(id) ON DELETE SET NULL"),
    ("join_population_checks", "join_population_checks_model_id_fkey",
     "FOREIGN KEY (model_id) REFERENCES models(id) ON DELETE CASCADE"),
    ("joins", "joins_left_column_id_fkey",
     "FOREIGN KEY (left_column_id) REFERENCES model_columns(id) ON DELETE CASCADE"),
    ("joins", "joins_left_table_id_fkey",
     "FOREIGN KEY (left_table_id) REFERENCES model_tables(id) ON DELETE CASCADE"),
    ("joins", "joins_model_id_fkey",
     "FOREIGN KEY (model_id) REFERENCES models(id) ON DELETE CASCADE"),
    ("joins", "joins_right_column_id_fkey",
     "FOREIGN KEY (right_column_id) REFERENCES model_columns(id) ON DELETE CASCADE"),
    ("joins", "joins_right_table_id_fkey",
     "FOREIGN KEY (right_table_id) REFERENCES model_tables(id) ON DELETE CASCADE"),
    ("kpi_latest", "kpi_latest_kpi_id_fkey",
     "FOREIGN KEY (kpi_id) REFERENCES kpis(id) ON DELETE CASCADE"),
    ("kpi_latest", "kpi_latest_model_id_fkey",
     "FOREIGN KEY (model_id) REFERENCES models(id) ON DELETE CASCADE"),
    ("kpi_snapshots", "kpi_snapshots_kpi_id_fkey",
     "FOREIGN KEY (kpi_id) REFERENCES kpis(id) ON DELETE CASCADE"),
    ("kpi_usage", "kpi_usage_kpi_id_fkey",
     "FOREIGN KEY (kpi_id) REFERENCES kpis(id) ON DELETE CASCADE"),
    ("kpi_versions", "kpi_versions_kpi_id_fkey",
     "FOREIGN KEY (kpi_id) REFERENCES kpis(id) ON DELETE CASCADE"),
    ("kpis", "kpis_goal_measure_id_fkey",
     "FOREIGN KEY (goal_measure_id) REFERENCES measures(id) ON DELETE SET NULL"),
    ("kpis", "kpis_model_id_fkey",
     "FOREIGN KEY (model_id) REFERENCES models(id) ON DELETE CASCADE"),
    ("kpis", "kpis_parent_kpi_id_fkey",
     "FOREIGN KEY (parent_kpi_id) REFERENCES kpis(id) ON DELETE SET NULL"),
    ("kpis", "kpis_value_measure_id_fkey",
     "FOREIGN KEY (value_measure_id) REFERENCES measures(id) ON DELETE SET NULL"),
    ("lineage_mappings", "lineage_mappings_aggregate_col_id_fkey",
     "FOREIGN KEY (aggregate_col_id) REFERENCES aggregate_columns(id) ON DELETE SET NULL"),
    ("lineage_mappings", "lineage_mappings_model_id_fkey",
     "FOREIGN KEY (model_id) REFERENCES models(id) ON DELETE CASCADE"),
    ("lineage_mappings", "lineage_mappings_source_column_id_fkey",
     "FOREIGN KEY (source_column_id) REFERENCES model_columns(id) ON DELETE SET NULL"),
    ("measures", "measures_calendar_model_table_id_fkey",
     "FOREIGN KEY (calendar_model_table_id) REFERENCES model_tables(id) ON DELETE SET NULL"),
    ("measures", "measures_model_id_fkey",
     "FOREIGN KEY (model_id) REFERENCES models(id) ON DELETE CASCADE"),
    ("measures", "measures_semi_additive_account_column_id_fkey",
     "FOREIGN KEY (semi_additive_account_column_id) REFERENCES model_columns(id) ON DELETE SET NULL"),
    ("measures", "measures_source_column_id_fkey",
     "FOREIGN KEY (source_column_id) REFERENCES model_columns(id) ON DELETE SET NULL"),
    ("measures", "measures_user_defined_attribute_id_fkey",
     "FOREIGN KEY (user_defined_attribute_id) REFERENCES user_defined_attributes(id) ON DELETE SET NULL"),
    ("measures", "measures_variant_of_measure_id_fkey",
     "FOREIGN KEY (variant_of_measure_id) REFERENCES measures(id) ON DELETE CASCADE"),
    ("model_ai_scheduler_config", "model_ai_scheduler_config_llm_config_id_fkey",
     "FOREIGN KEY (llm_config_id) REFERENCES llm_provider_configs(id) ON DELETE SET NULL"),
    ("model_ai_scheduler_config", "model_ai_scheduler_config_model_id_fkey",
     "FOREIGN KEY (model_id) REFERENCES models(id) ON DELETE CASCADE"),
    ("model_alerts", "model_alerts_model_id_fkey",
     "FOREIGN KEY (model_id) REFERENCES models(id) ON DELETE CASCADE"),
    ("model_alias_maps", "model_alias_maps_model_id_fkey",
     "FOREIGN KEY (model_id) REFERENCES models(id) ON DELETE CASCADE"),
    ("model_assistant_decisions", "model_assistant_decisions_model_id_fkey",
     "FOREIGN KEY (model_id) REFERENCES models(id) ON DELETE CASCADE"),
    ("model_columns", "model_columns_model_table_id_fkey",
     "FOREIGN KEY (model_table_id) REFERENCES model_tables(id) ON DELETE CASCADE"),
    ("model_parameters", "model_parameters_model_id_fkey",
     "FOREIGN KEY (model_id) REFERENCES models(id) ON DELETE CASCADE"),
    ("model_settings", "model_settings_model_id_fkey",
     "FOREIGN KEY (model_id) REFERENCES models(id) ON DELETE CASCADE"),
    ("model_tables", "model_tables_calendar_table_id_fkey",
     "FOREIGN KEY (calendar_table_id) REFERENCES calendar_tables(id) ON DELETE SET NULL"),
    ("model_tables", "model_tables_model_id_fkey",
     "FOREIGN KEY (model_id) REFERENCES models(id) ON DELETE CASCADE"),
    ("model_tables", "model_tables_source_id_fkey",
     "FOREIGN KEY (source_id) REFERENCES data_sources(id) ON DELETE CASCADE"),
    ("model_telemetry_snapshots", "model_telemetry_snapshots_model_id_fkey",
     "FOREIGN KEY (model_id) REFERENCES models(id) ON DELETE CASCADE"),
    ("model_versions", "model_versions_model_id_fkey",
     "FOREIGN KEY (model_id) REFERENCES models(id) ON DELETE CASCADE"),
    ("models", "models_deployed_version_id_fkey",
     "FOREIGN KEY (deployed_version_id) REFERENCES model_versions(id) ON DELETE SET NULL"),
    ("models", "models_llm_config_id_fkey",
     "FOREIGN KEY (llm_config_id) REFERENCES llm_provider_configs(id) ON DELETE SET NULL"),
    ("models", "models_project_id_fkey",
     "FOREIGN KEY (project_id) REFERENCES projects(id) ON DELETE CASCADE"),
    ("models", "models_target_id_fkey",
     "FOREIGN KEY (target_id) REFERENCES data_targets(id) ON DELETE SET NULL"),
    ("named_queries", "named_queries_model_id_fkey",
     "FOREIGN KEY (model_id) REFERENCES models(id) ON DELETE CASCADE"),
    ("named_query_artifacts", "named_query_artifacts_active_refresh_run_id_fkey",
     "FOREIGN KEY (active_refresh_run_id) REFERENCES named_query_refresh_runs(id) ON DELETE SET NULL"),
    ("named_query_artifacts", "named_query_artifacts_named_query_id_fkey",
     "FOREIGN KEY (named_query_id) REFERENCES named_queries(id) ON DELETE CASCADE"),
    ("named_query_artifacts", "named_query_artifacts_target_id_fkey",
     "FOREIGN KEY (target_id) REFERENCES data_targets(id)"),
    ("named_query_refresh_policies", "named_query_refresh_policies_named_query_id_fkey",
     "FOREIGN KEY (named_query_id) REFERENCES named_queries(id) ON DELETE CASCADE"),
    ("named_query_refresh_runs", "named_query_refresh_runs_named_query_id_fkey",
     "FOREIGN KEY (named_query_id) REFERENCES named_queries(id) ON DELETE CASCADE"),
    ("named_set_deleted_certifications", "named_set_deleted_certifications_model_id_fkey",
     "FOREIGN KEY (model_id) REFERENCES models(id) ON DELETE CASCADE"),
    ("named_set_deletions", "named_set_deletions_model_id_fkey",
     "FOREIGN KEY (model_id) REFERENCES models(id) ON DELETE CASCADE"),
    ("named_set_usage", "named_set_usage_named_set_id_fkey",
     "FOREIGN KEY (named_set_id) REFERENCES named_sets(id) ON DELETE CASCADE"),
    ("named_set_versions", "named_set_versions_named_set_id_fkey",
     "FOREIGN KEY (named_set_id) REFERENCES named_sets(id) ON DELETE CASCADE"),
    ("named_sets", "named_sets_model_id_fkey",
     "FOREIGN KEY (model_id) REFERENCES models(id) ON DELETE CASCADE"),
    ("notification_deliveries", "notification_deliveries_route_id_fkey",
     "FOREIGN KEY (route_id) REFERENCES notification_routes(id) ON DELETE SET NULL"),
    ("notification_routes", "notification_routes_project_id_fkey",
     "FOREIGN KEY (project_id) REFERENCES projects(id) ON DELETE CASCADE"),
    ("pending_kpi_reeval", "pending_kpi_reeval_model_id_fkey",
     "FOREIGN KEY (model_id) REFERENCES models(id) ON DELETE CASCADE"),
    ("persona_tag_restrictions", "persona_tag_restrictions_data_tag_id_fkey",
     "FOREIGN KEY (data_tag_id) REFERENCES data_tags(id) ON DELETE CASCADE"),
    ("persona_tag_restrictions", "persona_tag_restrictions_persona_id_fkey",
     "FOREIGN KEY (persona_id) REFERENCES personas(id) ON DELETE CASCADE"),
    ("persona_users", "persona_users_persona_id_fkey",
     "FOREIGN KEY (persona_id) REFERENCES personas(id) ON DELETE CASCADE"),
    ("persona_users", "persona_users_user_id_fkey",
     "FOREIGN KEY (user_id) REFERENCES local_users(id) ON DELETE CASCADE"),
    ("personal_access_tokens", "personal_access_tokens_user_id_fkey",
     "FOREIGN KEY (user_id) REFERENCES local_users(id) ON DELETE CASCADE"),
    ("personas", "perspectives_model_id_fkey",
     "FOREIGN KEY (model_id) REFERENCES models(id) ON DELETE CASCADE"),
    ("pocket_definitions", "pocket_definitions_model_id_fkey",
     "FOREIGN KEY (model_id) REFERENCES models(id) ON DELETE CASCADE"),
    ("pocket_definitions", "pocket_definitions_target_id_fkey",
     "FOREIGN KEY (target_id) REFERENCES data_targets(id)"),
    ("pocket_predicates", "pocket_predicates_pocket_definition_id_fkey",
     "FOREIGN KEY (pocket_definition_id) REFERENCES pocket_definitions(id) ON DELETE CASCADE"),
    ("pocket_refresh_policies", "pocket_refresh_policies_pocket_definition_id_fkey",
     "FOREIGN KEY (pocket_definition_id) REFERENCES pocket_definitions(id) ON DELETE CASCADE"),
    ("pocket_refresh_runs", "pocket_refresh_runs_pocket_definition_id_fkey",
     "FOREIGN KEY (pocket_definition_id) REFERENCES pocket_definitions(id) ON DELETE CASCADE"),
    ("project_agent_configs", "project_agent_configs_answer_llm_config_id_fkey",
     "FOREIGN KEY (answer_llm_config_id) REFERENCES llm_provider_configs(id) ON DELETE SET NULL"),
    ("project_agent_configs", "project_agent_configs_judge_llm_config_id_fkey",
     "FOREIGN KEY (judge_llm_config_id) REFERENCES llm_provider_configs(id) ON DELETE SET NULL"),
    ("project_agent_configs", "project_agent_configs_primary_model_id_fkey",
     "FOREIGN KEY (primary_model_id) REFERENCES models(id) ON DELETE SET NULL"),
    ("project_agent_configs", "project_agent_configs_project_id_fkey",
     "FOREIGN KEY (project_id) REFERENCES projects(id) ON DELETE CASCADE"),
    ("project_agent_model_contexts", "project_agent_model_contexts_model_id_fkey",
     "FOREIGN KEY (model_id) REFERENCES models(id) ON DELETE CASCADE"),
    ("project_agent_model_contexts", "project_agent_model_contexts_project_id_fkey",
     "FOREIGN KEY (project_id) REFERENCES projects(id) ON DELETE CASCADE"),
    ("project_agent_models", "project_agent_models_model_id_fkey",
     "FOREIGN KEY (model_id) REFERENCES models(id) ON DELETE CASCADE"),
    ("project_agent_models", "project_agent_models_project_id_fkey",
     "FOREIGN KEY (project_id) REFERENCES projects(id) ON DELETE CASCADE"),
    ("project_connections", "project_connections_project_id_fkey",
     "FOREIGN KEY (project_id) REFERENCES projects(id) ON DELETE CASCADE"),
    ("project_cross_model_recipes", "project_cross_model_recipes_project_id_fkey",
     "FOREIGN KEY (project_id) REFERENCES projects(id) ON DELETE CASCADE"),
    ("project_persona_model_scopes", "project_persona_model_scopes_model_id_fkey",
     "FOREIGN KEY (model_id) REFERENCES models(id) ON DELETE CASCADE"),
    ("project_persona_model_scopes", "project_persona_model_scopes_project_persona_id_fkey",
     "FOREIGN KEY (project_persona_id) REFERENCES project_personas(id) ON DELETE CASCADE"),
    ("project_personas", "project_personas_project_id_fkey",
     "FOREIGN KEY (project_id) REFERENCES projects(id) ON DELETE CASCADE"),
    ("project_settings", "project_settings_project_id_fkey",
     "FOREIGN KEY (project_id) REFERENCES projects(id) ON DELETE CASCADE"),
    ("quantile_coverage", "quantile_coverage_aggregate_column_id_fkey",
     "FOREIGN KEY (aggregate_column_id) REFERENCES aggregate_columns(id) ON DELETE CASCADE"),
    ("quantile_coverage", "quantile_coverage_aggregate_definition_id_fkey",
     "FOREIGN KEY (aggregate_definition_id) REFERENCES aggregate_definitions(id) ON DELETE CASCADE"),
    ("quantile_coverage", "quantile_coverage_measure_id_fkey",
     "FOREIGN KEY (measure_id) REFERENCES measures(id) ON DELETE SET NULL"),
    ("quantile_coverage", "quantile_coverage_refresh_run_id_fkey",
     "FOREIGN KEY (refresh_run_id) REFERENCES aggregate_refresh_runs(id) ON DELETE SET NULL"),
    ("refresh_dependencies", "refresh_dependencies_downstream_aggregate_id_fkey",
     "FOREIGN KEY (downstream_aggregate_id) REFERENCES aggregate_definitions(id) ON DELETE CASCADE"),
    ("refresh_dependencies", "refresh_dependencies_upstream_aggregate_id_fkey",
     "FOREIGN KEY (upstream_aggregate_id) REFERENCES aggregate_definitions(id) ON DELETE CASCADE"),
    ("refresh_sla_configs", "refresh_sla_configs_model_id_fkey",
     "FOREIGN KEY (model_id) REFERENCES models(id) ON DELETE CASCADE"),
    ("row_security_rules", "row_security_rules_mapping_table_id_fkey",
     "FOREIGN KEY (mapping_table_id) REFERENCES model_tables(id) ON DELETE RESTRICT"),
    ("row_security_rules", "row_security_rules_model_id_fkey",
     "FOREIGN KEY (model_id) REFERENCES models(id) ON DELETE CASCADE"),
    ("saved_pivot_views", "saved_pivot_views_model_id_fkey",
     "FOREIGN KEY (model_id) REFERENCES models(id) ON DELETE CASCADE"),
    ("saved_queries", "saved_queries_model_id_fkey",
     "FOREIGN KEY (model_id) REFERENCES models(id) ON DELETE CASCADE"),
    ("schema_change_events", "schema_change_events_model_id_fkey",
     "FOREIGN KEY (model_id) REFERENCES models(id) ON DELETE CASCADE"),
    ("schema_change_events", "schema_change_events_source_id_fkey",
     "FOREIGN KEY (source_id) REFERENCES data_sources(id) ON DELETE SET NULL"),
    ("scratchpad_measures", "scratchpad_measures_model_id_fkey",
     "FOREIGN KEY (model_id) REFERENCES models(id) ON DELETE CASCADE"),
    ("solidatus_connections", "solidatus_connections_model_id_fkey",
     "FOREIGN KEY (model_id) REFERENCES models(id) ON DELETE CASCADE"),
    ("solidatus_connections", "solidatus_connections_project_id_fkey",
     "FOREIGN KEY (project_id) REFERENCES projects(id) ON DELETE CASCADE"),
    ("solidatus_object_mappings", "solidatus_object_mappings_connection_id_fkey",
     "FOREIGN KEY (connection_id) REFERENCES solidatus_connections(id) ON DELETE CASCADE"),
    ("solidatus_object_mappings", "solidatus_object_mappings_last_sync_run_id_fkey",
     "FOREIGN KEY (last_sync_run_id) REFERENCES solidatus_sync_runs(id) ON DELETE SET NULL"),
    ("solidatus_sync_runs", "solidatus_sync_runs_connection_id_fkey",
     "FOREIGN KEY (connection_id) REFERENCES solidatus_connections(id) ON DELETE CASCADE"),
    ("solidatus_sync_runs", "solidatus_sync_runs_model_id_fkey",
     "FOREIGN KEY (model_id) REFERENCES models(id) ON DELETE CASCADE"),
    ("solidatus_sync_runs", "solidatus_sync_runs_project_id_fkey",
     "FOREIGN KEY (project_id) REFERENCES projects(id) ON DELETE CASCADE"),
    ("source_column_statistics", "source_column_statistics_model_column_id_fkey",
     "FOREIGN KEY (model_column_id) REFERENCES model_columns(id) ON DELETE CASCADE"),
    ("source_column_statistics", "source_column_statistics_source_statistics_id_fkey",
     "FOREIGN KEY (source_statistics_id) REFERENCES source_statistics(id) ON DELETE CASCADE"),
    ("source_join_statistics", "source_join_statistics_data_source_id_fkey",
     "FOREIGN KEY (data_source_id) REFERENCES data_sources(id) ON DELETE CASCADE"),
    ("source_join_statistics", "source_join_statistics_join_id_fkey",
     "FOREIGN KEY (join_id) REFERENCES joins(id) ON DELETE CASCADE"),
    ("source_observations", "source_observations_source_id_fkey",
     "FOREIGN KEY (source_id) REFERENCES data_sources(id) ON DELETE CASCADE"),
    ("source_statistics", "source_statistics_data_source_id_fkey",
     "FOREIGN KEY (data_source_id) REFERENCES data_sources(id) ON DELETE CASCADE"),
    ("source_statistics", "source_statistics_model_table_id_fkey",
     "FOREIGN KEY (model_table_id) REFERENCES model_tables(id) ON DELETE CASCADE"),
    ("user_access_bindings", "user_access_bindings_model_id_fkey",
     "FOREIGN KEY (model_id) REFERENCES models(id) ON DELETE CASCADE"),
    ("user_access_bindings", "user_access_bindings_project_id_fkey",
     "FOREIGN KEY (project_id) REFERENCES projects(id) ON DELETE CASCADE"),
    ("user_defined_attribute_column_refs", "user_defined_attribute_column_refs_attribute_id_fkey",
     "FOREIGN KEY (attribute_id) REFERENCES user_defined_attributes(id) ON DELETE CASCADE"),
    ("user_defined_attribute_column_refs", "user_defined_attribute_column_refs_column_id_fkey",
     "FOREIGN KEY (column_id) REFERENCES model_columns(id)"),
    ("user_defined_attributes", "user_defined_attributes_model_id_fkey",
     "FOREIGN KEY (model_id) REFERENCES models(id) ON DELETE CASCADE"),
    ("user_defined_attributes", "user_defined_attributes_table_id_fkey",
     "FOREIGN KEY (table_id) REFERENCES model_tables(id) ON DELETE CASCADE"),
    ("webhook_deliveries", "webhook_deliveries_endpoint_id_fkey",
     "FOREIGN KEY (endpoint_id) REFERENCES webhook_endpoints(id) ON DELETE CASCADE"),
    ("xmla_legacy_kpi_publications", "xmla_legacy_kpi_publications_model_id_fkey",
     "FOREIGN KEY (model_id) REFERENCES models(id) ON DELETE CASCADE"),
)

INDEXES = """
CREATE INDEX IF NOT EXISTS idx_aggregate_refresh_runs_aggregate_definition_id ON aggregate_refresh_runs USING btree (aggregate_definition_id);
CREATE INDEX IF NOT EXISTS idx_aggregate_refresh_runs_started_at ON aggregate_refresh_runs USING btree (started_at);
CREATE INDEX IF NOT EXISTS idx_ai_recs_model_status ON ai_aggregate_recommendations USING btree (model_id, status);
CREATE INDEX IF NOT EXISTS idx_ai_runs_model_started ON ai_optimizer_runs USING btree (model_id, started_at DESC);
CREATE INDEX IF NOT EXISTS idx_data_sources_model_id ON data_sources USING btree (model_id);
CREATE INDEX IF NOT EXISTS idx_data_targets_model_id ON data_targets USING btree (model_id);
CREATE INDEX IF NOT EXISTS idx_glossary_attachment_target ON glossary_attachment USING btree (target_type, target_id);
CREATE INDEX IF NOT EXISTS idx_glossary_entry_model_status ON glossary_entry USING btree (model_id, status);
CREATE INDEX IF NOT EXISTS idx_glossary_entry_model_term ON glossary_entry USING btree (model_id, term);
CREATE INDEX IF NOT EXISTS idx_glossary_share_token_model ON glossary_share_token USING btree (model_id);
CREATE INDEX IF NOT EXISTS idx_glossary_synonym_entry ON glossary_synonym USING btree (entry_id);
CREATE INDEX IF NOT EXISTS idx_hierarchy_definitions_model ON hierarchy_definitions USING btree (model_id);
CREATE INDEX IF NOT EXISTS idx_hierarchy_level_attributes_level ON hierarchy_level_attributes USING btree (level_id);
CREATE INDEX IF NOT EXISTS idx_hierarchy_levels_hierarchy ON hierarchy_levels USING btree (hierarchy_id);
CREATE UNIQUE INDEX IF NOT EXISTS idx_model_alerts_dedup ON model_alerts USING btree (model_id, category, related_object_type, related_object_id, (
CASE
    WHEN ((related_object_type IS NULL) AND (related_object_id IS NULL)) THEN detail_hash
    ELSE NULL::character varying
END)) NULLS NOT DISTINCT WHERE ((resolved_at IS NULL) AND (dismissed_at IS NULL));
CREATE INDEX IF NOT EXISTS idx_model_alerts_model_open ON model_alerts USING btree (model_id) WHERE ((resolved_at IS NULL) AND (dismissed_at IS NULL));
CREATE INDEX IF NOT EXISTS idx_model_tables_model_id ON model_tables USING btree (model_id);
CREATE INDEX IF NOT EXISTS idx_model_tables_source_id ON model_tables USING btree (source_id);
CREATE INDEX IF NOT EXISTS idx_model_versions_model ON model_versions USING btree (model_id, version_number DESC);
CREATE INDEX IF NOT EXISTS idx_models_project_id ON models USING btree (project_id);
CREATE INDEX IF NOT EXISTS idx_query_logs_created_at ON query_logs USING btree (created_at);
CREATE INDEX IF NOT EXISTS idx_query_logs_fingerprint ON query_logs USING btree (query_fingerprint);
CREATE INDEX IF NOT EXISTS idx_query_logs_model_id ON query_logs USING btree (model_id);
CREATE INDEX IF NOT EXISTS idx_query_miss_logs_last_seen_at ON query_miss_logs USING btree (last_seen_at);
CREATE INDEX IF NOT EXISTS idx_query_miss_logs_model_id ON query_miss_logs USING btree (model_id);
CREATE INDEX IF NOT EXISTS idx_query_miss_logs_occurrence ON query_miss_logs USING btree (occurrence_count);
CREATE INDEX IF NOT EXISTS idx_route_logs_query_log_id ON route_logs USING btree (query_log_id);
CREATE INDEX IF NOT EXISTS idx_telemetry_model_snapshot ON model_telemetry_snapshots USING btree (model_id, snapshot_at DESC);
CREATE INDEX IF NOT EXISTS ix_agent_conversations_caller ON agent_conversations USING btree (caller_kind, caller_ref);
CREATE INDEX IF NOT EXISTS ix_agent_conversations_persona_id ON agent_conversations USING btree (persona_id);
CREATE INDEX IF NOT EXISTS ix_agent_conversations_pinned_model_id ON agent_conversations USING btree (pinned_model_id);
CREATE INDEX IF NOT EXISTS ix_agent_conversations_project_id ON agent_conversations USING btree (project_id);
CREATE INDEX IF NOT EXISTS ix_agent_cost_ledger_llm_config_id ON agent_cost_ledger USING btree (llm_config_id);
CREATE INDEX IF NOT EXISTS ix_agent_cost_ledger_project_id ON agent_cost_ledger USING btree (project_id, created_at);
CREATE INDEX IF NOT EXISTS ix_agent_cost_ledger_provider ON agent_cost_ledger USING btree (provider);
CREATE INDEX IF NOT EXISTS ix_agent_cost_ledger_turn_id ON agent_cost_ledger USING btree (turn_id);
CREATE INDEX IF NOT EXISTS ix_agent_judge_rubrics_project_id ON agent_judge_rubrics USING btree (project_id);
CREATE INDEX IF NOT EXISTS ix_agent_turns_conversation_id ON agent_turns USING btree (conversation_id);
CREATE INDEX IF NOT EXISTS ix_agent_turns_created_at ON agent_turns USING btree (created_at);
CREATE INDEX IF NOT EXISTS ix_agent_turns_recipe_id ON agent_turns USING btree (recipe_id);
CREATE INDEX IF NOT EXISTS ix_agent_webhook_dlq_conversation_id ON agent_webhook_dlq USING btree (conversation_id);
CREATE INDEX IF NOT EXISTS ix_agent_webhook_dlq_event_type ON agent_webhook_dlq USING btree (event_type);
CREATE INDEX IF NOT EXISTS ix_agent_webhook_dlq_project_id ON agent_webhook_dlq USING btree (project_id);
CREATE INDEX IF NOT EXISTS ix_agent_webhook_dlq_turn_id ON agent_webhook_dlq USING btree (turn_id);
CREATE INDEX IF NOT EXISTS ix_aggregate_columns_aggregate_definition_id ON aggregate_columns USING btree (aggregate_definition_id);
CREATE INDEX IF NOT EXISTS ix_aggregate_columns_measure_id ON aggregate_columns USING btree (measure_id);
CREATE INDEX IF NOT EXISTS ix_aggregate_definitions_model_id ON aggregate_definitions USING btree (model_id);
CREATE INDEX IF NOT EXISTS ix_aggregate_definitions_pending_source_update ON aggregate_definitions USING btree (source_invalidated_at) WHERE ((source_update_epoch IS NOT NULL) AND (retired_at IS NULL));
CREATE INDEX IF NOT EXISTS ix_aggregate_definitions_target_id ON aggregate_definitions USING btree (target_id);
CREATE INDEX IF NOT EXISTS ix_aggregate_lifecycle_events_aggregate_id ON aggregate_lifecycle_events USING btree (aggregate_id);
CREATE INDEX IF NOT EXISTS ix_aggregate_lifecycle_events_model_id ON aggregate_lifecycle_events USING btree (model_id);
CREATE INDEX IF NOT EXISTS ix_aggregate_lifecycle_events_model_occurred ON aggregate_lifecycle_events USING btree (model_id, occurred_at);
CREATE INDEX IF NOT EXISTS ix_aggregate_lifecycle_events_occurred_at ON aggregate_lifecycle_events USING btree (occurred_at);
CREATE INDEX IF NOT EXISTS ix_aggregate_refresh_runs_aggregate_definition_id ON aggregate_refresh_runs USING btree (aggregate_definition_id);
CREATE INDEX IF NOT EXISTS ix_ai_aggregate_recommendations_aggregate_definition_id ON ai_aggregate_recommendations USING btree (aggregate_definition_id);
CREATE INDEX IF NOT EXISTS ix_ai_aggregate_recommendations_model_id ON ai_aggregate_recommendations USING btree (model_id);
CREATE INDEX IF NOT EXISTS ix_ai_aggregate_recommendations_optimizer_run_id ON ai_aggregate_recommendations USING btree (optimizer_run_id);
CREATE INDEX IF NOT EXISTS ix_ai_optimizer_runs_model_id ON ai_optimizer_runs USING btree (model_id);
CREATE INDEX IF NOT EXISTS ix_ai_optimizer_runs_telemetry_snapshot_id ON ai_optimizer_runs USING btree (telemetry_snapshot_id);
CREATE INDEX IF NOT EXISTS ix_audit_events_action ON audit_events USING btree (action);
CREATE INDEX IF NOT EXISTS ix_audit_events_actor_id ON audit_events USING btree (actor_id);
CREATE INDEX IF NOT EXISTS ix_audit_events_timestamp ON audit_events USING btree ("timestamp");
CREATE INDEX IF NOT EXISTS ix_browser_sessions_expires_at ON browser_sessions USING btree (expires_at);
CREATE INDEX IF NOT EXISTS ix_calendar_history_provenance_calendar_id ON calendar_history_provenance USING btree (calendar_id);
CREATE INDEX IF NOT EXISTS ix_calendar_history_provenance_data_source_id ON calendar_history_provenance USING btree (data_source_id);
CREATE INDEX IF NOT EXISTS ix_calendar_history_provenance_model_id ON calendar_history_provenance USING btree (model_id);
CREATE UNIQUE INDEX IF NOT EXISTS ix_calendar_history_provenance_token ON calendar_history_provenance USING btree (token);
CREATE INDEX IF NOT EXISTS ix_collibra_connections_model_id ON collibra_connections USING btree (model_id);
CREATE INDEX IF NOT EXISTS ix_collibra_connections_project_id ON collibra_connections USING btree (project_id);
CREATE INDEX IF NOT EXISTS ix_collibra_object_mappings_connection_id ON collibra_object_mappings USING btree (connection_id);
CREATE INDEX IF NOT EXISTS ix_collibra_sync_runs_connection_id ON collibra_sync_runs USING btree (connection_id);
CREATE INDEX IF NOT EXISTS ix_conformed_dimensions_owner_model_id ON conformed_dimensions USING btree (owner_model_id);
CREATE INDEX IF NOT EXISTS ix_conformed_dimensions_project_id ON conformed_dimensions USING btree (project_id);
CREATE INDEX IF NOT EXISTS ix_data_quality_violations_pocket_id ON data_quality_violations USING btree (pocket_id);
CREATE INDEX IF NOT EXISTS ix_data_sources_model_id ON data_sources USING btree (model_id);
CREATE INDEX IF NOT EXISTS ix_data_sources_project_connection_id ON data_sources USING btree (project_connection_id);
CREATE INDEX IF NOT EXISTS ix_data_tags_model_id ON data_tags USING btree (model_id);
CREATE INDEX IF NOT EXISTS ix_data_targets_model_id ON data_targets USING btree (model_id);
CREATE INDEX IF NOT EXISTS ix_data_targets_project_connection_id ON data_targets USING btree (project_connection_id);
CREATE INDEX IF NOT EXISTS ix_dimensions_source_column_id ON dimensions USING btree (source_column_id);
CREATE INDEX IF NOT EXISTS ix_dimensions_user_defined_attribute_id ON dimensions USING btree (user_defined_attribute_id);
CREATE INDEX IF NOT EXISTS ix_downstream_assets_model_id ON downstream_assets USING btree (model_id);
CREATE INDEX IF NOT EXISTS ix_dq_violation_pocket_id ON data_quality_violations USING btree (pocket_id);
CREATE UNIQUE INDEX IF NOT EXISTS ix_drill_through_sets_measure_id ON drill_through_sets USING btree (measure_id);
CREATE INDEX IF NOT EXISTS ix_drill_through_sets_source_table_id ON drill_through_sets USING btree (source_table_id);
CREATE INDEX IF NOT EXISTS ix_entity_translations_entity_id ON entity_translations USING btree (entity_id);
CREATE INDEX IF NOT EXISTS ix_entity_translations_model_id ON entity_translations USING btree (model_id);
CREATE INDEX IF NOT EXISTS ix_fact_group_dimension_bindings_conformed_dimension_id ON fact_group_dimension_bindings USING btree (conformed_dimension_id);
CREATE INDEX IF NOT EXISTS ix_fact_group_dimension_bindings_dimension_id ON fact_group_dimension_bindings USING btree (dimension_id);
CREATE INDEX IF NOT EXISTS ix_fact_group_dimension_bindings_fact_group_id ON fact_group_dimension_bindings USING btree (fact_group_id);
CREATE INDEX IF NOT EXISTS ix_fact_group_dimension_bindings_model_id ON fact_group_dimension_bindings USING btree (model_id);
CREATE INDEX IF NOT EXISTS ix_fact_group_table_bindings_fact_group_id ON fact_group_table_bindings USING btree (fact_group_id);
CREATE INDEX IF NOT EXISTS ix_fact_group_table_bindings_model_table_id ON fact_group_table_bindings USING btree (model_table_id);
CREATE INDEX IF NOT EXISTS ix_fact_groups_model_id ON fact_groups USING btree (model_id);
CREATE INDEX IF NOT EXISTS ix_gateway_query_references_model_id ON gateway_query_references USING btree (model_id);
CREATE INDEX IF NOT EXISTS ix_glossary_attachment_entry_id ON glossary_attachment USING btree (entry_id);
CREATE INDEX IF NOT EXISTS ix_glossary_bootstrap_jobs_created_at ON glossary_bootstrap_jobs USING btree (created_at);
CREATE INDEX IF NOT EXISTS ix_glossary_bootstrap_jobs_model_id ON glossary_bootstrap_jobs USING btree (model_id);
CREATE INDEX IF NOT EXISTS ix_glossary_bootstrap_jobs_project_id ON glossary_bootstrap_jobs USING btree (project_id);
CREATE INDEX IF NOT EXISTS ix_glossary_entry_model_id ON glossary_entry USING btree (model_id);
CREATE INDEX IF NOT EXISTS ix_glossary_entry_superseded_by ON glossary_entry USING btree (superseded_by);
CREATE INDEX IF NOT EXISTS ix_glossary_share_token_model_id ON glossary_share_token USING btree (model_id);
CREATE INDEX IF NOT EXISTS ix_glossary_synonym_entry_id ON glossary_synonym USING btree (entry_id);
CREATE INDEX IF NOT EXISTS ix_hierarchy_health_issues_hierarchy_id ON hierarchy_health_issues USING btree (hierarchy_id);
CREATE INDEX IF NOT EXISTS ix_hierarchy_health_issues_model_id ON hierarchy_health_issues USING btree (model_id);
CREATE INDEX IF NOT EXISTS ix_idp_group_role_mappings_group ON idp_group_role_mappings USING btree (idp_group_name);
CREATE INDEX IF NOT EXISTS ix_join_path_checks_model_id ON join_path_checks USING btree (model_id);
CREATE INDEX IF NOT EXISTS ix_join_population_checks_model_id ON join_population_checks USING btree (model_id);
CREATE INDEX IF NOT EXISTS ix_joins_left_column_id ON joins USING btree (left_column_id);
CREATE INDEX IF NOT EXISTS ix_joins_left_table_id ON joins USING btree (left_table_id);
CREATE INDEX IF NOT EXISTS ix_joins_model_id ON joins USING btree (model_id);
CREATE INDEX IF NOT EXISTS ix_joins_right_column_id ON joins USING btree (right_column_id);
CREATE INDEX IF NOT EXISTS ix_joins_right_table_id ON joins USING btree (right_table_id);
CREATE INDEX IF NOT EXISTS ix_kpi_latest_model ON kpi_latest USING btree (model_id);
CREATE INDEX IF NOT EXISTS ix_kpi_snapshots_kpi_at ON kpi_snapshots USING btree (kpi_id, snapshot_at DESC);
CREATE INDEX IF NOT EXISTS ix_kpi_usage_kpi_id ON kpi_usage USING btree (kpi_id);
CREATE INDEX IF NOT EXISTS ix_kpi_versions_kpi_id ON kpi_versions USING btree (kpi_id);
CREATE INDEX IF NOT EXISTS ix_kpis_goal_measure_id ON kpis USING btree (goal_measure_id);
CREATE INDEX IF NOT EXISTS ix_kpis_model_id ON kpis USING btree (model_id);
CREATE INDEX IF NOT EXISTS ix_kpis_value_measure_id ON kpis USING btree (value_measure_id);
CREATE INDEX IF NOT EXISTS ix_lineage_mappings_aggregate_col_id ON lineage_mappings USING btree (aggregate_col_id);
CREATE INDEX IF NOT EXISTS ix_lineage_mappings_model_id ON lineage_mappings USING btree (model_id);
CREATE INDEX IF NOT EXISTS ix_lineage_mappings_source_column_id ON lineage_mappings USING btree (source_column_id);
CREATE INDEX IF NOT EXISTS ix_llm_provider_configs_project_id ON llm_provider_configs USING btree (project_id);
CREATE INDEX IF NOT EXISTS ix_measures_calendar_model_table_id ON measures USING btree (calendar_model_table_id);
CREATE INDEX IF NOT EXISTS ix_measures_date_dimension_column_id ON measures USING btree (date_dimension_column_id);
CREATE INDEX IF NOT EXISTS ix_measures_date_dimension_uda_id ON measures USING btree (date_dimension_uda_id);
CREATE INDEX IF NOT EXISTS ix_measures_hierarchy_id ON measures USING btree (hierarchy_id);
CREATE INDEX IF NOT EXISTS ix_measures_model_id_measure_type ON measures USING btree (model_id, measure_type);
CREATE INDEX IF NOT EXISTS ix_measures_resolved_calendar_id ON measures USING btree (resolved_calendar_id);
CREATE INDEX IF NOT EXISTS ix_measures_resolved_date_col_id ON measures USING btree (resolved_date_col_id);
CREATE INDEX IF NOT EXISTS ix_measures_semantic_program_id ON measures USING btree (semantic_program_id);
CREATE INDEX IF NOT EXISTS ix_measures_semi_additive_account_column_id ON measures USING btree (semi_additive_account_column_id);
CREATE INDEX IF NOT EXISTS ix_measures_source_column_id ON measures USING btree (source_column_id);
CREATE INDEX IF NOT EXISTS ix_measures_user_defined_attribute_id ON measures USING btree (user_defined_attribute_id);
CREATE INDEX IF NOT EXISTS ix_measures_variant_of_measure_id ON measures USING btree (variant_of_measure_id);
CREATE INDEX IF NOT EXISTS ix_model_ai_scheduler_config_glossary_llm_config_id ON model_ai_scheduler_config USING btree (glossary_llm_config_id);
CREATE INDEX IF NOT EXISTS ix_model_ai_scheduler_config_llm_config_id ON model_ai_scheduler_config USING btree (llm_config_id);
CREATE INDEX IF NOT EXISTS ix_model_alerts_model_id ON model_alerts USING btree (model_id);
CREATE INDEX IF NOT EXISTS ix_model_assistant_decisions_model_id ON model_assistant_decisions USING btree (model_id);
CREATE INDEX IF NOT EXISTS ix_model_parameters_model_id ON model_parameters USING btree (model_id);
CREATE INDEX IF NOT EXISTS ix_model_tables_alias_of_table_id ON model_tables USING btree (alias_of_table_id);
CREATE INDEX IF NOT EXISTS ix_model_tables_calendar_table_id ON model_tables USING btree (calendar_table_id);
CREATE INDEX IF NOT EXISTS ix_model_tables_model_id ON model_tables USING btree (model_id);
CREATE INDEX IF NOT EXISTS ix_model_tables_source_id ON model_tables USING btree (source_id);
CREATE INDEX IF NOT EXISTS ix_model_telemetry_snapshots_model_id ON model_telemetry_snapshots USING btree (model_id);
CREATE INDEX IF NOT EXISTS ix_models_llm_config_id ON models USING btree (llm_config_id);
CREATE INDEX IF NOT EXISTS ix_models_target_id ON models USING btree (target_id);
CREATE INDEX IF NOT EXISTS ix_named_queries_model_id ON named_queries USING btree (model_id);
CREATE INDEX IF NOT EXISTS ix_named_query_artifacts_named_query_id ON named_query_artifacts USING btree (named_query_id);
CREATE INDEX IF NOT EXISTS ix_named_query_artifacts_pending_source_update ON named_query_artifacts USING btree (source_invalidated_at) WHERE ((source_update_epoch IS NOT NULL) AND (retired_at IS NULL));
CREATE INDEX IF NOT EXISTS ix_named_query_artifacts_target_id ON named_query_artifacts USING btree (target_id);
CREATE INDEX IF NOT EXISTS ix_named_query_refresh_runs_named_query_id ON named_query_refresh_runs USING btree (named_query_id);
CREATE INDEX IF NOT EXISTS ix_named_set_deletions_model_id ON named_set_deletions USING btree (model_id);
CREATE INDEX IF NOT EXISTS ix_named_set_usage_named_set_id ON named_set_usage USING btree (named_set_id);
CREATE INDEX IF NOT EXISTS ix_named_set_versions_named_set_id ON named_set_versions USING btree (named_set_id);
CREATE INDEX IF NOT EXISTS ix_named_sets_model_id ON named_sets USING btree (model_id);
CREATE INDEX IF NOT EXISTS ix_notification_deliveries_created_at ON notification_deliveries USING btree (created_at);
CREATE INDEX IF NOT EXISTS ix_notification_deliveries_dedup_key ON notification_deliveries USING btree (dedup_key);
CREATE INDEX IF NOT EXISTS ix_notification_deliveries_next_attempt_at ON notification_deliveries USING btree (next_attempt_at);
CREATE INDEX IF NOT EXISTS ix_notification_deliveries_project_id ON notification_deliveries USING btree (project_id);
CREATE INDEX IF NOT EXISTS ix_notification_deliveries_route_id ON notification_deliveries USING btree (route_id);
CREATE INDEX IF NOT EXISTS ix_notification_dispatch_dedup_last_dispatched_at ON notification_dispatch_dedup USING btree (last_dispatched_at);
CREATE INDEX IF NOT EXISTS ix_notification_routes_event_type ON notification_routes USING btree (event_type);
CREATE INDEX IF NOT EXISTS ix_notification_routes_project_id ON notification_routes USING btree (project_id);
CREATE INDEX IF NOT EXISTS ix_pending_kpi_reeval_model_id ON pending_kpi_reeval USING btree (model_id);
CREATE INDEX IF NOT EXISTS ix_persona_users_user_id ON persona_users USING btree (user_id);
CREATE INDEX IF NOT EXISTS ix_personal_access_tokens_token_prefix ON personal_access_tokens USING btree (token_prefix);
CREATE INDEX IF NOT EXISTS ix_personal_access_tokens_user_id ON personal_access_tokens USING btree (user_id);
CREATE INDEX IF NOT EXISTS ix_personas_model_id ON personas USING btree (model_id);
CREATE INDEX IF NOT EXISTS ix_physical_cleanup_tasks_due ON physical_cleanup_tasks USING btree (status, next_attempt_at);
CREATE INDEX IF NOT EXISTS ix_physical_cleanup_tasks_model_id ON physical_cleanup_tasks USING btree (model_id);
CREATE INDEX IF NOT EXISTS ix_physical_cleanup_tasks_next_attempt_at ON physical_cleanup_tasks USING btree (next_attempt_at);
CREATE INDEX IF NOT EXISTS ix_physical_cleanup_tasks_project_id ON physical_cleanup_tasks USING btree (project_id);
CREATE INDEX IF NOT EXISTS ix_pocket_definitions_last_access_at ON pocket_definitions USING btree (last_access_at);
CREATE INDEX IF NOT EXISTS ix_pocket_definitions_model_fingerprint_status ON pocket_definitions USING btree (model_id, query_fingerprint, status);
CREATE INDEX IF NOT EXISTS ix_pocket_definitions_pending_source_update ON pocket_definitions USING btree (source_invalidated_at) WHERE ((source_update_epoch IS NOT NULL) AND (retired_at IS NULL));
CREATE INDEX IF NOT EXISTS ix_pocket_definitions_persona_id ON pocket_definitions USING btree (persona_id);
CREATE INDEX IF NOT EXISTS ix_pocket_definitions_target_id ON pocket_definitions USING btree (target_id);
CREATE INDEX IF NOT EXISTS ix_pocket_predicates_pocket_id ON pocket_predicates USING btree (pocket_definition_id);
CREATE INDEX IF NOT EXISTS ix_pocket_refresh_runs_pocket_definition_id ON pocket_refresh_runs USING btree (pocket_definition_id);
CREATE INDEX IF NOT EXISTS ix_project_agent_configs_aggregate_llm_config_id ON project_agent_configs USING btree (aggregate_llm_config_id);
CREATE INDEX IF NOT EXISTS ix_project_agent_configs_answer_llm_config_id ON project_agent_configs USING btree (answer_llm_config_id);
CREATE INDEX IF NOT EXISTS ix_project_agent_configs_glossary_llm_config_id ON project_agent_configs USING btree (glossary_llm_config_id);
CREATE INDEX IF NOT EXISTS ix_project_agent_configs_judge_llm_config_id ON project_agent_configs USING btree (judge_llm_config_id);
CREATE INDEX IF NOT EXISTS ix_project_agent_configs_judge_rubric_id ON project_agent_configs USING btree (judge_rubric_id);
CREATE INDEX IF NOT EXISTS ix_project_agent_configs_primary_model_id ON project_agent_configs USING btree (primary_model_id);
CREATE INDEX IF NOT EXISTS ix_project_agent_configs_project_id ON project_agent_configs USING btree (project_id);
CREATE INDEX IF NOT EXISTS ix_project_connections_project_id ON project_connections USING btree (project_id);
CREATE INDEX IF NOT EXISTS ix_project_cross_model_recipes_project_id ON project_cross_model_recipes USING btree (project_id);
CREATE INDEX IF NOT EXISTS ix_project_persona_model_scopes_model_id ON project_persona_model_scopes USING btree (model_id);
CREATE INDEX IF NOT EXISTS ix_project_persona_model_scopes_project_persona_id ON project_persona_model_scopes USING btree (project_persona_id);
CREATE INDEX IF NOT EXISTS ix_project_personas_project_id ON project_personas USING btree (project_id);
CREATE INDEX IF NOT EXISTS ix_quantile_coverage_aggregate_column_id ON quantile_coverage USING btree (aggregate_column_id);
CREATE INDEX IF NOT EXISTS ix_quantile_coverage_aggregate_definition_id ON quantile_coverage USING btree (aggregate_definition_id);
CREATE INDEX IF NOT EXISTS ix_quantile_coverage_measure_id ON quantile_coverage USING btree (measure_id);
CREATE INDEX IF NOT EXISTS ix_query_logs_cache_status ON query_logs USING btree (cache_status);
CREATE INDEX IF NOT EXISTS ix_query_logs_client_kind ON query_logs USING btree (client_kind);
CREATE INDEX IF NOT EXISTS ix_query_logs_named_query_id ON query_logs USING btree (named_query_id);
CREATE INDEX IF NOT EXISTS ix_query_logs_parent_log_id ON query_logs USING btree (parent_log_id);
CREATE INDEX IF NOT EXISTS ix_query_logs_persona_id ON query_logs USING btree (persona_id);
CREATE INDEX IF NOT EXISTS ix_query_logs_status ON query_logs USING btree (status);
CREATE INDEX IF NOT EXISTS ix_query_miss_logs_persona_id ON query_miss_logs USING btree (persona_id);
CREATE INDEX IF NOT EXISTS ix_refresh_dependencies_downstream_aggregate_id ON refresh_dependencies USING btree (downstream_aggregate_id);
CREATE INDEX IF NOT EXISTS ix_refresh_dependencies_upstream_aggregate_id ON refresh_dependencies USING btree (upstream_aggregate_id);
CREATE INDEX IF NOT EXISTS ix_row_security_rules_mapping_table_id ON row_security_rules USING btree (mapping_table_id);
CREATE INDEX IF NOT EXISTS ix_row_security_rules_model_id ON row_security_rules USING btree (model_id);
CREATE INDEX IF NOT EXISTS ix_saved_pivot_views_model_id ON saved_pivot_views USING btree (model_id);
CREATE INDEX IF NOT EXISTS ix_saved_queries_model_id ON saved_queries USING btree (model_id);
CREATE INDEX IF NOT EXISTS ix_schema_change_events_model_id ON schema_change_events USING btree (model_id);
CREATE INDEX IF NOT EXISTS ix_schema_change_events_source_id ON schema_change_events USING btree (source_id);
CREATE INDEX IF NOT EXISTS ix_scratchpad_measures_model_id ON scratchpad_measures USING btree (model_id);
CREATE INDEX IF NOT EXISTS ix_solidatus_connections_model_id ON solidatus_connections USING btree (model_id);
CREATE INDEX IF NOT EXISTS ix_solidatus_connections_project_id ON solidatus_connections USING btree (project_id);
CREATE INDEX IF NOT EXISTS ix_solidatus_object_mappings_connection_id ON solidatus_object_mappings USING btree (connection_id);
CREATE INDEX IF NOT EXISTS ix_solidatus_sync_runs_connection_id ON solidatus_sync_runs USING btree (connection_id);
CREATE INDEX IF NOT EXISTS ix_source_column_statistics_model_column_id ON source_column_statistics USING btree (model_column_id);
CREATE INDEX IF NOT EXISTS ix_source_column_statistics_source_statistics_id ON source_column_statistics USING btree (source_statistics_id);
CREATE INDEX IF NOT EXISTS ix_source_join_statistics_data_source_id ON source_join_statistics USING btree (data_source_id);
CREATE INDEX IF NOT EXISTS ix_source_statistics_data_source_id ON source_statistics USING btree (data_source_id);
CREATE INDEX IF NOT EXISTS ix_source_statistics_model_table_id ON source_statistics USING btree (model_table_id);
CREATE INDEX IF NOT EXISTS ix_user_access_bindings_model_id ON user_access_bindings USING btree (model_id);
CREATE INDEX IF NOT EXISTS ix_user_access_bindings_project_id ON user_access_bindings USING btree (project_id);
CREATE INDEX IF NOT EXISTS ix_user_defined_attribute_column_refs_column_id ON user_defined_attribute_column_refs USING btree (column_id);
CREATE INDEX IF NOT EXISTS ix_user_defined_attributes_table_id ON user_defined_attributes USING btree (table_id);
CREATE INDEX IF NOT EXISTS ix_user_entity_pref_lookup ON user_entity_preferences USING btree (user_id, model_id, entity_type, preference_type);
CREATE INDEX IF NOT EXISTS ix_user_entity_preferences_user_id ON user_entity_preferences USING btree (user_id);
CREATE INDEX IF NOT EXISTS ix_webhook_deliveries_endpoint_id ON webhook_deliveries USING btree (endpoint_id);
CREATE INDEX IF NOT EXISTS ix_webhook_deliveries_next_attempt_at ON webhook_deliveries USING btree (next_attempt_at);
CREATE INDEX IF NOT EXISTS ix_webhook_deliveries_status ON webhook_deliveries USING btree (status);
CREATE UNIQUE INDEX IF NOT EXISTS uq_active_refresh_batch ON refresh_batches USING btree (tenant_id, model_id) WHERE (finished_at IS NULL);
CREATE UNIQUE INDEX IF NOT EXISTS uq_agent_turns_conversation_idempotency_key ON agent_turns USING btree (conversation_id, idempotency_key) WHERE (idempotency_key IS NOT NULL);
CREATE UNIQUE INDEX IF NOT EXISTS uq_conformed_dimensions_project_name_ownerless ON conformed_dimensions USING btree (project_id, name) WHERE (owner_model_id IS NULL);
CREATE UNIQUE INDEX IF NOT EXISTS uq_gateway_query_references_business_key ON gateway_query_references USING btree (model_id, queried_table, query_text_hash);
CREATE UNIQUE INDEX IF NOT EXISTS uq_hierarchy_definitions_default_time ON hierarchy_definitions USING btree (model_id) WHERE is_default_time;
CREATE UNIQUE INDEX IF NOT EXISTS uq_hierarchy_level_comparison ON hierarchy_level_attributes USING btree (level_id) WHERE ((role)::text = 'comparison'::text);
CREATE UNIQUE INDEX IF NOT EXISTS uq_measures_model_name_folded ON measures USING btree (model_id, lower((name)::text));
CREATE UNIQUE INDEX IF NOT EXISTS uq_named_queries_model_lower_name ON named_queries USING btree (model_id, lower((name)::text));
CREATE UNIQUE INDEX IF NOT EXISTS uq_named_set_model_lower_name ON named_sets USING btree (model_id, lower((name)::text));
CREATE UNIQUE INDEX IF NOT EXISTS uq_persona_technical_model ON personas USING btree (model_id) WHERE is_builtin_technical;
CREATE UNIQUE INDEX IF NOT EXISTS uq_pocket_global ON pocket_definitions USING btree (model_id, query_fingerprint, predicate_set_hash) WHERE ((persona_id IS NULL) AND (fact_group_id IS NULL) AND (retired_at IS NULL));
CREATE UNIQUE INDEX IF NOT EXISTS uq_pocket_group_global ON pocket_definitions USING btree (model_id, fact_group_id, query_fingerprint, predicate_set_hash) WHERE ((persona_id IS NULL) AND (fact_group_id IS NOT NULL) AND (retired_at IS NULL));
CREATE UNIQUE INDEX IF NOT EXISTS uq_pocket_group_persona ON pocket_definitions USING btree (model_id, fact_group_id, query_fingerprint, predicate_set_hash, persona_id) WHERE ((persona_id IS NOT NULL) AND (fact_group_id IS NOT NULL) AND (retired_at IS NULL));
CREATE UNIQUE INDEX IF NOT EXISTS uq_pocket_persona ON pocket_definitions USING btree (model_id, query_fingerprint, predicate_set_hash, persona_id) WHERE ((persona_id IS NOT NULL) AND (fact_group_id IS NULL) AND (retired_at IS NULL))
"""

COMMENTS = """
COMMENT ON COLUMN glossary_attachment.target_type IS 'dimension | measure | column | concept';
COMMENT ON COLUMN glossary_entry.source IS 'llm | user | llm_approved';
COMMENT ON COLUMN glossary_entry.status IS 'pending_review | approved | rejected';
COMMENT ON COLUMN glossary_entry.created_by IS 'user id of the modeller who authored or approved this version';
COMMENT ON COLUMN glossary_share_token.created_by IS 'modeller who issued the token'
"""


def upgrade() -> None:
    for block in (SEQUENCES, TABLES):
        for statement in block.strip().split(";\n"):
            op.execute(statement)
    for table, name, definition in FOREIGN_KEYS:
        if not constraint_exists(table, name):
            op.execute(f"ALTER TABLE {table} ADD CONSTRAINT {name} {definition}")
    for block in (INDEXES, COMMENTS):
        for statement in block.strip().split(";\n"):
            op.execute(statement)


def downgrade() -> None:
    raise RuntimeError("The first step of a database cannot be undone. Restore a backup instead.")
