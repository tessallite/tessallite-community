"""Named Query refresh — full CTAS on the shared artifact substrate.

Mirrors ``shared/pocket/refresh.py::refresh_pocket_definition`` (the
materialised-artifact template) with the incremental leg removed: v1 always
rebuilds the whole result table. Every load-bearing primitive is the SHARED
one, never a fork:

* the refresh lock — ``shared/named_query_refresh_lock`` (dedicated-connection
  advisory lock, Bug-6104/Fable F-1 pattern);
* drift re-validation — the query-router ``/validate`` round trip against the
  CURRENT deployed model;
* the build/version binding — ``capture_build_binding``/``apply_build_binding``
  (Bug-8250);
* the target + source routing bindings — ``capture_target_build_binding`` /
  ``capture_source_build_binding`` (Bug-8807/Bug-8780);
* the finalisation protocol — ``shared/named_query/refresh_guard``, reusing
  ``lock_finalization_rows`` and the shared binding re-proofs (Bug-8807/8827);
* the output-column manifest — the pocket ``RowManifest`` shape read back from
  the target catalogue (``resolve_materialised_columns``), which is what the
  query-router's projection-shape RLS proof consumes.

Incremental refresh is DEFERRED (spec §6.1): v1 always does a FULL CTAS.
"""
from __future__ import annotations

import logging
import types
import uuid
from contextlib import aclosing
from datetime import datetime, timezone
from typing import Any, Optional

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.exc import ObjectDeletedError

from shared.db.scoped_record import load_scoped_record
from shared.saved_result_as_of import apply_proven_as_of_watermark
from shared.source_snapshot import SourceMoment, prove_historical_read_tables, read_source_clock
from shared.artifact_table_name import new_artifact_table_name
from shared.aggregate_connection import is_same_database, resolve_source_connection
from shared.artifact_build_binding import apply_build_binding, capture_build_binding
from shared.artifact_location import (
    quoted_artifact_table as _quoted_table_ref,
    stored_target_location,
    stored_target_schema,
)
from shared.artifact_target_binding import (
    ArtifactTargetBuildBinding,
    capture_source_build_binding,
    capture_target_build_binding,
    freeze_source_execution_connection,
    freeze_target_execution_connection,
    has_current_function_semantics,
    prove_target_cleanup_connection,
)
from shared.auth.service_principal import (
    BUILD_SERVICE_ROLE,
    SCOPE_POCKET_REFRESH,
    create_service_access_token,
)
from shared.config.resolver import get_setting
from shared.config.settings import get_settings
from shared.config.source_db import (
    resolve_aggregate_target_defaults,
    resolve_target_schema,
)
from shared.connection_scope import (
    CrossProjectConnectionError,
    resolve_endpoint_connection_for_model,
)
from shared.connector_qualify import CONNECTOR_TO_SQLGLOT_DIALECT, quote_table_ref
from shared.db.models import (
    DataTarget,
    Model,
    NamedQuery,
    NamedQueryArtifact,
    NamedQueryRefreshRun,
    ProjectConnection,
)
from shared.db.model_lock import acquire_model_definition_lock
from shared.db.session import SystemSessionLocal
from shared.model_refresh_epoch import bump_data_epoch
from shared.source_updates import (
    assert_source_update_current,
    register_source_update_build,
    complete_source_update,
    physical_source_tables,
)
from shared.named_query_refresh_lock import (
    NamedQueryRefreshInFlightError,
    named_query_refresh_lock,
)
from shared.named_query.refresh_guard import (
    NQ_STATUS_FRESH,
    NQ_STATUS_INVALIDATING,
    NQ_STATUS_STALE,
    read_committed_named_query_status,
    read_named_query_finalization_state,
    resolve_named_query_serving_refusal,
)
from shared.pocket.structure import POCKET_TARGET_CONNECTORS as _NQ_TARGET_CONNECTORS
from shared.pocket.structure import unsupported_pocket_combo_reason
from shared.named_query.compilation import (
    NamedQueryRowSecurityLeakError,  # noqa: F401 — real compatibility imports
    NamedQueryRouteRefusedError,  # noqa: F401
    compile_named_query_sql,
)
from shared.named_query.result_order import (
    named_query_order_is_required, projected_result_order, stored_result_order,
)
from shared.physical_cleanup import (
    REFRESH_CANDIDATE, REFRESH_SUPERSEDED, _named_query_has_built_generation,
    attempt_scheduled_physical_cleanup, refresh_table_cleanup_location, schedule_table_physical_cleanup,
)
from shared.pocket.row_manifest import (
    build_project_is_addressable_by_the_serving_path,
    clear_pocket_row_manifest,
    resolve_materialised_columns,
)
from shared.schemas.connection_type import normalize_connection_type
from shared.semantic.materialization_plan import (
    execute_materialization_statements,
    render_materialization_ctas,
    render_materialization_statement,
    supports,
)
from shared.source_executor import (
    ensure_target_schema,
    execute_source_ddl,
    execute_source_sql_scalar,
    open_source_connection,
    resolve_connector_type,
    stream_to_staging_table,
    table_storage_bytes,
)

logger = logging.getLogger(__name__)

NQ_RUN_STATUS_COMPLETED = "completed"

_settings = get_settings()


class NamedQueryMaxRowsExceededError(ValueError):
    """The materialised cardinality exceeded the configured row cap."""


def _mint_service_token(tenant_id: str) -> str:
    """Mint a short-lived JWT for internal service-to-service calls.

    The materialisation SELECT must run under the system service identity,
    never the caller's token — under the caller's token the router would wrap
    the rewrite with that caller's row-security predicate and the Named Query
    would cache only the refresher's permitted rows.
    """
    return create_service_access_token(
        principal="named-query-refresh",
        tenant_id=tenant_id,
        role=BUILD_SERVICE_ROLE,
        ttl_minutes=5,
        scopes=[SCOPE_POCKET_REFRESH],
    )


async def _validate_definition_via_router(
    model_id: object,
    definition_sql: str,
    bearer_token: str,
    model_slug: str,
) -> Optional[str]:
    """Re-validate the definition against the CURRENT deployed model.

    Returns a structured failure reason (str) on any violation — this is the
    model/source-drift invalidation path (spec §8). Returns None when valid.
    Raises when the router cannot answer (retried by the caller's failure
    handling, which lands the artifact ``failed``).
    """
    url = f"{_settings.QUERY_ROUTER_URL}/api/v1/validate"
    headers = {"Authorization": f"Bearer {bearer_token}"}
    body = {
        "model_id": str(model_id),
        "raw_query": definition_sql,
        "protocol": "jdbc",
        "dialect": "postgres",
    }
    async with httpx.AsyncClient(timeout=30.0) as client:
        resp = await client.post(url, json=body, headers=headers)
    if resp.status_code >= 500:
        raise RuntimeError(f"Query router validate returned HTTP {resp.status_code}")
    if resp.status_code >= 400:
        try:
            payload = resp.json()
            detail = payload.get("detail") if isinstance(payload, dict) else None
            if not isinstance(detail, str) or not detail:
                detail = resp.text
        except Exception:
            detail = resp.text or f"Query router returned HTTP {resp.status_code}"
        return f"Named Query definition failed validation: {detail}"
    data = resp.json()
    if not data.get("ok"):
        errors = data.get("errors") or ["validation failed"]
        return "Named Query definition failed validation: " + "; ".join(
            str(e) for e in errors
        )
    # Fail closed when the definition does not reference this model's slug —
    # the rewrite must be pinned to the model (same F-005-03 rule as pockets).
    tables = _definition_from_tables(definition_sql)
    if model_slug and tables and not any(
        (t or "").lower() == model_slug for t in tables
    ):
        return (
            f"Named Query definition does not reference the model "
            f"'{model_slug}': {sorted(set(tables))}"
        )
    return None


def _definition_from_tables(definition_sql: str) -> list[str]:
    """Best-effort FROM-table names of the definition (for the slug pin)."""
    try:
        import sqlglot
        from sqlglot import exp

        ast = sqlglot.parse_one(definition_sql)
        return [
            t.name
            for t in ast.find_all(exp.Table)
            if t.name and not t.name.startswith("@")
        ]
    except Exception:  # pragma: no cover - defensive
        return []


async def _get_rewritten_sql(
    model_id: object, definition_sql: str, bearer_token: str, *,
    historical_read_as_of: SourceMoment | None = None,
    historical_read_sink: dict | None = None,
) -> str:
    plan = await compile_named_query_sql(
        model_id, definition_sql, bearer_token,
        router_url=_settings.QUERY_ROUTER_URL, return_data=True,
        historical_read_as_of=historical_read_as_of,
    )
    # During a rolling upgrade a router can still produce the old SQL. Refuse
    # it before source I/O so it cannot be stamped with the scheduler's version.
    if not has_current_function_semantics(plan):
        raise ValueError("Named Query refresh requires a query router with current function semantics.")
    population_version = plan.get("named_query_population_contract_version")
    if type(population_version) is not int or population_version != NQ_POPULATION_CONTRACT_VERSION:
        raise ValueError("Named Query refresh requires a query router with the current population contract.")
    if historical_read_sink is not None:
        historical_read_sink["applied"] = bool(plan.get("historical_read_applied"))
        historical_read_sink["tables"] = plan.get("historical_read_tables")
    return plan["rewritten_query"]


async def _load_deployed_named_query_definition(
    db: AsyncSession,
    model: Model,
    named_query: NamedQuery,
    *,
    deployed_version_id: Any = None,
) -> tuple[dict, types.SimpleNamespace]:
    """Load the DEPLOYED definition of a Named Query from the deployed snapshot.

    Bug-9161 corrected Phase 1: the refresh build must materialise the
    DEPLOYED definition (governed model content — invariant 7), never the live
    ORM row, which can carry a draft edit made after the last deploy. Uses the
    same shared authority every snapshot-pinned family resolver uses
    (``shared/deploy_resolver_core``, Bug-8384):

    * model not deployed -> clear error;
    * deployed version row / snapshot missing or malformed -> clear error
      (fail closed, never fall back to the live definition);
    * the NQ id absent from the snapshot -> clear error (it is not part of the
      deployed version).

    ``deployed_version_id`` (NQ2C-F3 / Bug-8412): when the caller already
    captured the deployed pointer it is building FOR (the build-binding
    capture), the snapshot is read from THAT pointer — ``load_scoped_record(db, ModelVersion,
    version_id, model_id=model.id)`` — instead of the ``model`` row's
    (possibly older) ``deployed_version_id``. The stamp and the content then
    provably come from ONE pointer read. Fail-closed is preserved: a missing
    or mismatched version row raises, and an undeployed pointer raises the
    same clear error as the model-row path.

    Returns ``(deployed_snapshot, definition_row)`` where ``definition_row`` is
    a namespace carrying only the deployed values this refresh consumes:
    ``definition_sql`` and ``row_cap``. Target/policy/artifact state stays live.
    """
    from shared.db.models import ModelVersion
    from shared.deploy_resolver_core import (
        index_snapshot_rows,
        load_deployed_snapshot,
        snapshot_has_shape,
    )

    class _DeployedNamedQueryUnavailable(ValueError):
        pass

    if deployed_version_id is None:
        snapshot = await load_deployed_snapshot(
            db, model, family="named_queries",
            error_cls=_DeployedNamedQueryUnavailable,
        )
    else:
        # NQ2C-F3: the snapshot is read BY the captured build pointer, so the
        # stamped ``built_for_version_id`` and the compiled content provably
        # come from one pointer read (Bug-8412 ordering). Fail-closed: a
        # missing / mismatched / malformed version row raises — never a live
        # fallback.
        version = await load_scoped_record(db, ModelVersion, deployed_version_id, model_id=model.id)
        if version is None:
            raise _DeployedNamedQueryUnavailable(
                "The deployed model version could not be found."
            )
        snapshot = version.snapshot_json
        if not isinstance(snapshot, dict) or not snapshot_has_shape(
            snapshot, "named_queries"
        ):
            raise _DeployedNamedQueryUnavailable(
                "The deployed model snapshot is empty or malformed."
            )
    if snapshot is None:
        raise ValueError(
            f"Model {model.id} is not deployed; deploy it before refreshing "
            f"Named Query '{named_query.name}' — its deployed definition is "
            f"the build authority."
        )
    rows = index_snapshot_rows(snapshot, "named_queries")
    row = rows.get(str(named_query.id))
    if row is None:
        raise ValueError(
            f"Named Query '{named_query.name}' ({named_query.id}) is not part "
            f"of the model's deployed snapshot; deploy the model so the "
            f"definition can be materialised."
        )
    return snapshot, types.SimpleNamespace(
        definition_sql=str(row.get("definition_sql") or ""),
        row_cap=row.get("row_cap"),
    )


def _resolve_target_schema(artifact: NamedQueryArtifact, target: DataTarget) -> str:
    return stored_target_schema(artifact.target_schema, target.config)


def _resolve_target_location(artifact: NamedQueryArtifact, target: DataTarget) -> tuple[str, str]:
    return stored_target_location(
        artifact.target_schema, artifact.physical_table_name, target.config,
    )


async def resolve_named_query_physical_table(
    artifact: "NamedQueryArtifact",
    model_id: object,
    db: AsyncSession,
) -> tuple[Any, str, str, str] | None:
    """Resolve a Named Query artifact's materialised table to detached cleanup
    identity (F-013-07). Mirrors ``resolve_pocket_physical_table``.

    Returns ``(connection, connector, schema, qualified_table_name)``, or None
    when there is no outstanding physical identity (no ``physical_table_name``)
    or the target cannot be resolved safely (missing target, a cross-project
    connection, or a current endpoint that differs from the recorded build
    binding — fail closed and retain the table). The artifact carries no
    ``model_id`` of its own, so the owning model id is passed in.
    """
    table_name = str(getattr(artifact, "physical_table_name", "") or "").strip()
    if not table_name:
        return None
    target = await load_scoped_record(db, DataTarget, artifact.target_id, model_id=model_id)
    if target is None:
        return None
    try:
        conn = await resolve_endpoint_connection_for_model(
            db, target, model_id=model_id
        )
    except CrossProjectConnectionError:
        logger.error(
            "resolve_named_query_physical_table: refusing NQ artifact %s "
            "storage — its target connection is not in the project of "
            "model %s (rejected fail-closed)",
            getattr(artifact, "id", "?"), model_id,
        )
        return None
    except ValueError:
        return None

    connector = normalize_connection_type(conn.connection_type)
    # A repointed target or connection can name another database that holds a
    # same-named table. Prove the endpoint we will dial is the one the current
    # table was built on, and hand DDL that proven address.
    recorded = recorded_named_query_build_binding(artifact)
    if recorded is None:
        logger.warning(
            "Retaining Named Query table %s: its build storage identity is not recorded",
            table_name,
        )
        return None
    try:
        conn, _ = await prove_target_cleanup_connection(
            target, conn, recorded, tenant_session=db,
        )
    except Exception:
        logger.warning(
            "Retaining Named Query table %s: its storage identity could not be confirmed",
            table_name, exc_info=True,
        )
        return None
    if conn is None:
        logger.warning(
            "Retaining Named Query table %s: its target now names a different database",
            table_name,
        )
        return None
    target_schema, target_table = _resolve_target_location(artifact, target)

    if connector == "bigquery":
        defaults = await resolve_aggregate_target_defaults(
            tenant_session=db, project_id=conn.project_id,
        )
        from shared.config.source_db import resolve_connection_bq_project

        tgt_ref = resolve_target_schema(
            "bigquery", target.config or {}, defaults,
            schema_override=artifact.target_schema,
            connection_bq_project=resolve_connection_bq_project(conn),
        )
        dotted = tgt_ref.qualified_table(target_table)
        target_schema = tgt_ref.schema
    else:
        dotted = (
            f"{target_schema}.{target_table}" if target_schema else target_table
        )

    return conn, connector, target_schema, dotted


def recorded_named_query_build_binding(
    artifact: "NamedQueryArtifact",
) -> ArtifactTargetBuildBinding | None:
    """The storage binding recorded by the build of the artifact's current table.

    A completed refresh keeps it in the row manifest, which a pending source
    update moves aside. A failed refresh or a target/connection repoint clears
    it, and then nothing proves where the table was written.
    """
    manifest = getattr(artifact, "row_manifest", None) or (
        getattr(artifact, "source_update_previous_manifest", None) or {}
    ).get("manifest")
    if not isinstance(manifest, dict):
        return None
    binding = manifest.get("target_binding")
    if not isinstance(binding, dict) or (
        manifest.get("physical_table_name") != getattr(artifact, "physical_table_name", None)
    ):
        return None
    return ArtifactTargetBuildBinding.from_dict(binding)




async def queue_publication_replacement(db: AsyncSession, model_id, query_id) -> None:
    """Restore a lost manual refresh request against the restored model's target."""
    if not await db.scalar(select(DataTarget.id).where(DataTarget.model_id == model_id).limit(1)):
        return
    query = await db.get(NamedQuery, query_id, populate_existing=True)
    model = await db.get(Model, model_id, populate_existing=True)
    if query is None or model is None or query.model_id != model.id:
        raise ValueError("Cannot queue a replacement outside the restored model")
    artifact = await _get_or_create_artifact(db, query, model)
    artifact.publication_rebuild = True
    await db.flush()


async def _get_or_create_artifact(
    db: AsyncSession,
    named_query: NamedQuery,
    model: Model,
) -> NamedQueryArtifact:
    """Return the existing artifact or mint one on first refresh.

    The FIRST target of the model (stable order) is the materialisation
    target; a model without any DataTarget cannot materialise and fails with a
    clear reason.
    """
    existing = (
        await db.execute(
            select(NamedQueryArtifact).where(
                NamedQueryArtifact.named_query_id == named_query.id
            )
        )
    ).scalar_one_or_none()
    if existing is not None:
        return existing
    target = (
        await db.execute(
            select(DataTarget)
            .where(DataTarget.model_id == named_query.model_id)
            .order_by(DataTarget.created_at, DataTarget.id)
            .limit(1)
        )
    ).scalar_one_or_none()
    if target is None:
        raise ValueError(
            "This model has no data target, so the Named Query cannot be "
            "materialised. Configure a target and refresh again."
        )
    artifact = NamedQueryArtifact(
        named_query_id=named_query.id,
        target_id=target.id,
        physical_table_name=new_artifact_table_name("nq", model.seed),
        status=NQ_STATUS_STALE,
    )
    db.add(artifact)
    await db.flush()
    return artifact


async def _refresh_same_db(
    *,
    select_sql: str,
    target_conn: ProjectConnection,
    target_schema: str,
    target_table: str,
    table_ref: str,
    db: AsyncSession,
    result_order: list[dict] | None = None,
) -> tuple[Optional[int], Optional[int]]:
    """Full CTAS on a same-database target (PostgreSQL family)."""
    connector = normalize_connection_type(target_conn.connection_type)
    plan = render_materialization_ctas(table_ref, select_sql, target_connector=connector)
    if result_order is not None:
        result_order.extend(projected_result_order(
            select_sql, dialect=CONNECTOR_TO_SQLGLOT_DIALECT[connector],
        ) or [])
    async with open_source_connection(target_conn, purpose="named_query_refresh", tenant_session=db) as sc:
        for statement in plan.statements:
            await sc.execute(statement)
        row = await sc.fetch_one(render_materialization_statement(
            f"SELECT COUNT(*) AS c FROM {table_ref}", target_connector=connector,
        ))
        row_count = int(row["c"]) if row and row.get("c") is not None else None
        storage_bytes = await table_storage_bytes(
            target_conn, target_schema, target_table, source_connection=sc, tenant_session=db,
        )
    return row_count, storage_bytes


async def _refresh_same_db_bigquery(
    *,
    select_sql: str,
    artifact: NamedQueryArtifact,
    target_conn: ProjectConnection,
    target: DataTarget,
    target_schema: str,
    target_table: str,
    db: AsyncSession,
    result_order: list[dict] | None = None,
) -> tuple[str, Optional[int], Optional[int]]:
    """Atomic CREATE OR REPLACE TABLE into a BigQuery target.

    Mirrors the pocket BigQuery path (Bug-5475): source and target are the
    same BigQuery connection, the router-rewritten SELECT is already BigQuery
    dialect and executes in-place.
    """
    defaults = await resolve_aggregate_target_defaults(
        tenant_session=db, project_id=target_conn.project_id,
    )
    from shared.config.source_db import resolve_connection_bq_project

    tgt_ref = resolve_target_schema(
        "bigquery", target.config or {}, defaults,
        schema_override=artifact.target_schema,
        connection_bq_project=resolve_connection_bq_project(target_conn),
    )
    schema = tgt_ref.schema or target_schema
    dotted = tgt_ref.qualified_table(target_table)
    table_ref = quote_table_ref("postgresql", dotted)
    connector = normalize_connection_type(target_conn.connection_type)
    plan = render_materialization_ctas(table_ref, select_sql, target_connector=connector)
    if result_order is not None:
        result_order.extend(projected_result_order(
            select_sql, dialect=CONNECTOR_TO_SQLGLOT_DIALECT[connector],
        ) or [])

    await ensure_target_schema(target_conn, schema, tenant_session=db)
    await execute_materialization_statements(
        plan.statements, connection=target_conn, execute_ddl=execute_source_ddl,
        tenant_session=db,
    )
    count_row = await execute_source_sql_scalar(
        target_conn,
        render_materialization_statement(
            f"SELECT COUNT(*) AS c FROM {table_ref}", target_connector=connector,
        ),
        tenant_session=db,
    )
    row_count = int(count_row) if count_row is not None else None
    storage_bytes = await table_storage_bytes(
        target_conn, schema, target_table,
        bq_project=tgt_ref.bq_project or None,
        tenant_session=db,
    )
    return schema, row_count, storage_bytes


async def _refresh_cross_db(
    *,
    model_id: object,
    select_sql: str,
    target_conn: ProjectConnection,
    source_conn: ProjectConnection | None = None,
    target_schema: str,
    target_table: str,
    db: AsyncSession,
) -> tuple[Optional[int], Optional[int]]:
    """Materialise across databases by streaming into staging.

    Always a full replace (same as the pocket cross-db path): the rewritten
    source SELECT streams through ``stream_to_staging_table``.
    """
    source_conn = source_conn or await resolve_source_connection(model_id, db)
    await ensure_target_schema(target_conn, target_schema, tenant_session=db)

    from shared.staging_types import batches_with_declared_types, infer_col_types as _infer_fn

    declared_types: dict[str, str] = {}
    source_types: dict[str, str] = {}
    target_connector = normalize_connection_type(target_conn.connection_type)

    async def _streaming_batches():
        async with open_source_connection(source_conn, purpose="named_query_refresh", tenant_session=db) as sc:
            async with aclosing(batches_with_declared_types(
                sc.fetch_batched(select_sql, batch_size=20_000, column_types=source_types),
                source_types, declared_types,
                source_dialect=normalize_connection_type(source_conn.connection_type),
                target_connector=target_connector,
                artifact="Named Query",
            )) as batches:
                async for batch in batches:
                    yield batch

    row_count = await stream_to_staging_table(
        target_conn, target_schema, target_table,
        _streaming_batches(),
        batch_size=20_000,
        infer_types_fn=lambda rows, columns, declared, prior: _infer_fn(
            rows, columns, declared, prior, target_connector=target_connector,
        ),
        declared_types=declared_types,
        tenant_session=db,
    )
    async with open_source_connection(target_conn, purpose="named_query_refresh", tenant_session=db) as sc:
        storage_bytes = await table_storage_bytes(
            target_conn, target_schema, target_table, source_connection=sc, tenant_session=db,
        )
    return row_count, storage_bytes


# NQ-2/Bug-9161 (corrected Phase 1): the canonical-population CONTRACT now lives
# in ``shared/named_query/population_contract.py`` -- a dependency-light module
# the query-router serve path can import without dragging this heavyweight
# build-side module onto its import graph (Bug-9174/NQ2R1-F7). The two contract
# names are re-exported here for consumers and tests that import through the
# refresh module. Bump NQ_POPULATION_CONTRACT_VERSION there whenever the NQ
# population compile logic changes: every artifact carrying an older (or no)
# fingerprint is refused at serve and falls back to live until rebuilt.
# See docs/questions/questions_named-query-population.md.
from shared.named_query.population_contract import (  # noqa: F401
    NQ_CANONICAL_DIALECT,
    NQ_CANONICAL_FORCE_ROUTE,
    NQ_CANONICAL_INCLUDE_HIDDEN,
    NQ_CANONICAL_PROTOCOL,
    NQ_POPULATION_CONTRACT_VERSION,
    named_query_population_fingerprint,
    named_query_population_manifest_matches,
)
from shared.named_query.star_expansion import (  # noqa: F401
    expand_named_query_star_definition,
)


async def _build_named_query_row_manifest(
    *,
    artifact: NamedQueryArtifact,
    run_id: object,
    target_conn: ProjectConnection,
    target_schema: Optional[str],
    target_table: str,
    target: DataTarget,
    deployed_version_id: object = None,
    population_fingerprint: Optional[str] = None,
    tenant_session: Any = None,
    target_binding_dict: Optional[dict] = None,
    source_binding_dict: Optional[dict] = None,
    result_order: list[dict] | None = None,
) -> dict | None:
    """Read and build a row manifest for ``run_id`` without ORM mutation.

    Mirrors ``write_pocket_row_manifest`` (Bug-8393/Bug-8473/Bug-8780): the
    columns are read back from the target catalogue, the already-captured
    target + source build bindings are recorded verbatim, and the manifest is
    The caller assigns the returned dictionary in the same transaction as
    ``active_refresh_run_id``. Returns a dictionary on success or ``None`` on a
    fail-closed manifest read. The refresh publishes a replacement only when
    the resulting manifest proves the population it was built for.
    """
    from shared.semantic.artifact_manifest import RowManifest, compute_row_manifest_hash

    system_session = None
    try:
        from shared.db.session import SystemSessionLocal

        async with SystemSessionLocal() as sys_db:
            system_session = sys_db
            try:
                if not build_project_is_addressable_by_the_serving_path(
                    target, target_conn,
                ):
                    raise ValueError(
                        "this BigQuery build wrote to a project the serving "
                        "path cannot name; refusing to write a manifest for a "
                        "table the query will never read"
                    )
                columns = await resolve_materialised_columns(
                    target_conn,
                    schema=target_schema,
                    table=target_table,
                    tenant_session=tenant_session,
                    system_session=system_session,
                )
                if not columns:
                    raise ValueError(
                        f"Target catalogue reports no columns for named query "
                        f"table {target_schema or ''}.{target_table}"
                    )
                manifest = RowManifest(
                    deployed_version_id=(
                        str(deployed_version_id) if deployed_version_id else None
                    ),
                    row_definition_fingerprint=population_fingerprint,
                    columns=columns,
                    attribute_edges=[],
                    build_refresh_run_id=str(run_id),
                    target_binding=target_binding_dict,
                    source_binding=source_binding_dict,
                    result_order=result_order or None,
                    physical_table_name=target_table,
                )
                if result_order:
                    verified_collations: dict[str, str] = {}
                    order = await stored_result_order(
                        manifest.to_dict(), connection=target_conn, schema=target_schema, table=target_table,
                        tenant_session=tenant_session, verified_collations=verified_collations,
                    )
                    manifest.result_order = [
                        {**entry, "verified_collation": verified_collations[entry["column"]]}
                        if entry["column"] in verified_collations else entry
                        for entry in result_order
                    ] if order is not None else None
                manifest.manifest_hash = compute_row_manifest_hash(manifest)
                return manifest.to_dict()
            except Exception:
                logger.warning(
                    "Named Query row manifest not written for artifact %s "
                    "(run %s); it will not be served under row-level security "
                    "until a later refresh records its materialised columns",
                    getattr(artifact, "id", None), run_id, exc_info=True,
                )
                return None
    except Exception:
        logger.warning(
            "Named Query row manifest not written for artifact %s (run %s); "
            "the system-scoped endpoint could not be resolved",
            getattr(artifact, "id", None), run_id, exc_info=True,
        )
        return None


async def write_named_query_row_manifest(
    *,
    artifact: NamedQueryArtifact,
    run_id: object,
    target_conn: ProjectConnection,
    target_schema: Optional[str],
    target_table: str,
    target: DataTarget,
    deployed_version_id: object = None,
    population_fingerprint: Optional[str] = None,
    tenant_session: Any = None,
    target_binding_dict: Optional[dict] = None,
    source_binding_dict: Optional[dict] = None,
) -> bool:
    """Persist a manifest using the caller's current transaction.

    Kept as a compatibility wrapper for non-refresh callers. The refresh path
    reads with ``_build_named_query_row_manifest`` first and performs the
    assignment while holding Bug-9193's model lock.
    """
    from shared.db.models import NamedQuery

    # This wrapper is a shared write site even though the current production
    # refresh path uses the non-mutating builder directly. Keep future callers
    # from bypassing Bug-9193 merely because they do not own the refresh
    # coroutine's lock context.
    if tenant_session is None:
        # There is no transaction on which to take the model lock, so fail
        # closed without mutating the artifact. Production callers pass the
        # tenant session; the guard keeps this compatibility helper's old
        # optional argument from becoming an unlocked write path.
        return False
    named_query = await tenant_session.get(NamedQuery, artifact.named_query_id)
    if named_query is None:
        return False
    manifest = await _build_named_query_row_manifest(
        artifact=artifact,
        run_id=run_id,
        target_conn=target_conn,
        target_schema=target_schema,
        target_table=target_table,
        target=target,
        deployed_version_id=deployed_version_id,
        population_fingerprint=population_fingerprint,
        tenant_session=tenant_session,
        target_binding_dict=target_binding_dict,
        source_binding_dict=source_binding_dict,
    )
    await acquire_model_definition_lock(tenant_session, named_query.model_id)
    if manifest is None:
        clear_pocket_row_manifest(artifact, generation_run_id=run_id)
        return False
    artifact.row_manifest = manifest
    artifact.active_refresh_run_id = run_id
    return True


def _mark_run_failed(
    run: NamedQueryRefreshRun, reason: str, now: datetime,
) -> None:
    run.status = "failed"
    run.completed_at = now
    run.error_message = reason[:1000]


def stamp_named_query_refresh_failure(
    artifact: NamedQueryArtifact | None,
    run: NamedQueryRefreshRun,
    reason: str,
) -> None:
    """Record the failed attempt without replacing a committed generation."""
    _mark_run_failed(run, reason, datetime.now(timezone.utc))
    if artifact is None:
        return
    if artifact.status == NQ_STATUS_FRESH:
        artifact.failure_reason = run.error_message
        return
    # A stale result that was built keeps its state. One that was never built
    # has nothing to keep, so its author sees the failed refresh.
    if artifact.status == NQ_STATUS_STALE and _named_query_has_built_generation(artifact):
        return
    if artifact.source_update_epoch is not None:
        if artifact.status == NQ_STATUS_INVALIDATING:
            artifact.status = NQ_STATUS_STALE
        return
    artifact.status = "failed"
    artifact.failure_reason = run.error_message
    if isinstance(artifact.row_manifest, dict) and recorded_named_query_build_binding(artifact) is not None:
        # Failure removes serving admission, but the prior table still needs
        # its build address for retirement or a subsequent rebuild.
        artifact.source_update_previous_manifest = {"manifest": artifact.row_manifest}
    clear_pocket_row_manifest(artifact)


async def _recover_failed_refresh_state(
    db: AsyncSession,
    *,
    named_query_id: object,
    model_id: object,
    run_id: object,
    artifact_id: object,
    reason: str,
    scheduled_started_at: datetime | None = None,
) -> NamedQueryRefreshRun | None:
    """Recover failure metadata on a clean transaction after a DB error.

    A PostgreSQL statement error aborts the current transaction. Reading an ORM
    object or taking the model lock before rolling back then raises the generic
    ``InFailedSqlTransaction`` error and leaves the refresh stuck. Recovery rolls
    back first and takes the model definition lock before reading the IDs.
    A scheduled start rolled back before commit gets a failure record only
    while the original query survives.
    """
    try:
        await db.rollback()
        await acquire_model_definition_lock(db, model_id)
        named_query = await load_scoped_record(db, NamedQuery, named_query_id, model_id=model_id)
        if named_query is None:
            await db.rollback()
            return None
        run = await load_scoped_record(db, NamedQueryRefreshRun, run_id, named_query_id=named_query_id) if run_id is not None else None
        if run is None:
            # Only a scheduler-owned start transaction may lose its pending
            # insert. No build was registered, so the committed storage keeps
            # its state; a result still served only records the failure.
            if scheduled_started_at is None:
                await db.rollback()
                return None
            run = NamedQueryRefreshRun(
                id=run_id if run_id is not None else uuid.uuid4(),
                named_query_id=named_query_id,
                refresh_mode="full",
                triggered_by="scheduler",
                started_at=scheduled_started_at,
            )
            db.add(run)
            artifact_id = (await db.execute(
                select(NamedQueryArtifact.id).where(
                    NamedQueryArtifact.named_query_id == named_query_id,
                    NamedQueryArtifact.status == NQ_STATUS_FRESH,
                )
            )).scalar_one_or_none()
        if run.status == NQ_RUN_STATUS_COMPLETED:
            return run
        artifact = None
        if artifact_id is not None:
            artifact = await load_scoped_record(db, NamedQueryArtifact, artifact_id, named_query_id=named_query_id)
        stamp_named_query_refresh_failure(artifact, run, reason)
        await db.commit()
        await db.refresh(run)
        return run
    except Exception as recovery_error:
        try:
            await db.rollback()
        except Exception:
            logger.exception(
                "Named Query refresh recovery rollback failed for run %s",
                run_id,
            )
        logger.exception(
            "Named Query refresh failure could not be durably stamped for run %s: %s",
            run_id,
            recovery_error,
        )
        return None


async def refresh_named_query_artifact(
    named_query_id: object,
    db: AsyncSession,
    *,
    triggered_by: str = "api",
    bearer_token: Optional[str] = None,
    tenant_id: Optional[str] = None,
    existing_run_id: object = None,
) -> NamedQueryRefreshRun:
    """Refresh a Named Query's materialised result table (full CTAS).

    The F-005-23 pattern: ``existing_run_id`` lets the async manual path
    pre-create a ``queued`` run and have this function adopt it.
    """
    named_query = await db.get(NamedQuery, named_query_id)
    if named_query is None:
        raise ValueError(f"NamedQuery {named_query_id} not found")

    if not tenant_id and isinstance(getattr(db, "info", None), dict):
        tenant_id = db.info.get("tenant_id")
    service_token = _mint_service_token(tenant_id or "system")

    existing_run: Optional[NamedQueryRefreshRun] = None
    if existing_run_id is not None:
        existing_run = await load_scoped_record(db, NamedQueryRefreshRun, existing_run_id, named_query_id=named_query.id)
        if existing_run is None:
            raise ValueError(
                f"NamedQueryRefreshRun {existing_run_id} not found for "
                f"named query {named_query_id}"
            )

    # Cache identity before any build, external call, commit, or rollback. A
    # DBAPI failure expires/invalidates ORM state, so recovery must never read
    # ``named_query.model_id`` or another live attribute from the old objects.
    model_id_for_recovery = named_query.model_id
    run_id_for_recovery = getattr(existing_run, "id", None)
    artifact_id_for_recovery = None
    failure_recovery_attempted = False
    # Only until the first commit can this call own an uncommitted scheduled run.
    scheduled_started_at = (
        datetime.now(timezone.utc) if triggered_by == "scheduler" and existing_run is None else None
    )

    try:
        async with named_query_refresh_lock(db, named_query.id):
            try:
                await db.refresh(named_query)
            except ObjectDeletedError as exc:
                raise ValueError(
                    f"NamedQuery {named_query_id} was deleted while its "
                    f"refresh was starting"
                ) from exc

            model = await db.get(Model, named_query.model_id)
            model_slug = ""
            if model is not None:
                model_slug = (getattr(model, "slug", "") or "").lower()
            if model is None:
                raise ValueError(
                    f"Model {named_query.model_id} for named query "
                    f"{named_query.id} not found"
                )

            # Freeze the deployed pointer this materialisation is built FOR
            # (Bug-8412: captured before the definition is read, stamped on
            # success, never re-read at write time).
            _build_binding = await capture_build_binding(db, named_query.model_id)

            # The DEPLOYED definition is the build authority (Bug-9161
            # corrected Phase 1): read it from the deployed snapshot — never
            # the live ORM row, which can carry a draft edit made after the
            # last deploy — and EXPAND a row-preserving star definition to its
            # explicit exposed-field projection so the canonical source compile
            # joins the model's declared relations instead of collapsing to the
            # anchor table (see shared/named_query/star_expansion.py).
            # NQ2C-F3: the snapshot is loaded BY the captured build pointer
            # (``_build_binding.version_id``), so the manifest stamp and the
            # compiled content provably come from ONE pointer read — the
            # ``model`` ORM row read above is t1 state and is used only for
            # identity/slug, never as the snapshot pointer.
            _deployed_snapshot, _deployed_nq = (
                await _load_deployed_named_query_definition(
                    db, model, named_query,
                    deployed_version_id=_build_binding.version_id,
                )
            )
            definition_sql = expand_named_query_star_definition(
                _deployed_nq.definition_sql, _deployed_snapshot,
            )

            # Drift re-validation against the CURRENT deployed model, over the
            # deployed (expanded) definition this build compiles.
            validate_token = bearer_token or service_token
            try:
                invalid_reason = await _validate_definition_via_router(
                    named_query.model_id,
                    definition_sql,
                    validate_token,
                    model_slug,
                )
            except RuntimeError as exc:
                invalid_reason = str(exc)
            if invalid_reason is not None:
                # Bug-9193: the run/artifact failure state is snapshot-owned
                # model content. Take the model-definition lock before any
                # ORM mutation (including adding a new run), not merely the
                # per-NQ refresh lock.
                await acquire_model_definition_lock(db, named_query.model_id)
                now = datetime.now(timezone.utc)
                if existing_run is not None:
                    run = existing_run
                    _mark_run_failed(run, invalid_reason, now)
                else:
                    run = NamedQueryRefreshRun(
                        id=uuid.uuid4(),
                        named_query_id=named_query.id,
                        refresh_mode="full",
                        status="failed",
                        triggered_by=triggered_by,
                        error_message=invalid_reason[:1000],
                        completed_at=now,
                    )
                    db.add(run)
                artifact = (
                    await db.execute(
                        select(NamedQueryArtifact).where(
                            NamedQueryArtifact.named_query_id == named_query.id
                        )
                    )
                ).scalar_one_or_none()
                artifact_id_for_recovery = getattr(artifact, "id", None)
                run_id_for_recovery = getattr(run, "id", run_id_for_recovery)
                if artifact is not None:
                    stamp_named_query_refresh_failure(artifact, run, invalid_reason)
                await db.commit()
                scheduled_started_at = None
                await db.refresh(run)
                return run

            # Bug-9193: _get_or_create_artifact may INSERT and flush an
            # artifact, so the model lock must precede the helper rather than
            # follow it. This lock remains held only through the metadata
            # start transaction; the slow physical build begins after commit.
            await acquire_model_definition_lock(db, named_query.model_id)
            artifact = await _get_or_create_artifact(db, named_query, model)
            artifact_id_for_recovery = getattr(artifact, "id", None)
            target = await load_scoped_record(db, DataTarget, artifact.target_id, model_id=named_query.model_id)
            if target is None:
                raise ValueError(
                    f"DataTarget {artifact.target_id} for named query "
                    f"{named_query.id} not found"
                )
            try:
                target_conn = await resolve_endpoint_connection_for_model(
                    db, target, model_id=named_query.model_id
                )
            except (CrossProjectConnectionError, ValueError) as exc:
                raise ValueError(
                    f"Named Query target connection invalid: {exc}"
                ) from exc
            source_conn = await resolve_source_connection(named_query.model_id, db)
            cross_db = not is_same_database(source_conn, target_conn)

            target_connector = normalize_connection_type(
                target_conn.connection_type
            )
            source_connector = await resolve_connector_type(source_conn)
            combo_error = unsupported_pocket_combo_reason(
                source_connector, target_connector, cross_db
            )
            if combo_error is not None:
                # The model lock above is still held in this transaction, but
                # keep the acquisition explicit at this failure boundary so a
                # future refactor cannot move the branch ahead of the guard.
                await acquire_model_definition_lock(db, named_query.model_id)
                if existing_run is not None:
                    run = existing_run
                    _mark_run_failed(run, combo_error, datetime.now(timezone.utc))
                else:
                    run = NamedQueryRefreshRun(
                        id=uuid.uuid4(),
                        named_query_id=named_query.id,
                        refresh_mode="full",
                        status="failed",
                        triggered_by=triggered_by,
                        error_message=combo_error[:1000],
                        completed_at=datetime.now(timezone.utc),
                    )
                    db.add(run)
                run_id_for_recovery = getattr(run, "id", run_id_for_recovery)
                stamp_named_query_refresh_failure(artifact, run, combo_error)
                await db.commit()
                scheduled_started_at = None
                await db.refresh(run)
                return run

            # Run row BEFORE anything that can fail with a credential error
            # (Bug-8822), so the except handler can always stamp it failed.
            if existing_run is not None:
                run = existing_run
                run.status = "running"
                run.refresh_mode = "full"
            else:
                run = NamedQueryRefreshRun(
                    id=uuid.uuid4(),
                    named_query_id=named_query.id,
                    refresh_mode="full",
                    status="running",
                    triggered_by=triggered_by,
                )
                if scheduled_started_at is not None:
                    run.started_at = scheduled_started_at
                db.add(run)

            run_id_for_recovery = run.id
            entry_status = await read_committed_named_query_status(
                db, artifact.id, lock_for_finalization=True,
            )
            own_status = NQ_STATUS_FRESH if entry_status == NQ_STATUS_FRESH else NQ_STATUS_INVALIDATING
            artifact.status = own_status
            source_update_epoch = await register_source_update_build(
                db, artifact, named_query.model_id, run.id, source_conn.id, None,
            )
            scheduled_started_at = None

            try:
                _target_build_binding = await capture_target_build_binding(
                    target, target_conn, tenant_session=db,
                )
                _source_build_binding = await capture_source_build_binding(
                    named_query.model_id, source_conn, tenant_session=db,
                )
                # Bug-9427: copy the exact resolved execution endpoints before
                # the first physical operation. The ORM identity may be
                # repointed in place under the same id while a build runs;
                # every target/source DDL, stream, count, storage probe and
                # manifest read must continue addressing the build-start
                # endpoint. Finalisation re-proves the captured bindings and
                # refuses publication when the live route changed.
                _build_target_conn = freeze_target_execution_connection(
                    target_conn, resolved_endpoint=_target_build_binding.resolved_endpoint,
                )
                _build_source_conn = freeze_source_execution_connection(source_conn)
            except Exception as _capture_err:
                failure_recovery_attempted = True
                recovered = await _recover_failed_refresh_state(
                    db,
                    named_query_id=named_query.id,
                    model_id=model_id_for_recovery,
                    run_id=run_id_for_recovery,
                    artifact_id=artifact_id_for_recovery,
                    reason=str(_capture_err),
                )
                if recovered is not None:
                    return recovered
                raise

            result_order: list[dict] = []
            try:
                target_schema, previous_table = _resolve_target_location(artifact, target)
                previous_location = None
                if recorded_named_query_build_binding(artifact) is not None:
                    previous_location = await resolve_named_query_physical_table(
                        artifact, named_query.model_id, db,
                    )
                    if previous_location is None:
                        raise ValueError(
                            "Named Query storage location could not be verified; "
                            "resolve the original table before rebuilding."
                        )
                elif artifact.last_refresh_at is not None:
                    logger.warning(
                        "Retaining previous Named Query table %s.%s: storage identity unproven",
                        target_schema, previous_table,
                    )
                target_table = new_artifact_table_name("nq", str(run.id))
                table_ref = _quoted_table_ref(target_schema, target_table)
                candidate = await refresh_table_cleanup_location(
                    db, _build_target_conn, target_connector, target, target_schema, target_table,
                    schema_override=artifact.target_schema,
                )
                for table_name in (
                    (candidate[3], f"{candidate[3]}__staging") if cross_db else (candidate[3],)
                ):
                    await schedule_table_physical_cleanup(
                        db, artifact_kind="named_query", artifact_id=named_query.id, model_id=named_query.model_id,
                        resolved=(*candidate[:3], table_name), requested_by=REFRESH_CANDIDATE,
                    )
                await db.commit()
                token = service_token
                proven_as_of = None
                requested_as_of = await read_source_clock(
                    connection=_build_source_conn,
                    connector=source_connector,
                    tenant_session=db,
                    purpose="named_query_refresh",
                )
                if requested_as_of is not None:
                    historical_sink: dict[str, Any] = {}
                    select_sql = await _get_rewritten_sql(
                        named_query.model_id, definition_sql, token,
                        historical_read_as_of=SourceMoment(requested_as_of),
                        historical_read_sink=historical_sink,
                    )
                    pinned_tables = historical_sink.get("tables")
                    if historical_sink.get("applied") and pinned_tables:
                        moment = await prove_historical_read_tables(
                            pinned_tables,
                            instant=requested_as_of,
                            connection=_build_source_conn,
                            connector=source_connector,
                            tenant_session=db,
                            purpose="named_query_refresh",
                        )
                        if moment != SourceMoment(requested_as_of):
                            # Unproven, or proven with other read times than compiled.
                            select_sql = await _get_rewritten_sql(
                                named_query.model_id, definition_sql, token,
                                historical_read_as_of=moment,
                                historical_read_sink=historical_sink,
                            )
                        if moment is not None and historical_sink["applied"]:
                            proven_as_of = moment.instant
                else:
                    select_sql = await _get_rewritten_sql(
                        named_query.model_id, definition_sql, token,
                    )
                source_tables = physical_source_tables(select_sql, source_connector)
                await register_source_update_build(
                    db, artifact, named_query.model_id, run.id, _build_source_conn.id, source_tables,
                    started_epoch=source_update_epoch,
                )
                if cross_db:
                    row_count, storage_bytes = await _refresh_cross_db(
                        model_id=named_query.model_id,
                        select_sql=select_sql,
                        target_conn=_build_target_conn,
                        source_conn=_build_source_conn,
                        target_schema=target_schema,
                        target_table=target_table,
                        db=db,
                    )
                elif supports(target_connector, "supports_create_or_replace"):
                    target_schema, row_count, storage_bytes = (
                        await _refresh_same_db_bigquery(
                            select_sql=select_sql,
                            artifact=artifact,
                            target_conn=_build_target_conn,
                            target=target,
                            target_schema=target_schema,
                            target_table=target_table,
                            db=db,
                            result_order=result_order,
                        )
                    )
                else:
                    row_count, storage_bytes = await _refresh_same_db(
                        select_sql=select_sql,
                        target_conn=_build_target_conn,
                        target_schema=target_schema,
                        target_table=target_table,
                        table_ref=table_ref,
                        db=db,
                        result_order=result_order,
                    )

                # ROW cap — reject, never truncate (spec §4.1/§10). The
                # per-NQ row_cap overrides the system named_query.max_rows.
                # The cap is DEPLOYED governance (read from the snapshot row),
                # not live ORM state.
                effective_row_cap: Optional[int] = None
                if _deployed_nq.row_cap is not None:
                    effective_row_cap = int(_deployed_nq.row_cap)
                else:
                    async with SystemSessionLocal() as sys_db:
                        max_rows = int(
                            await get_setting(
                                "named_query.max_rows",
                                system_session=sys_db,
                                tenant_session=db,
                                model_id=named_query.model_id,
                            )
                        )
                    if max_rows > 0:
                        effective_row_cap = max_rows
                if (
                    effective_row_cap is not None
                    and effective_row_cap > 0
                    and (row_count is None or row_count > effective_row_cap)
                ):
                    if row_count is None:
                        reason = (
                            f"Named Query materialised an unknown number of "
                            f"rows (row count unavailable); with a row cap of "
                            f"{effective_row_cap} the admission gate fails "
                            f"closed. The replacement was scheduled for cleanup."
                        )
                    else:
                        reason = (
                            f"Named Query materialised {row_count} rows, "
                            f"exceeding the row cap of {effective_row_cap}; "
                            f"the replacement was scheduled for cleanup. "
                            f"Narrow the definition or raise the cap. "
                            f"(ROW_CAP_EXCEEDED)"
                        )
                    raise NamedQueryMaxRowsExceededError(reason)

                # The target catalogue read can involve an external endpoint.
                # Build the manifest before taking the model-definition lock;
                # only assignment to the snapshot-owned artifact row happens
                # under that lock (Bug-9193).
                population_fingerprint = named_query_population_fingerprint(
                    model_id=named_query.model_id,
                    named_query_id=named_query.id,
                    deployed_version_id=_build_binding.version_id,
                    deploy_epoch=_build_binding.epoch,
                    definition_sql=definition_sql,
                )
                _manifest_payload = await _build_named_query_row_manifest(
                    artifact=artifact,
                    run_id=run.id,
                    target_conn=_build_target_conn,
                    target_schema=target_schema,
                    target_table=target_table,
                    target=target,
                    deployed_version_id=_build_binding.version_id,
                    result_order=result_order,
                    population_fingerprint=population_fingerprint,
                    tenant_session=db,
                    target_binding_dict=_target_build_binding.to_dict(),
                    source_binding_dict=_source_build_binding.to_dict(),
                )

                # Bug-9193: every run/artifact/model freshness write begins
                # only after the per-model definition lock is held. The lock is
                # deliberately acquired after the physical build and manifest
                # read, never held across slow source/target operations.
                await acquire_model_definition_lock(db, named_query.model_id)

                # Finalisation protocol (Bug-8807): MUST run before any
                # run/artifact mutation below, on committed truth under the
                # fixed-order control-plane locks. The model lock is acquired
                # first so the order is identical to model-definition writers;
                # no ABBA cycle can form with deploy/revert/delete.
                _finalization = await read_named_query_finalization_state(
                    db,
                    artifact_id=artifact.id,
                    target_binding=_target_build_binding,
                    source_binding=_source_build_binding,
                    connection_ids=(_build_target_conn.id, _build_source_conn.id),
                    target_id=artifact.target_id,
                    model_id=named_query.model_id,
                )
                refusal = resolve_named_query_serving_refusal(_finalization, own_status=own_status)
                if refusal is not None:
                    raise ValueError(refusal)
                pending_source_update = await assert_source_update_current(
                    db, NamedQueryArtifact, artifact.id, named_query.model_id, source_update_epoch, full=True,
                )
                if (
                    not named_query_population_manifest_matches(
                        manifest=_manifest_payload, active_refresh_run_id=run.id,
                        expected_fingerprint=population_fingerprint,
                    )
                    or (
                        named_query_order_is_required(definition_sql)
                        and not _manifest_payload.get("result_order")
                    )
                ):
                    raise ValueError("Named Query replacement lacks the required population or ordering proof.")

                artifact.model_id = named_query.model_id
                if await apply_build_binding(db, artifact, _build_binding):
                    raise ValueError("Model deployment changed during Named Query refresh; rebuild required.")

                now = datetime.now(timezone.utc)
                run.status = NQ_RUN_STATUS_COMPLETED
                run.completed_at = now
                run.rows_written = row_count
                run.bytes_processed = storage_bytes
                artifact.status = NQ_STATUS_FRESH
                artifact.failure_reason = None
                # The moment every source read of this full build was pinned
                # to, or None (the prior generation's proof is cleared).
                apply_proven_as_of_watermark(artifact, proven_as_of)
                artifact.target_schema = target_schema
                artifact.physical_table_name = target_table
                artifact.row_count = row_count
                artifact.last_refresh_at = now
                artifact.built_from_source_tables = source_tables
                artifact.built_from_source_connection_id = _build_source_conn.id
                artifact.publication_rebuild = False
                artifact.build_select_sql = select_sql
                artifact.row_manifest = _manifest_payload
                artifact.active_refresh_run_id = run.id
                if previous_location is not None:
                    await schedule_table_physical_cleanup(
                        db, artifact_kind="named_query", artifact_id=named_query.id, model_id=named_query.model_id,
                        resolved=previous_location, requested_by=REFRESH_SUPERSEDED,
                    )
                if pending_source_update:
                    await complete_source_update(db, artifact)
                else:
                    artifact.source_update_previous_manifest = None
                await bump_data_epoch(db, named_query.model_id)
                await db.commit()
            except Exception as exc:
                # Bug-9193: failure state is snapshot-owned too. Acquire the
                # model lock before dirtying the run/artifact rows, including
                # failures raised by finalisation or manifest preparation.
                failure_recovery_attempted = True
                recovered = await _recover_failed_refresh_state(
                    db,
                    named_query_id=named_query.id,
                    model_id=model_id_for_recovery,
                    run_id=run_id_for_recovery,
                    artifact_id=artifact_id_for_recovery,
                    reason=str(exc),
                )
                if recovered is None:
                    raise
                run = recovered
            await attempt_scheduled_physical_cleanup(db)
            await db.refresh(run)
            return run

    except NamedQueryRefreshInFlightError as exc:
        if existing_run is not None:
            # The caller-created queued run is model-owned state even when the
            # refresh lock rejects this attempt (Bug-9193).
            await acquire_model_definition_lock(db, model_id_for_recovery)
            existing_run.status = "failed"
            existing_run.error_message = str(exc)[:1000]
            existing_run.completed_at = datetime.now(timezone.utc)
            await db.commit()
            await db.refresh(existing_run)
            return existing_run
        raise
    except Exception as exc:
        # Metadata failures outside the physical-build block (definition
        # capture, the invalidating commit, or finalisation setup) can abort
        # the transaction before that block's handler runs. Use the same
        # clean-transaction recovery, but never recreate rows whose concurrent
        # delete already won.
        if (
            not failure_recovery_attempted
            and (
                (run_id_for_recovery is not None and artifact_id_for_recovery is not None)
                or scheduled_started_at is not None
            )
        ):
            recovered = await _recover_failed_refresh_state(
                db,
                named_query_id=named_query_id,
                model_id=model_id_for_recovery,
                run_id=run_id_for_recovery,
                artifact_id=artifact_id_for_recovery if run_id_for_recovery is not None else None,
                reason=str(exc),
                scheduled_started_at=scheduled_started_at,
            )
            if recovered is not None:
                return recovered
        raise


async def drop_named_query_storage(
    artifact: NamedQueryArtifact,
    db: AsyncSession,
    *,
    target_conn_override: Any = None,
    target_schema_override: str | None = None,
    target_table_override: str | None = None,
) -> None:
    """Drop the physical result table (eviction path, delete + row-cap).

    Mirrors ``drop_pocket_storage`` with the same fail-closed guards: never
    issue DROP TABLE against a target connection in a different project than
    the owning model, or against an endpoint that is not the recorded build
    location; missing connection/model is a best-effort no-op.
    """
    from shared.db.models import NamedQuery

    named_query = await db.get(NamedQuery, artifact.named_query_id)
    if named_query is None:
        return
    target = await load_scoped_record(db, DataTarget, artifact.target_id, model_id=named_query.model_id)
    if target is None:
        return
    if target_conn_override is not None:
        # Refresh callers pass the detached build-start endpoint (Bug-9427),
        # so a same-ID repoint cannot redirect an eviction to the replacement
        # connection. Delete/administrative callers omit it and use the
        # cleanup resolver, which proves the recorded build location.
        conn = target_conn_override
    else:
        resolved = await resolve_named_query_physical_table(
            artifact, named_query.model_id, db,
        )
        if resolved is None:
            return
        conn = resolved[0]

    connector = normalize_connection_type(conn.connection_type)
    if connector not in _NQ_TARGET_CONNECTORS:
        return
    conn = freeze_target_execution_connection(conn)
    target_schema, target_table = _resolve_target_location(artifact, target)
    if target_schema_override is not None:
        target_schema = target_schema_override
    if target_table_override is not None:
        target_table = target_table_override
    if connector == "bigquery":
        defaults = await resolve_aggregate_target_defaults(
            tenant_session=db, project_id=conn.project_id,
        )
        from shared.config.source_db import resolve_connection_bq_project

        tgt_ref = resolve_target_schema(
            "bigquery", target.config or {}, defaults,
            schema_override=artifact.target_schema,
            connection_bq_project=resolve_connection_bq_project(conn),
        )
        dotted = tgt_ref.qualified_table(target_table)
        table_ref = quote_table_ref("postgresql", dotted)
    else:
        table_ref = _quoted_table_ref(target_schema, target_table)
    await execute_source_ddl(
        conn, render_materialization_statement(
            f"DROP TABLE IF EXISTS {table_ref}", target_connector=connector,
        ), tenant_session=db,
    )
