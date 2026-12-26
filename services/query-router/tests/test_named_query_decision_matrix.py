"""NQ-5 decision-matrix guard — every materialised-vs-live decision cell of
``_handle_named_query_reference`` with KNOWN outcomes.

Bug-9019: the CLS-existence probe selected ``PersonaTagRestriction.id`` — a
column that does NOT exist on the composite-PK association table (its only
columns are ``persona_id`` and ``data_tag_id``) — so statement construction
raised ``AttributeError`` and the bare ``except Exception`` converted it to
``_cls_active = True`` for EVERY persona-scoped caller. The materialised fast
path — the performance deliverable of the Named Query feature — was therefore
DEAD for any persona caller: every such request silently diverted to live.
Fail-closed (results correct via the live fallback), so no leak or wrong
number, but the feature was non-functional.

The column fix (``.id`` -> ``.data_tag_id``, mirroring the two sibling probes
at routes.py:4033 and routes.py:1758) plus the narrowed handler
(``except SQLAlchemyError``) ACTIVATE a production path that had never
executed. This file pins every cell of the serve/live decision, including
cell 7 (persona, no restriction -> materialised), which failed on the
pre-fix code.

Test escape: the whole decision matrix was unguarded; the probe's statement-
construction failure was invisible because the masking handler converted it
into a plausible fail-closed constant, so no test could see that the
materialised path never ran for persona callers.
Guard: this file. Tier: T3 (activates a previously dead production path).

2026-10-14 owner rule: the persona's settings are no longer inspected. A
persona is served the stored result only when planning the definition under
it gives the build's plan (``_persona_leaves_named_query_unchanged``). The
cells that tested the settings probe itself (its database error and coding
error) were removed with the probe.
"""
from __future__ import annotations

import contextlib
import types
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from shared.tests.scoped_records import scoped_scalar
from types import SimpleNamespace
from result_fakes import ScalarResult
from fastapi import HTTPException

from shared.named_query import population_contract
from shared.named_query.population_contract import (
    named_query_population_fingerprint,
)
from shared.source_executor import QueryTimeoutError
from src.api import routes as _routes
from src.api.routes import ExecuteRequest, ExecuteResponse
from src.ir.logical_query import RouteDecision
from src.routing.named_query_resolver import NamedQueryDefinition
from src.security import CompiledPredicate, Principal
from label_ids import label_id

import src.api.query_execution as qr_query_execution
import src.api.query_observation as qr_query_observation
import src.api.query_parameters as qr_query_parameters
import src.api.query_success_log as qr_query_success_log
import src.api.query_trace as qr_query_trace

pytestmark = pytest.mark.unit

_MODEL_ID = uuid.uuid4()
_VERSION = uuid.uuid4()
_PROJECT_ID = uuid.uuid4()
_NQ_ID = uuid.uuid4()
_ARTIFACT_ID = uuid.uuid4()
_TARGET_ID = uuid.uuid4()
_PERSONA_ID = uuid.uuid4()
_TABLE_ID, _SOURCE_ID, _BRANCH_COLUMN_ID, _AMOUNT_COLUMN_ID, _BRANCH_DIMENSION_ID, _AMOUNT_MEASURE_ID = (
    uuid.UUID(int=n) for n in range(8001, 8007)
)

_PROJECTION_DEF = "SELECT * FROM acme"
_AGGREGATED_DEF = "SELECT branch_id, COUNT(*) AS n FROM acme GROUP BY 1"
_TABLE_REF = 'SELECT * FROM "public"."nq_acme_abc123"'
_PREDICATE = '"branch_id" = \'A\''


# ---------------------------------------------------------------------------
# Row fixtures (same duck-typed style as test_named_query_rls_compile_error.py)
# ---------------------------------------------------------------------------


def _definition(
    shape: str = "projection",
    definition_sql: str = _PROJECTION_DEF,
) -> NamedQueryDefinition:
    return NamedQueryDefinition(
        id=str(_NQ_ID),
        name="leads",
        definition_sql=definition_sql,
        output_columns=[{"name": "*", "type": "string"}],
        shape=shape,
    )


def _model_row() -> types.SimpleNamespace:
    return types.SimpleNamespace(
        id=_MODEL_ID,
        slug="acme",
        deployed_version_id=str(_VERSION),
        deploy_epoch=7,
        project_id=_PROJECT_ID,
    )


def _artifact_row(
    *,
    status: str = "fresh",
    built_for_version_id: object = str(_VERSION),
    built_for_epoch: int = 7,
    manifest: dict | None = None,
    definition_sql: str = _PROJECTION_DEF,
    stamp_fingerprint: bool = True,
) -> types.SimpleNamespace:
    """A fresh artifact bound to the deployed version, never overdue, carrying the
    canonical-population contract fingerprint for ``definition_sql`` (NQ-2/Bug-9161
    corrected Phase 1: manifest version + live-build binding + contract
    fingerprint over the EXPANDED deployed definition) so the serve-side
    population gate admits it.

    ``manifest``: only the RLS-projection cell (cell 8) needs the security-proof
    manifest fields; they are merged on top of the population fields here.
    ``stamp_fingerprint=False`` simulates a LEGACY (pre-contract) artifact whose
    manifest predates the population contract -> the serve gate must refuse it.
    """
    _manifest: dict = {
        "manifest_version": 2,
        "build_refresh_run_id": "run-1",
    }
    if stamp_fingerprint:
        _manifest["row_definition_fingerprint"] = (
            named_query_population_fingerprint(
                model_id=_MODEL_ID,
                named_query_id=_NQ_ID,
                deployed_version_id=built_for_version_id,
                deploy_epoch=built_for_epoch,
                definition_sql=_expanded_definition_sql(definition_sql),
            )
        )
    if manifest:
        _manifest.update(manifest)
    return types.SimpleNamespace(
        id=_ARTIFACT_ID,
        named_query_id=str(_NQ_ID),
        status=status,
        built_for_version_id=built_for_version_id,
        built_for_epoch=built_for_epoch,
        last_refresh_at=datetime.now(timezone.utc),
        row_manifest=_manifest,
        active_refresh_run_id="run-1",
        physical_table_name="nq_acme_abc123",
        target_schema="public",
        target_id=str(_TARGET_ID),
    )


def _expanded_definition_sql(definition_sql: str) -> str:
    """What the handler derives from the deployed snapshot for a definition.

    The matrix's star definition expands to the snapshot's exposed fields;
    every other shape passes through unchanged.
    """
    from shared.named_query.star_expansion import (
        expand_named_query_star_definition,
    )

    return expand_named_query_star_definition(
        definition_sql, _deployed_snapshot(),
    )


def _deployed_snapshot() -> dict:
    """The deployed snapshot the handler's expansion + fingerprint read.

    One exposed dimension (``branch_id``) and one exposed plain measure
    (``amount``), so the matrix's star definition expands to
    ``SELECT "branch_id", "amount" FROM acme``.
    """
    return {
        "named_queries": [
            {
                "id": str(_NQ_ID),
                "name": "leads",
                "definition_sql": _PROJECTION_DEF,
                "shape": "projection",
            },
        ],
        "dimensions": [
            {
                "id": label_id("d-branch"),
                "name": "branch_id",
                "source_column_id": label_id("c-branch"),
            },
        ],
        "measures": [
            {
                "id": label_id("m-amount"),
                "name": "amount",
                "measure_type": "standard",
                "variant_kind": None,
                "source_column_id": label_id("c-amount"),
                "default_agg": "sum",
                "format": "decimal_2dp",
            },
        ],
        "columns": [
            {
                "id": label_id("c-branch"),
                "model_table_id": label_id("t-1"),
                "column_name": "branch_id",
                "data_type": "text",
                "is_hidden": False,
            },
            {
                "id": label_id("c-amount"),
                "model_table_id": label_id("t-1"),
                "column_name": "amount",
                "data_type": "numeric",
                "is_hidden": False,
            },
        ],
        "tables": [
            {
                "id": label_id("t-1"),
                "physical_name": "demo.sales",
                "alias": "sales",
                "display_name": "Sales",
            },
        ],
    }


def _proof_manifest() -> dict:
    """The manifest the pocket §5.1 proof requires: build-bound, v2, with the
    security column materialised case-sensitively."""
    return {
        "build_refresh_run_id": "run-1",
        "manifest_version": 2,
        "columns": [{"logical_name": "branch_id"}],
    }


def _policy_row() -> types.SimpleNamespace:
    # No cron, disabled policy -> never overdue.
    return types.SimpleNamespace(cron_expression=None, is_enabled=False)


def _target_row() -> types.SimpleNamespace:
    return types.SimpleNamespace(id=_TARGET_ID, model_id=_MODEL_ID)


def _persona(
    *,
    default_filters: dict | None = None,
    included_measure_ids: list | None = None,
    included_dimension_ids: list | None = None,
    included_hierarchy_ids: list | None = None,
    bypass_row_security: bool = False,
) -> types.SimpleNamespace:
    return types.SimpleNamespace(
        id=_PERSONA_ID,
        bypass_row_security=bypass_row_security,
        default_filters=default_filters or {},
        included_measure_ids=included_measure_ids or [],
        included_dimension_ids=included_dimension_ids or [],
        included_hierarchy_ids=included_hierarchy_ids or [],
    )


def _principal() -> Principal:
    return Principal(
        user_identity="analyst@acme-demo.com",
        roles=frozenset({"analyst"}),
    )


def _compiled_rls() -> CompiledPredicate:
    return CompiledPredicate(
        sql_expression=_PREDICATE,
        active_rule_ids=("rule-1",),
        security_dimension_columns=("branch_id",),
        mapping_source_ids=(),
        compile_connector="postgresql",
    )


class _ScalarOne:
    """A fake ``db.execute`` result whose ``scalar_one_or_none`` returns ``row``.

    Bug-8924 antipattern honoured: this is NOT a fake ``_ScalarResult`` and its
    ``scalars()`` never returns ``self`` — it returns a separate result object
    (no ``scalars()`` at all here), so call-order dispatch stays honest.
    """

    def __init__(self, row: object) -> None:
        self._row = row

    def scalar_one_or_none(self) -> object:
        return self._row


class _ScalarsAll:
    """A fake ``db.execute`` result whose ``.scalars().all()`` returns rows
    (the restriction-id queries use ``.scalars().all()``)."""

    def __init__(self, rows: list[object]) -> None:
        self._rows = list(rows)

    def scalars(self) -> "_ScalarsAll":
        return ScalarResult(self._rows)

    def all(self) -> list[object]:
        return self._rows


class _ExecuteScript:
    """Deterministic call-order dispatcher for the handler's ``db.execute``.

    Each step is either a result object (returned as-is) or an exception
    instance (raised on that call). The handler's execute order is FIXED per
    decision branch (artifact select, policy select, observation Model
    select), so positional scripting is honest. Any call past the end of
    the script returns ``_ScalarOne(None)``.
    """

    def __init__(self, steps: list[object], *, latest_refresh_status: str | None = None) -> None:
        self._steps = list(steps)
        self.latest_refresh_status = latest_refresh_status
        self.calls: list[object] = []

    async def __call__(self, stmt: object) -> object:
        self.calls.append(stmt)
        if len(self.calls) > len(self._steps):
            return _ScalarOne(None)
        step = self._steps[len(self.calls) - 1]
        if isinstance(step, BaseException):
            raise step
        return step


def _make_db(script: _ExecuteScript) -> MagicMock:
    db = MagicMock()
    db.get = AsyncMock(
        side_effect=lambda cls, _id: {
            "Model": _model_row(),
            "DataTarget": _target_row(),
            "ModelVersion": types.SimpleNamespace(
                id=_VERSION,
                model_id=_MODEL_ID,
                snapshot_json=_deployed_snapshot(),
            ),
        }.get(cls.__name__)
    )
    db.execute = MagicMock(side_effect=script)  # plain MagicMock: the
    # handler awaits the returned coroutine; an AsyncMock would not await a
    # callable-INSTANCE side_effect.
    db.scalar = scoped_scalar(db, default=script.latest_refresh_status)
    db.commit = AsyncMock()
    db.rollback = AsyncMock()
    db.execute_script = script
    return db


def _live_response(rows: list[dict] | None = None) -> ExecuteResponse:
    rows = [{"branch_id": "A"}] if rows is None else rows
    return ExecuteResponse(
        rows=rows,
        columns=["branch_id"],
        route_type="source",
        reason="",
        aggregate_id=None,
        execution_ms=5,
        bytes_processed=100,
        rows_returned=len(rows),
    )


# ---------------------------------------------------------------------------
# Driver — drives the REAL ``_handle_named_query_reference`` once per cell.
# ---------------------------------------------------------------------------


async def _run(
    script: _ExecuteScript,
    *,
    persona: object | None = None,
    principal: Principal | None = None,
    nq: NamedQueryDefinition | None = None,
    compiled_rls: CompiledPredicate | None = None,
    proof_holds: bool | None = None,
    real_execute: bool = False,
    raw_query: str = "SELECT * FROM @leads",
    ref_name: str = "leads",
    named_query_aliases: dict[str, str] | None = None,
    rows: list[dict] | None = None,
    row_limit: int | None = None,
    via_execute: bool = False,
    real_explain: bool = False,
    exec_error: Exception | None = None,
    failure_mock: AsyncMock | None = None,
    requested_freshness: dict | None = None,
    persona_plan_same: bool = True,
    same_connection: bool = True,
    protocol: str = "jdbc",
    client_kind: str | None = None,
    named_query_withdrawn: bool = False,
    endpoint_error: Exception | None = None,
    source_caps: dict | None = None,
    connection_type: str = "postgresql",
    dialect: str | None = None,
) -> tuple[ExecuteResponse, _ExecuteScript, dict[str, AsyncMock]]:
    """Drive the REAL ``_handle_named_query_reference`` once per cell.

    ``real_execute=True`` (NQ2C-F1 cells): the live re-dispatch drives the REAL
    ``_handle_execute`` with the REAL persona gate and the REAL CLS check
    (``route_query`` runs for real) — only the execution/observation seams are
    stubbed. The mock of ``_handle_execute`` is what made the F1 regression
    invisible (the persona/CLS 403 on the expanded projection never fired), so
    these cells fail if the live body ever carries an unpermitted field again.

    ``via_execute=True`` (L2-F1 cells) enters through the REAL ``_handle_execute``
    instead of calling the reference handler directly, so the caller's
    ``row_limit`` passes through the REAL step-1.2 clamp that derives
    ``server_row_cap`` — the clamp is half of the leg-disagreement this guards,
    so a test that hand-computed the cap would not have caught it. Requires
    ``real_execute=True`` (the inner live re-dispatch must run its own clamp too).

    ``source_caps`` (``result.max_rows`` / ``result.max_source_bytes``) runs the
    REAL ``execute_on_connection`` and reads the paged rows under the REAL
    result budget, so a statement that returns more than the caps allow fails
    as it does in production. ``mocks["exec"]`` then receives ``(conn, sql)``.
    """
    if via_execute and not real_execute:
        raise AssertionError(
            "via_execute requires real_execute. With ``_handle_execute`` mocked "
            "the inner live re-dispatch never runs its own row-limit clamp, so "
            "the leg-agreement cells would pass vacuously."
        )
    db = _make_db(script)
    live_response = _live_response(rows)
    stored_rows = rows if rows is not None else [{"branch_id": "A"}]

    async def _read_stored(sql, *_args, **_kwargs):
        # Behaves as the database does: the statement's own OFFSET and LIMIT
        # decide which stored rows come back.
        import sqlglot
        from src.rewrite.dialects import _dialect_from_connection_type

        tree = sqlglot.parse_one(sql, read=_dialect_from_connection_type(connection_type))
        offset = int(tree.args["offset"].expression.this) if tree.args.get("offset") else 0
        limit = int(tree.args["limit"].expression.this) if tree.args.get("limit") else None
        page = stored_rows[offset:]
        return (page if limit is None else page[:limit]), 123, list(stored_rows[0])

    async def _read_bounded(_conn, sql, *, max_rows, max_bytes, **_kwargs):
        from shared.source_executor import _ResultBudget

        page, read_bytes, columns = await _read_stored(sql)
        budget = _ResultBudget(max_rows, max_bytes)
        for row in page:
            budget.add(row.values())
        return page, read_bytes, columns

    exec_mock = AsyncMock(side_effect=_read_stored if source_caps is None else _read_bounded)
    if exec_error is not None:
        exec_mock.side_effect = exec_error
    live_mock = AsyncMock(return_value=live_response)
    record_mock = AsyncMock()
    compile_rls_mock = AsyncMock(return_value=compiled_rls)
    # Stands in for planning the definition under the persona and under no
    # persona; the planning itself is proven against a real database in
    # integration/test_drill_through_persona_surface_real_postgres.py.
    plan_mock = AsyncMock(return_value=persona_plan_same)
    same_connection_mock = AsyncMock(
        side_effect=lambda artifact, _db: (
            same_connection and getattr(artifact, "model_id", None) == _MODEL_ID
        )
    )
    mocks = {
        "exec": exec_mock, "live": live_mock, "record": record_mock,
        "compile_rls": compile_rls_mock, "plan": plan_mock,
        "same_connection": same_connection_mock,
    }
    async def bound_plan(model_id, db, persona, sql, *, principal=None, star_expanded=False, admitted_query=None):
        policy = await compile_rls_mock(model_id, principal, db) if principal else None
        return types.SimpleNamespace(
            _named_query_preparation=types.SimpleNamespace(compiled_rls=policy),
        )

    patches: list[object] = [
        patch(
            'src.routing.named_query_resolver.load_named_query_availability',
            new=AsyncMock(return_value=(
                ({}, {'@leads': nq or _definition()}) if named_query_withdrawn
                else ({'@leads': nq or _definition()}, {})
            )),
        ),
        patch('src.security.compile_row_security', new=compile_rls_mock),
        patch('src.api.named_query_execution._persona_leaves_named_query_unchanged', new=plan_mock),
        patch(
            'src.routing.cross_connection_parity.same_connection_as_source',
            new=same_connection_mock,
        ),
        patch('shared.connection_scope.resolve_endpoint_connection', new=AsyncMock(
            return_value=types.SimpleNamespace(connection_type=connection_type), side_effect=endpoint_error,
        )),
        *(
            [patch('src.execution.dispatcher.execute_on_connection', new=exec_mock)]
            if source_caps is None else [
                patch('src.execution.dispatcher.execute_routed_query', new=exec_mock),
                patch('src.execution.dispatcher.system_snapshot_get', new=source_caps.__getitem__),
                patch('src.execution.dispatcher.statement_timeout_seconds', new=AsyncMock(return_value=30)),
            ]
        ),
        patch.object(qr_query_success_log, "record_query_success", new=record_mock),
        # The generation-guard names are imported INSIDE the handler
        # (``from src.routing.named_query_generation_guard import ...``), so
        # they must be patched at their source module, not on ``_routes``.
        patch(
            "src.routing.named_query_generation_guard.assert_named_query_route_admissible",
            new=AsyncMock(return_value=types.SimpleNamespace()),
        ),
        patch(
            "src.routing.named_query_generation_guard.assert_named_query_generation_unchanged",
            new=AsyncMock(),
        ),
        patch(
            "src.routing.named_query_generation_guard.read_named_query_generation",
            new=AsyncMock(return_value=types.SimpleNamespace()),
        ),
    ]
    if not real_explain:
        patches.append(patch('src.api.named_query_execution._explain_named_query_definition', new=bound_plan))
    if failure_mock is not None:
        patches.append(
            patch('src.api.query_failure_log._log_query_failure', new=failure_mock)
        )
    if real_execute:
        patches.extend(_real_execute_patches(mocks, rows=rows))
    else:
        patches.append(patch.object(qr_query_execution, "_handle_execute", new=live_mock))
    if proof_holds is not None:
        patches.append(
            patch('src.routing.named_query_resolver.projection_security_proof_holds', new=MagicMock(return_value=proof_holds))
        )
    body = ExecuteRequest(
        model_id=str(_MODEL_ID), raw_query=raw_query, row_limit=row_limit,
        protocol=protocol, dialect=dialect,
        client_kind=client_kind,
        requested_freshness=requested_freshness,
    )
    logical_query = types.SimpleNamespace(limit=None)
    _identity = principal.user_identity if principal else "anon@acme-demo.com"
    # Captured BEFORE the patches go up: the live re-dispatch resolves
    # ``_handle_execute`` through the module global, so entering through the
    # saved reference keeps the outer call real while the inner one obeys
    # whatever ``real_execute`` installed.
    _real_handle_execute = _routes._handle_execute
    with contextlib.ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        if via_execute:
            response = await _real_handle_execute(
                body, db, _identity,
                principal=principal,
                persona=persona,
                tenant_id="acme-demo",
                named_query_aliases=named_query_aliases,
            )
        else:
            response = await _routes._handle_named_query_reference(
                db, body, logical_query,
                ref_name=ref_name,
                persona=persona,
                principal=principal,
                user_identity=_identity,
                tenant_id="acme-demo",
                named_query_aliases=named_query_aliases,
            )
    return response, script, mocks


def _real_execute_patches(
    mocks: dict[str, AsyncMock],
    rows: list[dict] | None = None,
) -> list[object]:
    """Seams for driving the REAL ``_handle_execute`` on the live re-dispatch.

    The REAL binder binds the narrowed projection against the deployed shape
    (``_load_model`` / ``resolve_deployed_shape`` patched — the same seams the
    physical repro in test_nq2_bug9161_star_expansion.py drives), the REAL
    ``enforce_persona_gate`` and the REAL ``route_query`` (including the REAL
    ``_apply_column_security``) run, and only execution/observation/logging
    are stubbed. ``mocks["live_body"]`` captures the body that reached the
    helper, and ``mocks["decision"]`` the routed decision.

    The observation stub HONOURS ``bound.logical_query.limit`` — the row cap the
    clamp pushed into the compiled SQL — because a source that ignored the
    pushed-down LIMIT would hide exactly the row-window defect the L2-F1 cells
    exist to catch.
    """
    from src.semantic.snapshot_resolver import DeployedShape

    snap = _deployed_snapshot()

    def _row(cls, row: dict):
        from shared.deploy_resolver_core import coerce_snapshot_column

        columns = cls.__table__.columns
        return cls(**{k: coerce_snapshot_column(v, columns[k]) for k, v in row.items() if k in columns})

    from shared.db.models import Dimension, Measure

    dims = [_row(Dimension, d) for d in snap["dimensions"]]
    measures = [_row(Measure, m) for m in snap["measures"]]
    shape = DeployedShape(
        measures=measures,
        dimensions=dims,
        hidden_column_ids=set(),
        physical_columns_all={"branch_id", "amount"},
        physical_columns_visible={"branch_id", "amount"},
        hierarchy_rows=[],
        physical_column_ids={},
        dimensions_by_id={str(d.id): d for d in dims},
        columns_by_id={str(c["id"]): dict(c) for c in snap["columns"]},
        tables_by_id={str(t["id"]): dict(t) for t in snap["tables"]},
        data_source_rows=snap.get("data_sources", []),
        join_rows=[],
        user_defined_attribute_rows=[],
        qualified_column_ids={},
        table_name_ids={},
    )
    model = types.SimpleNamespace(
        id=_MODEL_ID, slug="acme", display_name="acme",
        deployed_version_id=str(_VERSION), deploy_epoch=7, project_id=_PROJECT_ID,
    )

    async def _shape_loader(*a, **k):
        return shape

    captured: dict = {}

    # Bug-9893 added keyword-only persona/principal/identity arguments to
    # ``_bind_query_parameters`` (the named-list serve-time gate needs the
    # caller's row-security context). Absorb them: this stub only records
    # the SQL that reached the binder.
    async def _capture_body(body, db, persona_id, **_kwargs):
        captured["raw_query"] = body.raw_query

    _population: list[dict] = list(rows) if rows else [{"v": 1}]

    async def _fake_observation(*, bound, decision, db, user_identity,
                                tenant_id, persona, client_kind, **_kwargs):
        # Bug-9899: what the gates actually left in the projection. The live
        # body now carries the FULL expansion (the build's own definition) and
        # the persona/CLS gates narrow it, so the narrowing must be asserted on
        # what is SERVED rather than on the SQL text that went in.
        captured["served_fields"] = sorted(
            [d.name for d in bound.resolved_dimensions]
            + [m.name for m in bound.resolved_measures]
        )
        captured["star_expanded"] = bool(
            getattr(bound.logical_query, "star_expanded", False)
        )
        # Keep the real response contract in this observer seam: production
        # success requires the receipt writer to attach both IDs to a
        # RouteDecision before the response is built.  A bare namespace here
        # would exercise an impossible post-success state and hide regressions
        # in the receipt boundary.
        routed_decision = RouteDecision(
            route_type="source",
            reason="force_route=source set on request; aggregate + pocket matchers bypassed",
            rewritten_query="SELECT 1",
            target_dialect="postgres",
            security_rules_applied=[],
            receipt_id="test-receipt-id",
            step_id="test-step-id",
        )
        _limit = getattr(bound.logical_query, "limit", None)
        _served = (
            _population[:_limit] if _limit is not None else list(_population)
        )
        return (
            _served, 0, list(_population[0].keys()), None, 5, routed_decision,
        )

    from src.api.routes import PipelineTrace

    _routes._cache.clear()
    mocks["live_body"] = captured
    return [
        patch.object(qr_query_parameters, "_bind_query_parameters", new=AsyncMock(
            side_effect=_capture_body,
        )),
        patch(
            "src.semantic.binder._load_model",
            new=AsyncMock(return_value=model),
        ),
        patch(
            "src.semantic.binder.resolve_deployed_shape",
            new=AsyncMock(side_effect=_shape_loader),
        ),
        patch('src.api.field_compatibility._evaluate_bound_field_compatibility', new=AsyncMock(return_value=None)),
        patch.object(
            qr_query_observation, "execute_with_observation",
            new=AsyncMock(side_effect=_fake_observation),
        ),
        patch.object(
            qr_query_trace, "_build_trace",
            new=AsyncMock(return_value=PipelineTrace()),
        ),
    ]


def _assert_live_real(
    response: ExecuteResponse,
    mocks: dict[str, AsyncMock],
    skip_reason: str,
    expected_raw_query: str,
    expected_served_fields: list[str] | None = None,
) -> None:
    """The live assertion: the physical table is never read, the REAL
    ``_handle_execute`` ran (REAL persona gate + REAL CLS check) and did NOT
    403, and the SERVED projection is the persona/CLS-narrowed one.

    Bug-9899 moved WHERE the narrowing happens. ``expected_raw_query`` is now
    the FULL expanded definition — byte-identical to what the refresh build
    compiles, which is the point: the live body no longer differs from the
    build's. ``expected_served_fields`` is what the gates left, and that is
    where the narrowing is proven.
    """
    mocks["exec"].assert_not_awaited()
    assert response.route_type == "source"
    assert response.reason.startswith(
        f"Named Query @leads served live ({skip_reason})"
    )
    assert mocks["live_body"]["raw_query"] == expected_raw_query
    if expected_served_fields is not None:
        assert mocks["live_body"]["served_fields"] == expected_served_fields
        # The projection was expanded by the server, so both gates must have
        # been in NARROW mode -- a deny would have raised 403 above.
        assert mocks["live_body"]["star_expanded"] is True


def _assert_live(
    response: ExecuteResponse,
    mocks: dict[str, AsyncMock],
    skip_reason: str,
) -> None:
    """The LIVE branch: definition re-dispatched through the ONE central live
    helper as a FRESH canonical ExecuteRequest (expanded deployed definition,
    no forced route: it is routed as any gateway query), protocol="jdbc", dialect="postgres",
    include_hidden=False, no session vars / caption dimensions — Bug-9173/F6),
    and the physical table never read."""
    mocks["live"].assert_awaited_once()
    mocks["exec"].assert_not_awaited()
    mocks["record"].assert_not_awaited()
    assert response.route_type == "source"
    assert response.reason == f"Named Query @leads served live ({skip_reason})"
    _live_body = mocks["live"].await_args.args[0]
    assert isinstance(_live_body, ExecuteRequest)
    assert _live_body.force_route is None
    assert _live_body.protocol == "jdbc"
    assert _live_body.dialect == "postgres"
    assert _live_body.include_hidden is False
    assert _live_body.session_vars is None
    assert _live_body.caption_dimensions is None
    assert _live_body.model_id == str(_MODEL_ID)


def _assert_materialised(
    response: ExecuteResponse,
    mocks: dict[str, AsyncMock],
    *,
    sql_fragment: str,
    predicate: str | None = None,
) -> str:
    """The MATERIALISED branch: physical table read through the executor."""
    mocks["exec"].assert_awaited_once()
    mocks["live"].assert_not_awaited()
    mocks["record"].assert_awaited_once()
    assert response.route_type == "named_query"
    assert response.reason == "Named Query @leads served materialised (status=fresh)"
    # The physical materialised leg is a real target read.  The receipt
    # producer must retain that target identity instead of recording a
    # source-less successful answer.
    assert mocks["record"].await_args.kwargs["chosen_source"].id == _TARGET_ID
    sql: str = mocks["exec"].await_args.args[0]
    assert sql_fragment in sql
    if predicate is not None:
        assert predicate in sql, "compiled RLS predicate must be injected"
    else:
        assert _PREDICATE not in sql
    assert response.routed_sql == sql
    return sql


# ---------------------------------------------------------------------------
# The matrix. Call order in every script: artifact, policy, [CLS probe],
# [observation Model on the materialised branch].
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("scenario", "changes", "freshness", "materialised"),
    [
        ("current", {}, None, True),
        ("freshness", {"last_refresh_at": datetime(2020, 1, 1, tzinfo=timezone.utc)},
         {"mode": "MAX_AGE", "max_age_seconds": 60}, False),
        ("disabled", {"status": "disabled"}, None, False),
        ("physical_loss", {"physical_table_name": None}, None, False),
        ("deploy_change", {"built_for_version_id": str(uuid.uuid4())}, None, False),
        ("data_epoch_change", {"built_for_epoch": 6}, None, False),
        ("refresh_failure", {"status": "failed"}, None, False),
    ],
)
async def test_lane16_7_named_query_conformance(
    scenario, changes, freshness, materialised,
) -> None:
    """The Named Query result either serves safely or re-dispatches live."""
    artifact = _artifact_row()
    for name, value in changes.items():
        setattr(artifact, name, value)
    response, _, mocks = await _run(
        _ExecuteScript([
            _ScalarOne(artifact), _ScalarOne(_policy_row()),
            _ScalarOne(_model_row()),
        ]),
        requested_freshness=freshness,
    )
    if materialised:
        _assert_materialised(response, mocks, sql_fragment=_TABLE_REF)
    else:
        mocks["exec"].assert_not_awaited()
        assert response.route_type == "source", scenario


@pytest.mark.parametrize("policy", ["persona_plan", "rls"])
async def test_lane16_7_named_query_security_conformance(policy: str) -> None:
    """A restrictive caller cannot read an unproven shared result."""
    if policy == "persona_plan":
        script = _ExecuteScript([
            _ScalarOne(_artifact_row()), _ScalarOne(_policy_row()),
        ])
        kwargs = {"persona": _persona(), "persona_plan_same": False}
    elif policy == "rls":
        script = _ExecuteScript([
            _ScalarOne(_artifact_row(definition_sql=_AGGREGATED_DEF)),
            _ScalarOne(_policy_row()),
        ])
        kwargs = {
            "principal": _principal(), "compiled_rls": _compiled_rls(),
            "nq": _definition(shape="aggregated", definition_sql=_AGGREGATED_DEF),
        }
    response, _, mocks = await _run(script, **kwargs)
    mocks["exec"].assert_not_awaited()
    assert response.route_type == "source", policy


@pytest.mark.parametrize("quoted", [False, True])
async def test_persona_suffix_does_not_resolve_an_unknown_named_query(quoted):
    """Bug-16444. Persona selection does not change the Named Query name."""
    persona = _persona()
    persona.slug = "business"
    name = '"@leads_business"' if quoted else '@leads_business'
    with pytest.raises(HTTPException, match="Unknown Named Query reference"):
        await _run(
            _ExecuteScript([]), persona=persona,
            raw_query=f"SELECT * FROM {name}", ref_name="leads_business",
        )


async def test_generated_named_query_alias_is_refused_with_a_legacy_gateway_mapping():
    """Bug-16444. An explicit protocol mapping cannot replace a published name."""
    with pytest.raises(HTTPException, match="Unknown Named Query reference"):
        await _run(
            _ExecuteScript([]), raw_query='SELECT * FROM "project__@leads_business_2"',
            ref_name="project__@leads_business_2",
            named_query_aliases={"project__@leads_business_2": "@leads"},
        )


async def test_cell_1a_no_artifact_serves_live() -> None:
    response, _, mocks = await _run(
        _ExecuteScript([_ScalarOne(None), _ScalarOne(_policy_row())]),
    )
    _assert_live(response, mocks, "no_artifact")


async def test_cell_1b_artifact_not_fresh_serves_live() -> None:
    """Bug-9166: a present-but-unfresh artifact reports ``artifact_not_fresh``.

    This cell used to assert ``no_artifact`` — the same label cell 1a gets when
    there is no artifact ROW AT ALL — because ``_skip_reason`` was initialised
    to ``no_artifact`` and only the ``status == "fresh"`` branch ever
    re-laboured it. The two states are operationally different: one means the
    Named Query has never been materialised, the other means a build is in
    flight or has failed, and an operator watching a first refresh was told the
    first when the second was true. Routing is unchanged (live either way).
    """
    response, _, mocks = await _run(
        _ExecuteScript(
            [_ScalarOne(_artifact_row(status="building")),
             _ScalarOne(_policy_row())],
        ),
    )
    _assert_live(response, mocks, "artifact_not_fresh")


async def test_cell_2_version_gate_failure_serves_live() -> None:
    # The artifact was built for a DIFFERENT model version than the deployed
    # pointer: the rows would not be byte-identical to a re-run of the
    # definition, so the gate fails closed to live.
    response, _, mocks = await _run(
        _ExecuteScript(
            [
                _ScalarOne(
                    _artifact_row(built_for_version_id=str(uuid.uuid4()))
                ),
                _ScalarOne(_policy_row()),
            ],
        ),
    )
    _assert_live(response, mocks, "version_gate")


async def test_named_query_serves_after_missed_refresh_and_reports_age() -> None:
    artifact = _artifact_row()
    artifact.last_refresh_at -= timedelta(days=7)
    policy = types.SimpleNamespace(is_enabled=True, cron_expression="0 * * * *")
    response, _, mocks = await _run(
        _ExecuteScript([_ScalarOne(artifact), _ScalarOne(policy), _ScalarOne(_model_row())]),
    )
    assert response.route_type == "named_query"
    assert response.freshness.is_stale is True
    assert response.freshness.last_refreshed_at == artifact.last_refresh_at
    mocks["live"].assert_not_called()


@pytest.mark.parametrize(
    ("run_status", "failure_reason", "failed"),
    [("failed", None, True), ("completed", "older failure", False), ("running", "older failure", None)],
)
async def test_named_query_reports_latest_refresh_run(run_status, failure_reason, failed):
    """Bug-13731."""
    artifact = _artifact_row()
    artifact.last_refresh_at -= timedelta(days=60)
    artifact.failure_reason = failure_reason
    response, _, _ = await _run(
        _ExecuteScript(
            [_ScalarOne(artifact), _ScalarOne(_policy_row()), _ScalarOne(_model_row())],
            latest_refresh_status=run_status,
        ),
    )
    assert response.route_type == "named_query"
    assert response.freshness.last_refreshed_at == artifact.last_refresh_at
    assert response.freshness.latest_refresh_failed is failed


async def test_cell_4_rls_active_aggregated_shape_serves_live() -> None:
    # A pre-aggregated table cannot be row-filtered after the fact without
    # wrong numbers — live fallback re-aggregates under the consumer's filter.
    response, _, mocks = await _run(
        _ExecuteScript(
            [
                _ScalarOne(_artifact_row(definition_sql=_AGGREGATED_DEF)),
                _ScalarOne(_policy_row()),
            ],
        ),
        principal=_principal(),
        compiled_rls=_compiled_rls(),
        nq=_definition(shape="aggregated", definition_sql=_AGGREGATED_DEF),
    )
    _assert_live(response, mocks, "rls_aggregated_live")


async def test_cell_5_cls_restriction_present_serves_live() -> None:
    """The R1-critical cell, through the REAL gates: a persona WITH a tag
    restriction plans the definition differently from the build, so it is
    served LIVE, where its own column security narrows the answer. The
    REAL ``_handle_execute`` — REAL persona gate, whose scoped model the REAL
    ``_apply_column_security`` forms before binding — must NOT 403, and
    what it SERVES must have the restricted ``branch_id`` removed. The column
    check runs once, before binding; routing does not repeat it
    (constitution 1.3a).

    Bug-9899: the live body is now the FULL expanded projection (identical to
    what the refresh build compiles) and the CLS gate does the narrowing,
    because the dispatch marks the projection ``star_expanded``. Before that,
    the handler pre-narrowed the body from its OWN copy of the CLS star
    narrowing — one gate implemented twice. The narrowing is asserted on the
    served fields, which is where it has to hold either way. The physical
    materialised table is never read."""
    script = _ExecuteScript(
        [
            _ScalarOne(_artifact_row()),
            _ScalarOne(_policy_row()),
            # The persona-surface bind runs the CLS owner before binding names.
            _ScalarsAll([label_id("c-branch")]),
            # Dialect resolution: no touched-table rows -> no source ->
            # postgres fallback.
            _ScalarsAll([]),
            _ScalarOne(None),
        ],
    )
    response, executed, mocks = await _run(
        script, persona=_persona(), real_execute=True, persona_plan_same=False,
    )
    assert sum("persona_tag_restrictions" in str(call) for call in executed.calls) == 1
    _assert_live_real(
        response, mocks, "persona_changes_query_live",
        expected_raw_query='SELECT "branch_id", "amount" FROM acme',
        expected_served_fields=["amount"],
    )


async def test_cell_6_persona_default_filters_serve_live() -> None:
    response, _, mocks = await _run(
        _ExecuteScript(
            [
                _ScalarOne(_artifact_row()),
                _ScalarOne(_policy_row()),
            ],
        ),
        persona=_persona(default_filters={"branch": "NYC"}),
        persona_plan_same=False,
    )
    _assert_live(response, mocks, "persona_changes_query_live")


@pytest.mark.parametrize("refresh_failed,reused", [(False, False), (True, False), (False, True)])
async def test_cell_7_persona_no_restriction_serves_materialised(refresh_failed, reused) -> None:
    """THE Bug-9019 cell: a persona whose binding plans the definition as the
    build did, no RLS, fresh artifact, matching version -> MATERIALISED.
    The persona decision is asked of planning, once, and nothing reads the
    persona's settings."""
    if reused:
        artifact = _artifact_row(built_for_version_id=str(uuid.uuid4()), built_for_epoch=6)
        artifact.reuse_version_id = _VERSION
        artifact.reuse_epoch = 7
    else:
        artifact = _artifact_row()
    script = _ExecuteScript(
        [
            _ScalarOne(artifact),
            _ScalarOne(_policy_row()),
            _ScalarOne(_model_row()),
        ],
        latest_refresh_status="failed" if refresh_failed else "completed",
    )
    response, executed, mocks = await _run(script, persona=_persona())
    assert len(executed.calls) == 3
    mocks["plan"].assert_awaited_once()
    _assert_materialised(response, mocks, sql_fragment=_TABLE_REF)
    assert response.freshness.latest_refresh_failed is refresh_failed


@pytest.mark.parametrize("tagged", [False, True])
async def test_mcp_named_query_materialised_rows_follow_bound_lineage_and_tag_gate(tagged):
    rows = [{"branch_id": "A", "amount": 10}]
    response, _, mocks = await _run(
        _ExecuteScript([
            _ScalarOne(_artifact_row()), _ScalarOne(_policy_row()),
            _ScalarOne(_model_row()), _ScalarsAll([]),
        ]),
        persona=_persona(), real_execute=True, protocol="mcp", rows=rows,
    )
    _assert_materialised(response, mocks, sql_fragment=_TABLE_REF)
    expected = [
        {"model_id": str(_MODEL_ID), "column_id": str(column_id)}
        for column_id in sorted((label_id("c-branch"), label_id("c-amount")))
    ]
    assert response.bound_source_columns == expected

    known = MagicMock()
    known.all.return_value = [
        (_MODEL_ID, label_id("c-branch")),
        (_MODEL_ID, label_id("c-amount")),
    ]
    gate_db = AsyncMock()
    gate_db.execute.return_value = known
    from src.api.routes import _mcp_disclosure_result

    with patch("shared.semantic.ai_disclosure.tagged_column_ids", new=AsyncMock(
        return_value={label_id("c-amount")} if tagged else set(),
    )):
        disclosed = await _mcp_disclosure_result(response, gate_db)
    assert disclosed.ai_disclosure == ("withheld" if tagged else "allowed")
    assert disclosed.rows == ([] if tagged else rows)


@pytest.mark.parametrize("materialized", [True, False])
@pytest.mark.parametrize(("connector", "native_type", "resolved_type", "values"), [
    ("sqlserver", "timestamp", "bytea", ["0x0000000000000001", "0x0000000000000002"]),
    ("sqlserver", "datetime2(7)", "datetime2(7)", ["2026-01-01T00:00:00", "2026-02-01T00:00:00"]),
    ("postgresql", "timestamp", "timestamp", ["2026-01-01T00:00:00", "2026-02-01T00:00:00"]),
])
async def test_named_query_chart_metadata_follows_the_governed_definition(
    materialized, connector, native_type, resolved_type, values, monkeypatch,
):
    snapshot = _deployed_snapshot()
    snapshot["columns"][0]["data_type"] = native_type
    source_id = label_id("chart-source")
    connection_id = label_id("chart-connection")
    snapshot["tables"][0]["source_id"] = source_id
    snapshot["data_sources"] = [{
        "id": source_id, "source_type": "jdbc", "project_connection_id": connection_id,
    }]
    monkeypatch.setitem(globals(), "_deployed_snapshot", lambda: snapshot)
    definition = "SELECT branch_id AS branch, COUNT(*) AS n FROM acme GROUP BY 1"
    steps = [
        _ScalarOne(_artifact_row(definition_sql=definition, stamp_fingerprint=materialized)),
        _ScalarOne(_policy_row()),
    ]
    if materialized:
        steps.append(_ScalarOne(_model_row()))
    else:
        steps.append(_ScalarOne(None))

    class ChartMetadataScript(_ExecuteScript):
        async def __call__(self, stmt):
            columns = list(getattr(stmt, "selected_columns", {}).keys())
            if columns == ["id", "connection_type"]:
                return _ScalarsAll([(connection_id, connector)])
            if columns in (["model_column_id"], ["named_query_id"]):
                return _ScalarsAll([])
            return await super().__call__(stmt)

    rows = [{"branch": values[0], "n": 8}, {"branch": values[1], "n": 5}]
    response, _, _ = await _run(
        ChartMetadataScript(steps),
        nq=_definition(shape="aggregated", definition_sql=definition),
        raw_query="SELECT * FROM @leads LIMIT 1 OFFSET 1",
        real_execute=True,
        persona=_persona(),
        client_kind="agent",
        rows=rows,
    )
    assert response.route_type == ("named_query" if materialized else "source")
    assert response.rows == [{"branch": values[1], "n": 5}]
    wire = response.model_dump(mode="json")
    assert wire["column_roles"] == {"branch": "dimension", "n": "measure"}
    assert wire["column_types"] == {"branch": resolved_type}


@pytest.mark.parametrize("projection", [
    "direct", "truncated_date", "extracted_month", "derived", "derived_with_cast",
    "derived_star", "ordered_derived_star",
])
async def test_named_query_preserves_governed_result_metadata_across_routes(projection, monkeypatch):
    snapshot = _deployed_snapshot()
    snapshot["columns"][0]["data_type"] = "date"
    monkeypatch.setitem(globals(), "_deployed_snapshot", lambda: snapshot)
    monkeypatch.setattr("src.semantic.binder._load_aggregate_inventory", AsyncMock(return_value=((), ())))
    direct = {
        "direct": ("branch_id", "date", ("2026-01-01", "2026-02-01")),
        "truncated_date": ("DATE_TRUNC('month', branch_id)", "timestamp", ("2026-01-01", "2026-02-01")),
        "extracted_month": ("EXTRACT(MONTH FROM branch_id)", "numeric", (1, 2)),
    }
    periods = ("2026-01-01", "2026-02-01")
    expected_type = None if projection == "derived_with_cast" else "date"
    if projection in direct:
        expression, expected_type, periods = direct[projection]
        definition = (
            f"SELECT {expression} AS period, COUNT(*) AS n, SUM(amount) AS total "
            "FROM acme GROUP BY 1"
        )
    elif projection in ("derived_star", "ordered_derived_star"):
        definition = (
            "SELECT * FROM (SELECT branch_id AS period, COUNT(*) AS n, "
            "SUM(amount) AS total FROM acme GROUP BY 1) AS q"
        )
        if projection == "ordered_derived_star":
            definition += " ORDER BY q.total DESC"
    else:
        period_column = "month_start" if projection == "derived" else "branch_id"
        period_input = "branch_id" if projection == "derived" else "CAST(branch_id AS TEXT)"
        definition = (
            f"SELECT q.{period_column} AS period, q.n, q.subtotal AS total FROM ("
            f"SELECT {period_input} AS {period_column}, COUNT(*) AS n, SUM(amount) AS subtotal "
            "FROM acme GROUP BY 1"
            ") AS q"
        )
    rows = [
        {"period": periods[0], "n": 8, "total": 1.125},
        {"period": periods[1], "n": 5, "total": 0.875},
    ]
    persona = _persona()
    nq = _definition(shape="aggregated", definition_sql=definition)

    async def execute(artifact, steps):
        response, _, _ = await _run(
            _ExecuteScript([_ScalarOne(artifact), _ScalarOne(_policy_row()), *steps]),
            nq=nq,
            raw_query="SELECT * FROM @leads LIMIT 1 OFFSET 1",
            real_execute=True,
            via_execute=True,
            persona=persona,
            client_kind="agent",
            rows=rows,
        )
        return response

    def live_steps():
        return [_ScalarsAll([]), _ScalarsAll([]), _ScalarOne(None)]

    live = await execute(None, live_steps())
    warm_steps = live_steps() if projection == "ordered_derived_star" else [
        _ScalarOne(_model_row()), _ScalarsAll([]),
    ]
    warm = await execute(_artifact_row(definition_sql=definition), warm_steps)
    assert live.route_type == "source"
    if projection == "ordered_derived_star":
        assert warm.route_type == "source"
        assert "definition_order_unproven" in warm.reason
    else:
        assert warm.route_type == "named_query"
    assert warm.rows == live.rows == [{"period": periods[1], "n": 5, "total": 0.875}]
    # The unordered identity wrapper is flattened to the bound inner projection.
    expected_roles = (
        {"period": "dimension", "n": "measure", "total": "measure"}
        if projection in direct or projection == "derived_star" else {}
    )
    assert warm.column_roles == live.column_roles == expected_roles
    live_outputs = live.model_dump(mode="json")["output_measures"]
    assert live_outputs == {
        "total": {
            "measure_id": str(label_id("m-amount")),
            "measure_name": "amount",
            "format": "decimal_2dp",
        },
    }
    assert warm.model_dump(mode="json")["output_measures"] == live_outputs
    assert warm.column_types == live.column_types == (
        {"period": expected_type} if expected_type else {}
    )


async def test_materialised_read_keeps_the_internal_storage_port_default(monkeypatch):
    """Bug-11826: Named Queries carry the same target context as their builds."""
    from shared import source_executor
    from shared.config import source_db

    script = _ExecuteScript([
        _ScalarOne(_artifact_row()), _ScalarOne(_policy_row()), _ScalarOne(_model_row()),
    ])
    response, _, mocks = await _run(script, persona=_persona())
    _assert_materialised(response, mocks, sql_fragment=_TABLE_REF)
    execution_conn = mocks["exec"].await_args.args[1]
    monkeypatch.setattr(source_db, "get_setting", AsyncMock(return_value=5432))
    assert await source_executor._resolve_source_db_endpoint_scoped(
        {}, {"host": "storage", "database": "artifacts"}, connection=execution_conn,
    ) == ("storage", 5432, "artifacts")


@pytest.mark.asyncio
@pytest.mark.parametrize("raw_query, row_limit, bound", [
    ("SELECT * FROM @leads LIMIT 1", None, "LIMIT 1"),
    ("SELECT * FROM @leads LIMIT 2 OFFSET 3", None, "LIMIT 2 OFFSET 3"),  # the page itself, in the statement
    ("SELECT * FROM @leads LIMIT 1 OFFSET 500", None, "LIMIT 1 OFFSET 500"),  # a deep page reads one row
    ("SELECT * FROM @leads", None, None),                         # nothing to bound
])
async def test_materialised_serving_reads_only_the_rows_the_page_needs(raw_query, row_limit, bound) -> None:
    """A small page of a large stored result must not read the whole result:
    the read is bounded as the live leg's is, and the window still applies."""
    script = _ExecuteScript(
        [_ScalarOne(_artifact_row()), _ScalarOne(_policy_row()), _ScalarOne(_model_row())],
    )
    response, _executed, mocks = await _run(script, raw_query=raw_query, row_limit=row_limit)
    executed_sql = _assert_materialised(response, mocks, sql_fragment=_TABLE_REF)
    if bound is None:
        assert "LIMIT" not in executed_sql.upper()
    else:
        assert executed_sql.upper().rstrip().endswith(bound), executed_sql


async def test_ordered_named_query_without_build_evidence_serves_live():
    definition = (
        'SELECT branch_id, amount AS "Revenue" FROM acme '
        'ORDER BY "Revenue" DESC NULLS LAST, branch_id ASC'
    )
    artifact = _artifact_row(definition_sql=definition)
    script = _ExecuteScript([
        _ScalarOne(artifact), _ScalarOne(_policy_row()), _ScalarOne(_model_row()),
    ])
    response, _, mocks = await _run(
        script, nq=_definition("aggregated", definition),
        raw_query="SELECT * FROM @leads LIMIT 2 OFFSET 1",
    )
    _assert_live(response, mocks, skip_reason="definition_order_unproven")

@pytest.mark.parametrize("stored_collation", ["__database_default__", "und:ci", None])
async def test_bigquery_stored_order_requires_equal_column_collations(monkeypatch, stored_collation):
    from shared.named_query.result_order import projected_result_order, stored_result_order
    from shared import source_introspection

    compiled = (
        'SELECT name AS label FROM (SELECT name FROM `project.source.customers`) q '
        'ORDER BY label'
    )
    manifest = {
        "columns": [{"physical_column": "label", "output_type": "STRING"}],
        "result_order": projected_result_order(compiled, dialect="bigquery"),
    }

    async def discover(_connection, *, schema, table, tenant_session):
        return {
            ("project.source", "customers"): {"name": "__database_default__"},
            ("target", "result"): {"label": stored_collation},
        }[schema, table]

    monkeypatch.setattr(source_introspection, "discover_column_collations", discover)
    ordering = await stored_result_order(
        manifest, connection=SimpleNamespace(connection_type="bigquery"),
        schema="target", table="result", tenant_session=None,
    )
    assert (ordering is not None) == (stored_collation == "__database_default__")


@pytest.mark.asyncio
async def test_bug9172_sol_r1_f1_materialised_timeout_is_one_attributed_failure() -> None:
    """B9172-SOL-R1-F1-B: a physical NQ timeout is logged once with its id.

    Materialised execution has no ordinary ``execute_with_observation``
    wrapper, so the handler must own this failure boundary and preserve the
    timeout status rather than letting the outer request wrapper create an
    un-attributed duplicate.
    """
    failure_mock = AsyncMock()
    script = _ExecuteScript(
        [
            _ScalarOne(_artifact_row()),
            _ScalarOne(_policy_row()),
        ],
    )
    with pytest.raises(HTTPException) as exc_info:
        await _run(
            script,
            exec_error=QueryTimeoutError("timed out"),
            failure_mock=failure_mock,
        )
    assert exc_info.value.status_code == 408
    assert getattr(exc_info.value, "_tessallite_failure_logged", False) is True
    failure_mock.assert_awaited_once()
    kwargs = failure_mock.await_args.kwargs
    assert kwargs["named_query_id"] == _NQ_ID
    assert kwargs["named_query_fallback_reason"] is None
    assert failure_mock.await_args.args[6] == "timeout"


async def test_cell_8a_rls_projection_proof_holds_serves_materialised_with_predicate() -> None:
    """RLS active + projection shape + the pocket §5.1 proof holds -> the
    physical table serves WITH the compiled predicate injected per scan."""
    response, _, mocks = await _run(
        _ExecuteScript(
            [
                _ScalarOne(_artifact_row(manifest=_proof_manifest())),
                _ScalarOne(_policy_row()),
                _ScalarOne(_model_row()),
            ],
        ),
        principal=_principal(),
        compiled_rls=_compiled_rls(),
        nq=_definition(shape="projection", definition_sql=_PROJECTION_DEF),
    )
    _assert_materialised(
        response, mocks, sql_fragment=_TABLE_REF, predicate=_PREDICATE,
    )
    mocks["same_connection"].assert_awaited_once()


async def test_rls_projection_on_another_connection_uses_governed_live_path() -> None:
    response, _, mocks = await _run(
        _ExecuteScript([
            _ScalarOne(_artifact_row(manifest=_proof_manifest())),
            _ScalarOne(_policy_row()),
            _ScalarOne(_model_row()),
        ]),
        principal=_principal(), compiled_rls=_compiled_rls(),
        nq=_definition(shape="projection", definition_sql=_PROJECTION_DEF),
        same_connection=False,
    )
    _assert_live(response, mocks, "rls_cross_connection_live")


async def test_cell_8c_bypass_row_security_serves_materialised_without_predicate() -> None:
    """Bug-9168, cell one of two: an AUTHORISED row-security bypass.

    ``bypass_row_security`` forces ``_rls_active`` False even though the rules
    compile, so the artifact serves with NO predicate injected. That is the
    intended Phase 8.C.1 X2 behaviour and it is also the single cell where a
    materialised read is served to a principal whose rules compiled -- exactly
    the branch an unnoticed edit could invert into a silent RLS bypass for
    NON-bypass personas. No cell drove it until now.

    Test escape: the matrix pinned every other persona shape but never
    ``bypass_row_security=True``. Guard: this cell. Tier: T3.
    """
    response, _, mocks = await _run(
        _ExecuteScript(
            [
                _ScalarOne(_artifact_row(manifest=_proof_manifest())),
                _ScalarOne(_policy_row()),
                _ScalarOne(_model_row()),
            ],
        ),
        persona=_persona(bypass_row_security=True),
        principal=_principal(),
        compiled_rls=_compiled_rls(),
        nq=_definition(shape="projection", definition_sql=_PROJECTION_DEF),
    )
    # ``predicate=None`` asserts the compiled predicate is ABSENT from the SQL.
    _assert_materialised(response, mocks, sql_fragment=_TABLE_REF, predicate=None)


async def test_cell_8d_persona_without_principal_skips_rls_and_serves_materialised() -> None:
    """Bug-9168, cell two of two: a persona present with NO principal.

    Row security is compiled from the PRINCIPAL, so ``principal is None`` skips
    the compile entirely and ``_rls_active`` stays False. The artifact then
    serves with no predicate. Documented and intentional -- a caller with no
    principal has no row-security subject to filter on -- but until now no cell
    proved the compile is skipped rather than silently failing open on a
    principal that *should* have been resolved.

    Test escape: as above. Guard: this cell. Tier: T3.
    """
    response, executed, mocks = await _run(
        _ExecuteScript(
            [
                _ScalarOne(_artifact_row(manifest=_proof_manifest())),
                _ScalarOne(_policy_row()),
                _ScalarOne(_model_row()),
            ],
        ),
        persona=_persona(),
        principal=None,
        compiled_rls=_compiled_rls(),
        nq=_definition(shape="projection", definition_sql=_PROJECTION_DEF),
    )
    mocks["compile_rls"].assert_not_awaited()
    _assert_materialised(response, mocks, sql_fragment=_TABLE_REF, predicate=None)


async def test_r001_cell_8a_materialised_served_when_owners_populated() -> None:
    """R-001 regression at the Named-Query materialised site (routes.py:4873) —
    the SAME single-materialised-scan exposure as the pocket/aggregate sites.

    Under production config ``compile_row_security`` populates
    ``security_column_owners`` with the security column's real SOURCE owner. The
    NQ physical result table (``nq_acme_abc123``, a single ``SELECT *`` scan) is
    never that source owner, so the owner-not-scanned fail-closed guard
    (F-007-05/Bug-8896) would reject the query with a 403. A single materialised
    scan makes a bare ``WHERE <col> = ...`` unambiguous, so the materialised
    table MUST serve WITH the predicate injected, not 403."""
    import dataclasses

    compiled = dataclasses.replace(
        _compiled_rls(),
        security_column_owners=(("branch_id", "source_leads"),),
    )
    response, _, mocks = await _run(
        _ExecuteScript(
            [
                _ScalarOne(_artifact_row(manifest=_proof_manifest())),
                _ScalarOne(_policy_row()),
                _ScalarOne(_model_row()),
            ],
        ),
        principal=_principal(),
        compiled_rls=compiled,
        nq=_definition(shape="projection", definition_sql=_PROJECTION_DEF),
    )
    _assert_materialised(
        response, mocks, sql_fragment=_TABLE_REF, predicate=_PREDICATE,
    )


async def test_cell_8b_rls_projection_proof_fails_serves_live() -> None:
    """Anything unproven -> live fallback (the proof is the gate: a security
    column missing from the manifest must never serve materialised)."""
    response, _, mocks = await _run(
        _ExecuteScript(
            [_ScalarOne(_artifact_row()), _ScalarOne(_policy_row())],
        ),
        principal=_principal(),
        compiled_rls=_compiled_rls(),
        nq=_definition(shape="projection", definition_sql=_PROJECTION_DEF),
        proof_holds=False,
    )
    _assert_live(response, mocks, "security")


@pytest.mark.parametrize(
    ("allow_list_field", "expected_served"),
    [
        # included_measure_ids only: the measure is outside the allow-list and
        # the star branch narrows it away; the exposed dim stays.
        ("included_measure_ids", ["branch_id"]),
        # included_dimension_ids allowing the snapshot's dim: the dim stays,
        # and so does the measure. A Named Query runs over the model as the
        # calling persona sees it; this persona has no measure list, so the
        # measure binds over its surface and is a column of the listing.
        # (Bug-11025, owner decision: this cell used to expect ["branch_id"],
        # because the dimension list judged the measure's row-level column.)
        ("included_dimension_ids", ["amount", "branch_id"]),
        # included_hierarchy_ids only: the matrix snapshot's dim carries no
        # hierarchy (a hierarchy-less dim is kept, exactly like enforce_persona),
        # so nothing is narrowed — the cell still proves the REAL gate does not
        # 403 a hierarchy allow-list principal.
        ("included_hierarchy_ids", ["amount", "branch_id"]),
    ],
)
async def test_cell_11_persona_allow_list_that_changes_the_plan_serves_live(
    allow_list_field: str, expected_served: list[str],
) -> None:
    """NQ1R1-F1 / Bug-9167 guard, through the REAL gates: a persona whose
    include list changes how the definition plans is never served from the
    shared stored result; the live branch applies the persona gate. The REAL
    ``_handle_execute`` (REAL ``enforce_persona_gate``) must NOT 403, and what
    it SERVES is the persona-narrowed projection.

    Bug-9899: the live body is the FULL expanded definition and the gate does
    the narrowing (the dispatch marks it ``star_expanded``), instead of the
    handler pre-trimming the body from a second copy of the same rules. Red
    before the allow-list term is added to the live-forcing branch; the reason
    label is diagnostics — the physical-table non-read is the security
    contract."""
    steps: list[object] = [
        _ScalarOne(_artifact_row()), _ScalarOne(_policy_row()),
    ]
    if allow_list_field == "included_dimension_ids":
        # enforce_persona_gate resolves excluded hierarchy-level attrs when the
        # dimension allow-list is populated.
        steps.append(_ScalarsAll([]))
    steps += [
        _ScalarsAll([]),   # real route_query CLS probe: no tag restrictions
        _ScalarsAll([]),   # dialect: no touched-table rows
        _ScalarOne(None),  # dialect: no DataSource -> postgres fallback
    ]
    script = _ExecuteScript(steps)
    _allow_value: object = [str(uuid.uuid4())]
    if allow_list_field == "included_dimension_ids":
        _allow_value = [label_id("d-branch")]  # the snapshot's exposed dimension id
    response, _, mocks = await _run(
        script,
        persona=_persona(**{allow_list_field: _allow_value}),
        real_execute=True,
        persona_plan_same=False,
    )
    mocks["exec"].assert_not_awaited()
    assert response.route_type == "source"
    assert "served live" in response.reason
    _assert_live_real(
        response, mocks, "persona_changes_query_live",
        expected_raw_query='SELECT "branch_id", "amount" FROM acme',
        expected_served_fields=expected_served,
    )


@pytest.mark.parametrize("protocol", ["jdbc", "mcp"])
async def test_cell_11e_allow_list_narrowing_to_nothing_reproduces_the_cls_403(protocol) -> None:
    """Empty-narrowed case: persona allow-lists that exclude EVERY exposed
    field (the dimension list names nothing on the model, the measure list
    too) must refuse with ``OBJECT_NOT_AVAILABLE`` / "No columns are
    available" — never hand the pipeline an empty projection that falls back
    to a raw star scan of the source.

    Bug-9899 moved the refusal into ``enforce_persona`` (M-2 parity with the
    column-level-security gate's own star-fully-restricted guard), where the
    narrowing now lives, so it holds for a literal ``SELECT *`` as well as for
    a Named Query's server-expanded one. The REAL gates must run for this cell
    to observe it."""
    script = _ExecuteScript([
        _ScalarOne(_artifact_row()), _ScalarOne(_policy_row()),
        _ScalarsAll([]),   # dimension allow-list -> excluded level attrs
        _ScalarsAll([]),   # measure allow-list -> excluded measure backing
    ])
    with pytest.raises(HTTPException) as exc_info:
        await _run(
            script,
            persona=_persona(
                included_dimension_ids=[str(uuid.uuid4())],
                included_measure_ids=[str(uuid.uuid4())],
            ),
            real_execute=True,
            persona_plan_same=False,
            protocol=protocol,
        )
    assert exc_info.value.status_code == 403
    assert exc_info.value.detail["error_code"] == "OBJECT_NOT_AVAILABLE"
    assert "No columns are available" in exc_info.value.detail["message"]


async def test_cell_11d_allow_list_preempts_rls_projection_proof() -> None:
    """NQ1R2-O1: ordering guard. Same state as cell 8a (RLS active, projection
    shape, pocket 5.1 proof HOLDS -> normally materialised WITH the injected
    predicate) but the persona's allow-list changes the plan. The persona branch
    (routes.py persona_changes_query_live) must sit ABOVE the projection branch: a
    row predicate does not narrow COLUMNS, so serving here would return the shared
    cache's full column set to a persona forbidden to read it. Cell 11 drives no
    RLS and so cannot observe a reordering below the projection branch."""
    script = _ExecuteScript([
        _ScalarOne(_artifact_row(manifest=_proof_manifest())),
        _ScalarOne(_policy_row()),
        _ScalarOne(_model_row()),
    ])
    response, _, mocks = await _run(
        script,
        principal=_principal(),
        compiled_rls=_compiled_rls(),
        nq=_definition(shape="projection", definition_sql=_PROJECTION_DEF),
        persona=_persona(included_measure_ids=[str(uuid.uuid4())]),
        persona_plan_same=False,
    )
    _assert_live(response, mocks, "persona_changes_query_live")


async def test_cell_11f_allow_list_that_leaves_the_plan_unchanged_serves_materialised() -> None:
    """The owner's rule (2026-10-14): the stored result is an accelerator the
    matcher may use for any persona whose binding leaves the query as built. A
    field list that does not touch the definition's fields no longer forces the
    source, as it did when the persona's settings were inspected."""
    response, _, mocks = await _run(
        _ExecuteScript([
            _ScalarOne(_artifact_row()), _ScalarOne(_policy_row()),
            _ScalarOne(_model_row()),
        ]),
        persona=_persona(included_measure_ids=[str(uuid.uuid4())]),
    )
    mocks["plan"].assert_awaited_once()
    _assert_materialised(response, mocks, sql_fragment=_TABLE_REF)


async def test_cell_fp_mismatch_legacy_artifact_serves_live() -> None:
    """NQ-2/Bug-9161 population-contract gate: a fresh, version-current artifact
    whose manifest carries NO canonical-population fingerprint -- a LEGACY
    pre-contract artifact, or one built by a superseded compiler -- must be
    refused and fall back to live, no unsafe grandfathering. State is otherwise
    would-be materialised (no persona, no RLS/CLS/filters/allow-list); only the
    missing fingerprint diverts it to live."""
    script = _ExecuteScript(
        [_ScalarOne(_artifact_row(stamp_fingerprint=False)),
         _ScalarOne(_policy_row())],
    )
    response, _, mocks = await _run(script)
    mocks["exec"].assert_not_awaited()
    _assert_live(response, mocks, "population_contract_mismatch")


async def test_cell_fp_wrong_fingerprint_serves_live() -> None:
    """A manifest whose fingerprint does not match the fingerprint derived from
    the deployed snapshot (definition edited, hidden flag flipped, different
    build pointer) is refused -> live, never the stale population."""
    wrong = named_query_population_fingerprint(
        model_id=_MODEL_ID,
        named_query_id=_NQ_ID,
        deployed_version_id=_VERSION,
        deploy_epoch=7,
        definition_sql="SELECT something_else FROM acme",
    )
    script = _ExecuteScript(
        [_ScalarOne(_artifact_row(
            manifest={"row_definition_fingerprint": wrong},
        )), _ScalarOne(_policy_row())],
    )
    response, _, mocks = await _run(script)
    mocks["exec"].assert_not_awaited()
    _assert_live(response, mocks, "population_contract_mismatch")


async def test_named_query_uses_live_rows_until_rebuilt_under_current_function_semantics(monkeypatch):
    definition = "SELECT LOG(CAST(amount AS INTEGER)) AS rounded_log FROM acme"
    nq = _definition(definition_sql=definition)
    with monkeypatch.context() as previous:
        previous.setattr(
            population_contract, "FUNCTION_SEMANTICS_VERSION",
            population_contract.FUNCTION_SEMANTICS_VERSION - 1,
        )
        stale = _artifact_row(definition_sql=definition)

    response, _, mocks = await _run(
        _ExecuteScript([_ScalarOne(stale), _ScalarOne(_policy_row())]), nq=nq,
    )
    _assert_live(response, mocks, "population_contract_mismatch")

    rebuilt = _artifact_row(definition_sql=definition)
    response, _, mocks = await _run(
        _ExecuteScript([_ScalarOne(rebuilt), _ScalarOne(_policy_row()), _ScalarOne(_model_row())]),
        nq=nq,
    )
    _assert_materialised(response, mocks, sql_fragment=_TABLE_REF)


async def test_live_body_is_the_expanded_deployed_definition() -> None:
    """The live dispatch compiles the EXPANDED deployed definition (star ->
    explicit exposed-field projection), NOT the raw star — the projection that
    makes the canonical source compile join the model's declared relations
    instead of collapsing to the anchor table (the star-collapse gotcha)."""
    script = _ExecuteScript(
        [_ScalarOne(_artifact_row(stamp_fingerprint=False)),
         _ScalarOne(_policy_row())],
    )
    _, _, mocks = await _run(script)
    _live_body = mocks["live"].await_args.args[0]
    assert _live_body.raw_query == _expanded_definition_sql(_PROJECTION_DEF)
    assert "*" not in _live_body.raw_query.replace("acme", "")


# ---------------------------------------------------------------------------
# Bug-9398 — a trailing LIMIT/OFFSET is HONOURED on both legs
# ---------------------------------------------------------------------------
#
# The shape recogniser now accepts ``SELECT * FROM @nq LIMIT n [OFFSET m]``
# because that is what every JDBC IDE sends. Accepting it is only half the
# work: a window that is recognised but not APPLIED returns the wrong number of
# rows — and an OFFSET recognised but not applied returns the wrong ROWS, which
# is strictly worse than the refusal it replaced. Both legs are asserted,
# because they truncate in different places.

_WINDOW_ROWS = [
    {"branch_id": "A"}, {"branch_id": "B"}, {"branch_id": "C"},
    {"branch_id": "D"}, {"branch_id": "E"},
]


async def test_bug_9398_materialised_leg_honours_a_trailing_limit() -> None:
    """The physical table returns 5 rows; the reference asked for 2."""
    script = _ExecuteScript(
        [_ScalarOne(_artifact_row()), _ScalarOne(_policy_row()),
         _ScalarOne(_model_row())],
    )
    response, _, mocks = await _run(
        script,
        raw_query="SELECT * FROM @leads LIMIT 2",
        rows=list(_WINDOW_ROWS),
    )
    mocks["exec"].assert_awaited_once()
    assert response.route_type == "named_query"
    assert response.rows == [{"branch_id": "A"}, {"branch_id": "B"}]
    assert response.rows_returned == 2
    # The reference's own LIMIT is the caller's explicit intent, not a server
    # cap, so it must NOT raise the truncation marker a BI client renders as
    # "your result was cut short by the server".
    assert response.truncated is False


async def test_bug_9398_materialised_leg_honours_offset_before_limit() -> None:
    """OFFSET is applied FIRST. Applying it after the limit would return rows
    1-2 where the caller asked for 3-4 — the wrong rows, silently."""
    script = _ExecuteScript(
        [_ScalarOne(_artifact_row()), _ScalarOne(_policy_row()),
         _ScalarOne(_model_row())],
    )
    response, _, mocks = await _run(
        script,
        raw_query="SELECT * FROM @leads LIMIT 2 OFFSET 2",
        rows=list(_WINDOW_ROWS),
    )
    mocks["exec"].assert_awaited_once()
    assert response.rows == [{"branch_id": "C"}, {"branch_id": "D"}]


async def test_bug_9398_live_leg_honours_the_window_without_moving_population() -> None:
    """The live leg truncates the RETURNED ROWS and leaves the dispatched
    definition alone.

    This is the load-bearing half. The canonical population is a function of
    the DEPLOYED DEFINITION alone (Bug-9173/NQ2R1-F6) — folding the reference's
    window into ``_live_body`` would make a windowed reference and an unwindowed
    one compile DIFFERENT populations, so the live and materialised legs would
    stop agreeing about which rows exist.
    """
    script = _ExecuteScript(
        [_ScalarOne(_artifact_row(stamp_fingerprint=False)),
         _ScalarOne(_policy_row())],
    )
    response, _, mocks = await _run(
        script,
        raw_query="SELECT * FROM @leads LIMIT 2 OFFSET 1",
        rows=list(_WINDOW_ROWS),
    )
    assert response.route_type == "source"
    assert response.rows == [{"branch_id": "B"}, {"branch_id": "C"}]
    assert response.rows_returned == 2
    _live_body = mocks["live"].await_args.args[0]
    assert _live_body.raw_query == _expanded_definition_sql(_PROJECTION_DEF)
    assert "LIMIT" not in _live_body.raw_query.upper()
    assert "OFFSET" not in _live_body.raw_query.upper()


async def test_bug_9398_a_quoted_reference_still_serves() -> None:
    """``SELECT * FROM @"leads"`` — what a BI IDE emits when it quotes
    identifiers — must reach the same served result as the bare spelling."""
    script = _ExecuteScript(
        [_ScalarOne(_artifact_row()), _ScalarOne(_policy_row()),
         _ScalarOne(_model_row())],
    )
    response, _, mocks = await _run(
        script,
        raw_query='SELECT * FROM @"leads"',
        rows=list(_WINDOW_ROWS),
    )
    mocks["exec"].assert_awaited_once()
    assert response.route_type == "named_query"
    assert response.rows == _WINDOW_ROWS


async def test_bug_9398_an_unwindowed_reference_returns_every_row() -> None:
    """No caller window leaves this population intact under the server cap.

    A smaller server cap still truncates an unwindowed reference, as the
    server-truncation control below proves for both serving paths.
    """
    script = _ExecuteScript(
        [_ScalarOne(_artifact_row()), _ScalarOne(_policy_row()),
         _ScalarOne(_model_row())],
    )
    response, _, _ = await _run(script, rows=list(_WINDOW_ROWS))
    assert response.rows == _WINDOW_ROWS


_NUMBERED_ROWS = [{"branch_id": str(n)} for n in range(1, 102)]


@pytest.mark.parametrize("connection_type,rows,caps,raw_query,expected", [
    # The page fits the row cap although the whole table does not.
    ("postgresql", _NUMBERED_ROWS, {"result.max_rows": 100, "result.max_source_bytes": 10**6},
     "SELECT * FROM @leads OFFSET 99", _NUMBERED_ROWS[99:]),
    # BigQuery accepts OFFSET only after LIMIT.
    ("bigquery", _NUMBERED_ROWS, {"result.max_rows": 100, "result.max_source_bytes": 10**6},
     "SELECT * FROM @leads OFFSET 99", _NUMBERED_ROWS[99:]),
    # The skipped rows alone exceed the byte cap; the page does not.
    ("postgresql", [{"branch_id": "x" * 1000}] * 99 + _NUMBERED_ROWS[99:],
     {"result.max_rows": 1000, "result.max_source_bytes": 500},
     "SELECT * FROM @leads OFFSET 99", _NUMBERED_ROWS[99:]),
    # More rows remain after the offset than the row cap allows.
    ("postgresql", _NUMBERED_ROWS + _NUMBERED_ROWS, {"result.max_rows": 100, "result.max_source_bytes": 10**6},
     "SELECT * FROM @leads OFFSET 1", 413),
])
async def test_materialised_offset_without_a_limit_pages_under_the_result_caps(
    connection_type, rows, caps, raw_query, expected,
) -> None:
    """The database skips the offset rows, so only the requested page counts
    against the result caps, and a page larger than the row cap is still
    refused rather than cut short."""
    script = _ExecuteScript(
        [_ScalarOne(_artifact_row()), _ScalarOne(_policy_row()),
         _ScalarOne(_model_row())],
    )
    run = _run(
        script, raw_query=raw_query, rows=list(rows), source_caps=caps,
        connection_type=connection_type, failure_mock=AsyncMock(),
    )
    if expected == 413:
        with pytest.raises(HTTPException) as exc:
            await run
        assert exc.value.status_code == 413
        return
    response, _, mocks = await run
    executed_sql = mocks["exec"].await_args.args[1]
    assert f"LIMIT {caps['result.max_rows'] + 1} OFFSET 99" in executed_sql
    assert response.route_type == "named_query"
    assert response.rows == expected
    assert response.truncated is False


@pytest.mark.parametrize("version_row", [
    None,
    SimpleNamespace(
        id=_VERSION, model_id=_MODEL_ID,
        snapshot_json={**_deployed_snapshot(), "named_queries": {"leads": _PROJECTION_DEF}},
    ),
])
async def test_an_unusable_deployed_snapshot_leaves_an_implicit_match_to_the_ordinary_path(
    version_row,
) -> None:
    """An implicit acceleration candidate on a deployment whose Named Query
    snapshot is unusable is not served; the ordinary query path answers."""
    from src.routing.named_query_resolver import invalidate_named_query_cache

    invalidate_named_query_cache()
    db = MagicMock()
    db.get = AsyncMock(side_effect=lambda cls, _id: {
        "Model": _model_row(), "ModelVersion": version_row,
    }.get(cls.__name__))
    db.scalar = scoped_scalar(db)
    body = ExecuteRequest(model_id=str(_MODEL_ID), raw_query="SELECT * FROM acme")
    assert await _routes._handle_named_query_reference(
        db, body, SimpleNamespace(limit=None), ref_name="@leads", implicit_match=True,
    ) is None


async def test_bug_9398_an_unsupported_shape_is_still_refused() -> None:
    """Widening the recogniser must not widen it past LIMIT/OFFSET. An
    ORDER BY reference stays a 400 unsupported-shape refusal — silently
    dropping the sort would reorder the caller's result."""
    script = _ExecuteScript(
        [_ScalarOne(_artifact_row()), _ScalarOne(_policy_row())],
    )
    with pytest.raises(HTTPException) as exc:
        await _run(script, raw_query="SELECT * FROM @leads ORDER BY 1")
    assert exc.value.status_code == 400
    assert "v1 accepts only" in str(exc.value.detail)


# ---------------------------------------------------------------------------
# L2-F1 — the two legs must compose the row window and the server cap in the
# SAME order.
#
# The materialised leg windows THEN caps. The LIVE leg used to hand the
# caller's ``row_limit`` straight to the inner ``_handle_execute``, which caps
# FIRST — so the window was applied to already-capped rows and an OFFSET past
# the cap silently returned fewer rows, or none. The MCP server sets
# ``row_limit`` on EVERY request, so a client paging a Named Query with
# offset+limit got a different answer depending only on whether a refresh had
# landed: correct while materialised, short or empty while live.
#
# These cells enter through the REAL ``_handle_execute`` so the caller's
# ``row_limit`` passes the REAL clamp, and the live leg's inner dispatch runs
# its own REAL clamp against a source stub that honours the pushed-down LIMIT.
# They assert KNOWN ROWS, not counts: a count assertion passes on an
# implementation that returns the wrong rows.


def _materialised_script() -> _ExecuteScript:
    return _ExecuteScript(
        [_ScalarOne(_artifact_row()), _ScalarOne(_policy_row()),
         _ScalarOne(_model_row())],
    )


def _live_script() -> _ExecuteScript:
    """Artifact present but pre-contract -> ``population_contract_mismatch``
    -> live, then the inner real dispatch's CLS + dialect probes."""
    return _ExecuteScript(
        [
            _ScalarOne(_artifact_row(stamp_fingerprint=False)),
            _ScalarOne(_policy_row()),
            _ScalarsAll([]),   # real route_query CLS probe: no restrictions
            _ScalarsAll([]),   # dialect: no touched-table rows
            _ScalarOne(None),  # dialect: no DataSource -> postgres fallback
        ],
    )


async def test_l2_f1_both_legs_agree_on_the_window_under_a_caller_row_cap() -> None:
    """THE leg-agreement cell. Same Named Query, same 5-row population, same
    caller ``row_limit=3``, same ``LIMIT 2 OFFSET 3`` — the two legs must return
    the SAME rows and the SAME truncation marker.

    Pre-fix: materialised -> [D, E] truncated=False; live -> [] truncated=True.
    """
    materialised, _, m_mocks = await _run(
        _materialised_script(),
        raw_query="SELECT * FROM @leads LIMIT 2 OFFSET 3",
        rows=list(_WINDOW_ROWS),
        row_limit=3,
        real_execute=True,
        via_execute=True,
    )
    live, _, l_mocks = await _run(
        _live_script(),
        raw_query="SELECT * FROM @leads LIMIT 2 OFFSET 3",
        rows=list(_WINDOW_ROWS),
        row_limit=3,
        real_execute=True,
        via_execute=True,
    )
    # Both legs really were the legs they claim to be.
    m_mocks["exec"].assert_awaited_once()
    l_mocks["exec"].assert_not_awaited()
    assert materialised.route_type == "named_query"
    assert live.route_type == "source"

    assert materialised.rows == [{"branch_id": "D"}, {"branch_id": "E"}]
    assert live.rows == [{"branch_id": "D"}, {"branch_id": "E"}]
    assert live.rows == materialised.rows
    # The reference's own window bounded the answer, so neither leg may claim
    # the SERVER cut the result short — a BI client renders that differently.
    assert materialised.truncated is False
    assert live.truncated is False
    assert live.rows_returned == materialised.rows_returned == 2


@pytest.mark.parametrize(
    ("dialect", "raw_query"),
    [
        (None, 'SELECT * FROM @"leads" LIMIT 2'),
        ("bigquery", "SELECT * FROM @`leads` LIMIT 2"),
        ("spark", "SELECT * FROM @`leads` LIMIT 2"),
    ],
)
async def test_reference_in_the_request_dialect_reaches_the_deployed_named_query(dialect, raw_query) -> None:
    """Bug-14078, Bug-17681: execution reads the outer reference in the request's dialect,
    so each dialect's quoted spelling serves the same stored rows."""
    response, _, mocks = await _run(
        _materialised_script(),
        raw_query=raw_query,
        dialect=dialect,
        rows=list(_WINDOW_ROWS),
        real_execute=True,
        via_execute=True,
    )
    mocks["exec"].assert_awaited_once()
    assert response.route_type == "named_query"
    assert response.rows == [{"branch_id": "A"}, {"branch_id": "B"}]


async def test_l2_f1_a_window_wider_than_the_cap_truncates_the_same_on_both_legs() -> None:
    """``LIMIT 4`` under a caller cap of 3 — the shape every JDBC IDE produces
    against an MCP client that caps every request.

    Here the cap DOES bind (the caller's own LIMIT is the larger of the two), so
    both legs must serve the first three rows AND raise the truncation marker.
    A fix that simply stopped reporting ``truncated`` would pass the cell above
    and fail this one.
    """
    materialised, _, _ = await _run(
        _materialised_script(),
        raw_query="SELECT * FROM @leads LIMIT 4",
        rows=list(_WINDOW_ROWS),
        row_limit=3,
        real_execute=True,
        via_execute=True,
    )
    live, _, _ = await _run(
        _live_script(),
        raw_query="SELECT * FROM @leads LIMIT 4",
        rows=list(_WINDOW_ROWS),
        row_limit=3,
        real_execute=True,
        via_execute=True,
    )
    expected = [{"branch_id": "A"}, {"branch_id": "B"}, {"branch_id": "C"}]
    assert materialised.rows == expected
    assert live.rows == expected
    assert materialised.truncated is True
    assert live.truncated is True


async def test_l2_f1_an_offset_only_window_agrees_on_both_legs() -> None:
    """``OFFSET 3`` with no LIMIT: the window is unbounded, so the live leg has
    to fetch ``offset + cap + 1`` rows to reproduce the materialised answer AND
    its truncation marker. 5-row population, offset 3, cap 3 -> two rows, not
    truncated."""
    materialised, _, _ = await _run(
        _materialised_script(),
        raw_query="SELECT * FROM @leads OFFSET 3",
        rows=list(_WINDOW_ROWS),
        row_limit=3,
        real_execute=True,
        via_execute=True,
    )
    live, _, _ = await _run(
        _live_script(),
        raw_query="SELECT * FROM @leads OFFSET 3",
        rows=list(_WINDOW_ROWS),
        row_limit=3,
        real_execute=True,
        via_execute=True,
    )
    assert materialised.rows == [{"branch_id": "D"}, {"branch_id": "E"}]
    assert live.rows == materialised.rows
    assert materialised.truncated is False
    assert live.truncated is False


async def test_l2_f1_an_offset_only_window_that_overruns_the_cap_agrees() -> None:
    """The N+1 probe cell. ``OFFSET 1`` leaves four rows but the cap is three,
    so BOTH legs must serve three rows AND report truncation. The live leg can
    only know that by fetching one row past the cap — a fetch bound of
    ``offset + cap`` would return the right rows with the WRONG marker."""
    materialised, _, _ = await _run(
        _materialised_script(),
        raw_query="SELECT * FROM @leads OFFSET 1",
        rows=list(_WINDOW_ROWS),
        row_limit=3,
        real_execute=True,
        via_execute=True,
    )
    live, _, _ = await _run(
        _live_script(),
        raw_query="SELECT * FROM @leads OFFSET 1",
        rows=list(_WINDOW_ROWS),
        row_limit=3,
        real_execute=True,
        via_execute=True,
    )
    expected = [{"branch_id": "B"}, {"branch_id": "C"}, {"branch_id": "D"}]
    assert materialised.rows == expected
    assert live.rows == expected
    assert materialised.truncated is True
    assert live.truncated is True


async def test_l2_f1_an_unwindowed_reference_still_reports_server_truncation() -> None:
    """Control — the window suppression must not swallow a REAL server cap.

    No window, caller cap of 3 over a 5-row population: the caller IS being cut
    short by the server and both legs must say so. Without this cell the fix
    could have been "never report truncated", which loses the one fact a BI
    client needs to stop treating an extract as complete.
    """
    materialised, _, _ = await _run(
        _materialised_script(),
        raw_query="SELECT * FROM @leads",
        rows=list(_WINDOW_ROWS),
        row_limit=3,
        real_execute=True,
        via_execute=True,
    )
    live, _, _ = await _run(
        _live_script(),
        raw_query="SELECT * FROM @leads",
        rows=list(_WINDOW_ROWS),
        row_limit=3,
        real_execute=True,
        via_execute=True,
    )
    expected = [{"branch_id": "A"}, {"branch_id": "B"}, {"branch_id": "C"}]
    assert materialised.rows == expected
    assert live.rows == expected
    assert materialised.truncated is True
    assert live.truncated is True


async def test_l2_f1_the_live_body_still_carries_the_expanded_definition() -> None:
    """The window fix adjusts ``row_limit`` ONLY. ``raw_query`` must stay the
    byte-identical expanded deployed definition — folding the window into the
    dispatched SQL would make a windowed reference compile a DIFFERENT
    population from an unwindowed one, and the two legs would stop agreeing
    about which rows exist."""
    _, _, mocks = await _run(
        _live_script(),
        raw_query="SELECT * FROM @leads LIMIT 2 OFFSET 3",
        rows=list(_WINDOW_ROWS),
        row_limit=3,
        real_execute=True,
        via_execute=True,
    )
    assert mocks["live_body"]["raw_query"] == _expanded_definition_sql(
        _PROJECTION_DEF
    )


async def test_bug10382_live_fallback_refuses_an_unprovable_as_of() -> None:
    """A3-04: an AS_OF the Named Query artifact cannot prove falls back live.
    The live read cannot prove a past instant either, so the REAL inner
    execution must refuse before any source read; the canonical body used to
    drop the caller's freshness and answer with current data."""
    with pytest.raises(HTTPException) as exc:
        await _run(
            _live_script(),
            real_execute=True,
            requested_freshness={"mode": "AS_OF", "as_of": "2025-01-01T00:00:00Z"},
        )
    assert exc.value.status_code == 422
    assert exc.value.detail["error_type"] == "freshness_unprovable"


async def test_bug10382_live_fallback_still_serves_current_and_max_age() -> None:
    """Control: CURRENT and MAX_AGE are met by a live read."""
    for requested in ({"mode": "CURRENT"}, {"mode": "MAX_AGE", "max_age_seconds": 60}):
        response, _, mocks = await _run(
            _live_script(), real_execute=True, requested_freshness=requested,
        )
        assert response.route_type == "source"
        assert "served_fields" in mocks["live_body"]


# --- Lane 6 (owner decision D2, step 2): an ordinary query that IS a Named Query ---


def _materialised_definition() -> NamedQueryDefinition:
    return NamedQueryDefinition(
        id=str(_NQ_ID), name="@leads", definition_sql=_PROJECTION_DEF,
        output_columns=[{"name": "*", "type": "string"}], shape="projection",
    )


async def test_lane6_ordinary_query_equal_to_a_named_query_is_served_from_its_result() -> None:
    nq = _materialised_definition()
    with patch(
        "src.routing.named_query_resolver.load_named_queries",
        new=AsyncMock(return_value={"@leads": nq}),
    ), patch(
        "src.routing.named_query_resolver._materialised_named_query_ids",
        new=AsyncMock(return_value={_NQ_ID}),
    ):
        response, _, mocks = await _run(
            _materialised_script(), nq=nq, raw_query="select *  from ACME",
            real_execute=True, via_execute=True,
        )
    assert response.route_type == "named_query"
    mocks["exec"].assert_awaited_once()


@pytest.mark.parametrize("protocol, client_kind, population_matches", [
    ("jdbc", None, True),
    ("mcp", "agent", True),
    ("jdbc", None, False),
])
async def test_identical_named_query_parses_once_through_governed_serving(
    protocol, client_kind, population_matches, monkeypatch,
):
    """Bug-14109 and Bug-17716."""
    from sqlglot.parser import Parser

    from shared.db.models import DataSource, ProjectConnection
    from src.api import governed_query, query_cache
    from src.routing import named_query_resolver as resolver

    definition = "SELECT branch_id AS branch, SUM(amount) AS total FROM ACME GROUP BY 1"
    nq = _definition(shape="aggregated", definition_sql=definition)
    snapshot = _deployed_snapshot()
    connection = ProjectConnection(
        id=label_id("sales-connection"), project_id=_PROJECT_ID, connection_type="postgresql",
    )
    source = DataSource(
        id=label_id("sales-source"), model_id=_MODEL_ID,
        project_connection_id=connection.id, source_type="postgresql",
    )
    snapshot["tables"][0]["source_id"] = source.id
    snapshot["data_sources"] = [{
        "id": source.id, "project_connection_id": connection.id, "source_type": source.source_type,
    }]
    snapshot["named_queries"][0].update(definition_sql=definition, shape=nq.shape)
    monkeypatch.setitem(globals(), "_deployed_snapshot", lambda: snapshot)
    artifact = _artifact_row(definition_sql=definition, stamp_fingerprint=population_matches)
    rows = [{"branch": "A", "total": 8}]
    parse = Parser.parse
    parses = 0

    def count_request_parse(self, tokens, sql=None):
        nonlocal parses
        if sql == definition:
            parses += 1
        return parse(self, tokens, sql=sql)

    class NamedQueryScript(_ExecuteScript):
        async def __call__(self, stmt):
            columns = list(getattr(stmt, "selected_columns", {}).keys())
            if columns == ["id", "connection_type"]:
                return _ScalarsAll([(connection.id, connection.connection_type)])
            if columns in (["model_column_id"], ["named_query_id"]):
                return _ScalarsAll([])
            descriptions = getattr(stmt, "column_descriptions", ())
            if len(descriptions) == 1:
                entity = descriptions[0]["expr"]
                if entity is ProjectConnection:
                    return _ScalarOne(connection)
                if entity is DataSource:
                    return _ScalarOne(source)
            return await super().__call__(stmt)

    # Supply the source catalogue's SUM verdict while the matcher renders and
    # checks the ordinary and canonical plans with the real binder.
    async def catalogue_repeatability(candidate, routines, casts, *, operators, tenant_session):
        return (
            candidate is connection and not casts and not operators
            and bool(routines) and all(routine.name == "sum" and routine.is_aggregate for routine in routines)
        )

    monkeypatch.setattr(query_cache, "source_expressions_are_repeatable", catalogue_repeatability)
    # Parse and bind the actual Explain request without routing to a physical source.
    monkeypatch.setattr(governed_query, "_route_prepared_query", AsyncMock(return_value=RouteDecision(
        route_type="source", rewritten_query="SELECT 1", reason="source",
    )))
    monkeypatch.setattr(Parser, "parse", count_request_parse)
    monkeypatch.setattr(resolver, "load_named_queries", AsyncMock(return_value={"@leads": nq}))
    monkeypatch.setattr(resolver, "_materialised_named_query_ids", AsyncMock(return_value={_NQ_ID}))
    resolver.canonical_query_text.cache_clear()
    try:
        for warm_cache in (False, True):
            if warm_cache:
                assert resolver.canonical_query_text(definition) is not None
            parses = 0
            response, _, mocks = await _run(
                NamedQueryScript([_ScalarOne(artifact), _ScalarOne(_policy_row()), _ScalarOne(_model_row())]),
                nq=nq, raw_query=definition, rows=rows, real_execute=True, via_execute=True,
                real_explain=True, protocol=protocol, client_kind=client_kind,
            )
            assert response.rows == rows
            assert parses == 1
            if population_matches:
                assert response.route_type == "named_query"
                mocks["exec"].assert_awaited_once()
            else:
                assert response.route_type == "source"
                assert "population_contract_mismatch" in response.reason
                mocks["exec"].assert_not_awaited()
            if protocol == "mcp":
                assert response.bound_source_columns == [
                    {"model_id": str(_MODEL_ID), "column_id": str(column_id)}
                    for column_id in sorted((label_id("c-branch"), label_id("c-amount")))
                ]
                assert response.column_roles == {"branch": "dimension", "total": "measure"}
    finally:
        resolver.canonical_query_text.cache_clear()


async def test_ordinary_sql_still_returns_rows_if_its_named_query_is_withdrawn() -> None:
    nq = _materialised_definition()
    raw_query = "select *  from ACME"
    rows = [{"branch_id": "A", "amount": 17}]
    with patch(
        "src.routing.named_query_resolver.load_named_queries",
        new=AsyncMock(return_value={"@leads": nq}),
    ), patch(
        "src.routing.named_query_resolver._materialised_named_query_ids",
        new=AsyncMock(return_value={_NQ_ID}),
    ):
        response, _, mocks = await _run(
            _materialised_script(), nq=nq, raw_query=raw_query, rows=rows,
            real_execute=True, via_execute=True, named_query_withdrawn=True,
        )
    assert response.route_type == "source"
    assert response.rows == rows
    assert mocks["live_body"]["raw_query"] == raw_query
    mocks["exec"].assert_not_awaited()


async def test_lane6_query_differing_only_in_a_literal_never_matches() -> None:
    from src.routing.named_query_resolver import canonical_query_text

    nq = NamedQueryDefinition(
        id=str(_NQ_ID), name="@leads", definition_sql="SELECT * FROM acme WHERE region = 'GB'",
        output_columns=[{"name": "*", "type": "string"}], shape="projection",
    )
    assert canonical_query_text("SELECT * FROM acme WHERE region = 'US'") != canonical_query_text(
        nq.definition_sql
    )
    assert canonical_query_text("select * from ACME where region='GB'") == canonical_query_text(
        nq.definition_sql
    )
    from src.routing import named_query_resolver as resolver

    # The artifact fixture has no source connection. The PostgreSQL integration
    # tests exercise repeatability before the live artifact lookup.
    proof = "src.api.query_cache.is_repeatable_for_implicit_named_query"

    class _LiveArtifacts:
        """The live named_query_artifacts table: which Named Queries have a result."""

        def __init__(self, ids):
            self.ids = ids

        async def execute(self, _statement):
            ids = self.ids
            return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: list(ids)))

    materialised = _LiveArtifacts([_NQ_ID])
    with (
        patch.object(resolver, "load_named_queries", new=AsyncMock(return_value={"@leads": nq})),
        patch(proof, new=AsyncMock(return_value=True)),
    ):
        assert await resolver.matching_named_query("m", materialised, "SELECT * FROM acme WHERE region = 'US'") is None
        assert await resolver.matching_named_query("m", materialised, "SELECT * FROM acme WHERE region = 'GB'") == "@leads"
    # The deployed snapshot is taken before the first refresh, so its artifact
    # pointer is empty; the live artifact row is what counts (found live 2026-09-26).
    deployed_before_refresh = NamedQueryDefinition(
        id=str(_NQ_ID), name="@leads", definition_sql=nq.definition_sql,
    )
    with (
        patch.object(resolver, "load_named_queries", new=AsyncMock(return_value={"@leads": deployed_before_refresh})),
        patch(proof, new=AsyncMock(return_value=True)),
    ):
        assert await resolver.matching_named_query("m", materialised, nq.definition_sql) == "@leads"
        assert await resolver.matching_named_query("m", _LiveArtifacts([]), nq.definition_sql) is None
    # Named Queries are stored with a bare name; the match returns the @reference
    # the ordinary path can resolve (found live 2026-09-26).
    bare = NamedQueryDefinition(
        id=str(_NQ_ID), name="leads", definition_sql=nq.definition_sql,
    )
    with (
        patch.object(resolver, "load_named_queries", new=AsyncMock(return_value={"@leads": bare})),
        patch(proof, new=AsyncMock(return_value=True)),
    ):
        matched = await resolver.matching_named_query("m", materialised, nq.definition_sql)
    assert matched == "@leads"
    assert resolver.named_query_reference(f"SELECT * FROM {matched}").name == matched
    # An ordered question is never answered from the stored result, which has
    # no order: the ordinary path keeps its ORDER BY (Bug-11346).
    ordered = NamedQueryDefinition(
        id=str(_NQ_ID), name="leads",
        definition_sql="SELECT region, SUM(amount) AS amount FROM acme GROUP BY region ORDER BY amount DESC",
    )
    with patch.object(resolver, "load_named_queries", new=AsyncMock(return_value={"@leads": ordered})):
        assert await resolver.matching_named_query("m", materialised, ordered.definition_sql) is None


_TEXT_ORDER_CASES = {"verified_text_order", "legacy_text_order", "legacy_different_collation"}


@pytest.mark.parametrize(
    ("obstruction", "expected"),
    [
        (None, "source_update"),
        ("target", "target_missing"),
        ("connection", "cross_project_connection"),
        ("ordering", "definition_order_unproven"),
        ("verified_text_order", "source_update"),
        ("legacy_text_order", "source_update"),
        ("legacy_different_collation", "definition_order_unproven"),
        ("source_repointed", "generation_changed"),
    ],
)
async def test_failed_rebuild_reports_source_update_only_for_an_admissible_generation(obstruction, expected, monkeypatch):
    from shared.connection_scope import CrossProjectConnectionError

    definition = (
        "SELECT branch_id FROM acme ORDER BY branch_id"
        if obstruction == "ordering" or obstruction in _TEXT_ORDER_CASES else _PROJECTION_DEF
    )
    artifact = _artifact_row(status="failed", definition_sql=definition)
    artifact.source_invalidated_at = datetime.now(timezone.utc)
    artifact.source_update_was_servable = True
    target_binding = {
        "target_id": str(_TARGET_ID),
        "project_connection_id": str(_PROJECT_ID),
        "routing_fingerprint": "target",
    }
    artifact.row_manifest["target_binding"] = target_binding
    artifact.row_manifest["source_binding"] = {
        "model_id": str(_MODEL_ID),
        "source_connection_id": str(_PROJECT_ID),
        "source_connection_project_id": str(_PROJECT_ID),
        "routing_fingerprint": "source",
    }
    if obstruction in _TEXT_ORDER_CASES:
        artifact.physical_table_name = "previous_result"
        artifact.row_manifest["columns"] = [{
            "logical_name": "branch_id", "physical_column": "branch_id", "output_type": "text",
        }]
        artifact.row_manifest["result_order"] = [{
            "column": "branch_id", "descending": False, "nulls_first": False,
            "source_column": {"schema": "public", "table": "acme", "column": "branch_id"},
        }]
        if obstruction == "verified_text_order":
            artifact.row_manifest["result_order"][0]["verified_collation"] = "__database_default__"
            discover = AsyncMock(side_effect=LookupError("previous table is gone"))
        else:
            async def discover(_connection, *, table, **_kwargs):
                if table == "previous_result" and obstruction == "legacy_different_collation":
                    return {"branch_id": "other_collation"}
                return {"branch_id": "__database_default__"}
        monkeypatch.setattr("shared.source_introspection.discover_column_collations", discover)
    previous_refresh = datetime(2026, 1, 1, tzinfo=timezone.utc)
    artifact.source_update_previous_manifest = {
        "manifest": artifact.row_manifest, "run_id": artifact.active_refresh_run_id,
        "refreshed_at": previous_refresh.isoformat(),
    }
    artifact.row_manifest = None
    artifact.active_refresh_run_id = None
    script = _ExecuteScript([_ScalarOne(artifact), _ScalarOne(_policy_row())])
    with contextlib.ExitStack() as stack:
        target = None if obstruction == "target" else _target_row()
        stack.enter_context(patch(f"{__name__}._target_row", return_value=target))
        if target is not None:
            target.target_type = "postgresql"
        stack.enter_context(patch(
            "shared.artifact_target_binding.resolve_target_binding_dict",
            new=AsyncMock(return_value=target_binding),
        ))
        stack.enter_context(patch(
            "shared.artifact_target_binding.source_build_binding_matches_live",
            new=AsyncMock(return_value=obstruction != "source_repointed"),
        ))
        response, _, mocks = await _run(
            script, nq=_definition(definition_sql=definition),
            endpoint_error=CrossProjectConnectionError("missing connection") if obstruction == "connection" else None,
        )

    assert response.route_type == "source"
    assert f"({expected})" in response.reason
    assert not mocks["exec"].called
    if obstruction == "verified_text_order":
        discover.assert_not_awaited()
    if obstruction == "legacy_text_order":
        write = next(call for call in script.calls if call.is_update)
        # Read the persisted historical shape as a later request would after
        # catalogue evidence is no longer reachable.
        rebound = next(
            value for value in write.compile().params.values()
            if isinstance(value, dict) and "verified_order_collations" in value
        )
        assert rebound["manifest"] == artifact.source_update_previous_manifest["manifest"]
        artifact.source_update_previous_manifest = rebound
        script = _ExecuteScript([_ScalarOne(artifact), _ScalarOne(_policy_row())])
        unavailable = AsyncMock(side_effect=LookupError("previous table is gone"))
        monkeypatch.setattr("shared.source_introspection.discover_column_collations", unavailable)
        with (
            patch(f"{__name__}._target_row", return_value=target),
            patch("shared.artifact_target_binding.resolve_target_binding_dict", new=AsyncMock(return_value=target_binding)),
            patch("shared.artifact_target_binding.source_build_binding_matches_live", new=AsyncMock(return_value=True)),
        ):
            restored, _, _ = await _run(script, nq=_definition(definition_sql=definition))
        assert restored.freshness.last_refreshed_at == previous_refresh
        assert restored.freshness.source_invalidated_at == artifact.source_invalidated_at
        unavailable.assert_not_awaited()
    if expected == "source_update":
        assert response.freshness.last_refreshed_at == previous_refresh
        assert response.freshness.source_invalidated_at == artifact.source_invalidated_at
        assert mocks["live"].call_args.args[0].force_route == "source"
    else:
        assert response.freshness is None
