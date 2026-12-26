"""Tests for $KPIs virtual table query interception.

Verifies that when a query references a table ending in '$KPIs',
the router bypasses normal semantic binding and reads from kpi_latest.

These tests avoid importing the full routes module (which requires
env vars) by testing the detection logic directly and mocking the
handler's DB interaction.
"""
import json
import sys
from decimal import Decimal as D
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest


sys.path.insert(0, str(Path(__file__).parent.parent))

from src.ir.logical_query import LogicalQuery


def _patch_owner_kpi_listing(monkeypatch, ids):
    """Owner's 14.4b decision supplies the persona-filtered KPI ids."""
    import httpx

    class Response:
        status_code = 200
        def json(self):
            return [{"id": str(kpi_id), "evaluation_valid_after": None} for kpi_id in ids]

    class Client:
        def __init__(self, *args, **kwargs):
            pass
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            return False
        async def get(self, *args, **kwargs):
            return Response()

    monkeypatch.setattr(httpx, "AsyncClient", Client)


# ---------------------------------------------------------------------------
# _detect_kpi_table — inline implementation test (mirrors routes.py logic)
# ---------------------------------------------------------------------------

def _detect_kpi_table(logical_query: LogicalQuery) -> bool:
    """Mirrors the detection logic in routes.py for isolated testing."""
    for table in logical_query.from_tables:
        if table.endswith("$KPIs"):
            return True
    return False


class TestDetectKpiTable:
    def test_detects_kpi_table(self):
        lq = LogicalQuery(
            model_id="m1",
            protocol="jdbc",
            raw_query='SELECT * FROM "Sales$KPIs"',
            requested_measures=[],
            requested_dimensions=[],
            filters=[],
            grain=[],
            order_by=[],
            limit=None,
            offset=None,
            query_fingerprint="abc",
            from_tables=["Sales$KPIs"],
        )

        assert _detect_kpi_table(lq) is True

    def test_ignores_normal_table(self):
        lq = LogicalQuery(
            model_id="m1",
            protocol="jdbc",
            raw_query="SELECT * FROM sales",
            requested_measures=[],
            requested_dimensions=[],
            filters=[],
            grain=[],
            order_by=[],
            limit=None,
            offset=None,
            query_fingerprint="abc",
            from_tables=["sales"],
        )
        assert _detect_kpi_table(lq) is False

    def test_empty_from_tables(self):
        lq = LogicalQuery(
            model_id="m1",
            protocol="jdbc",
            raw_query="SELECT 1",
            requested_measures=[],
            requested_dimensions=[],
            filters=[],
            grain=[],
            order_by=[],
            limit=None,
            offset=None,
            query_fingerprint="abc",
            from_tables=[],
        )
        assert _detect_kpi_table(lq) is False

    def test_partial_match_not_triggered(self):
        """Table name containing 'KPIs' but not ending with '$KPIs' should not match."""
        lq = LogicalQuery(
            model_id="m1",
            protocol="jdbc",
            raw_query="SELECT * FROM kpis_data",
            requested_measures=[],
            requested_dimensions=[],
            filters=[],
            grain=[],
            order_by=[],
            limit=None,
            offset=None,
            query_fingerprint="abc",
            from_tables=["kpis_data"],
        )
        assert _detect_kpi_table(lq) is False

    def test_multiple_tables_one_is_kpis(self):
        """If any table in from_tables is a $KPIs table, detection fires."""
        lq = LogicalQuery(
            model_id="m1",
            protocol="jdbc",
            raw_query='SELECT * FROM sales JOIN "Model$KPIs"',
            requested_measures=[],
            requested_dimensions=[],
            filters=[],
            grain=[],
            order_by=[],
            limit=None,
            offset=None,
            query_fingerprint="abc",
            from_tables=["sales", "Model$KPIs"],
        )
        assert _detect_kpi_table(lq) is True


# ---------------------------------------------------------------------------
# _handle_kpi_table_query — tests the handler logic with mocked DB
# ---------------------------------------------------------------------------


class TestHandleKpiTableQuery:
    """Test the KPI table query handler by simulating the DB interaction."""

    @pytest.mark.asyncio
    async def test_returns_kpi_latest_rows(self):
        """Should query kpi_latest and return results."""
        from datetime import datetime, timezone

        mock_row = MagicMock()
        mock_row.kpi_name = "Revenue Growth"
        mock_row.value = 0.15
        mock_row.target = 0.10
        mock_row.status = 1
        mock_row.status_label = "Good"
        mock_row.trend_pct = 0.02
        mock_row.formatted_value = "15%"
        mock_row.evaluated_at = datetime(2026, 5, 31, 12, 0, tzinfo=timezone.utc)

        mock_scalars = MagicMock()
        mock_scalars.all.return_value = [mock_row]
        mock_result = MagicMock()
        mock_result.scalars.return_value = mock_scalars

        db = AsyncMock()
        db.execute = AsyncMock(return_value=mock_result)

        # Simulate the handler logic without importing it
        from sqlalchemy import select
        result = await db.execute(select())  # triggers the mock
        kpi_rows = list(result.scalars().all())

        rows = []
        for r in kpi_rows:
            rows.append({
                "kpi_name": r.kpi_name,
                "value": float(r.value) if r.value is not None else None,
                "target": float(r.target) if r.target is not None else None,
                "status": r.status,
                "status_label": r.status_label,
                "trend_pct": float(r.trend_pct) if r.trend_pct is not None else None,
                "formatted_value": r.formatted_value,
                "evaluated_at": r.evaluated_at.isoformat() if r.evaluated_at else None,
            })

        assert len(rows) == 1
        row = rows[0]
        assert row["kpi_name"] == "Revenue Growth"
        assert row["value"] == 0.15
        assert row["target"] == 0.10
        assert row["status"] == 1
        assert row["status_label"] == "Good"
        assert row["trend_pct"] == 0.02
        assert row["formatted_value"] == "15%"
        assert "2026-05-31" in row["evaluated_at"]

    @pytest.mark.asyncio
    async def test_empty_kpi_latest_returns_empty(self):
        """When no rows in kpi_latest, results are empty."""
        mock_scalars = MagicMock()
        mock_scalars.all.return_value = []
        mock_result = MagicMock()
        mock_result.scalars.return_value = mock_scalars

        db = AsyncMock()
        db.execute = AsyncMock(return_value=mock_result)

        from sqlalchemy import select
        result = await db.execute(select())
        kpi_rows = list(result.scalars().all())

        assert kpi_rows == []

    @pytest.mark.asyncio
    async def test_null_values_handled(self):
        """KPI rows with None values should produce None in output."""
        mock_row = MagicMock()
        mock_row.kpi_name = "Untargeted KPI"
        mock_row.value = None
        mock_row.target = None
        mock_row.status = None
        mock_row.status_label = None
        mock_row.trend_pct = None
        mock_row.formatted_value = None
        mock_row.evaluated_at = None

        mock_scalars = MagicMock()
        mock_scalars.all.return_value = [mock_row]
        mock_result = MagicMock()
        mock_result.scalars.return_value = mock_scalars

        db = AsyncMock()
        db.execute = AsyncMock(return_value=mock_result)

        from sqlalchemy import select
        result = await db.execute(select())
        kpi_rows = list(result.scalars().all())

        rows = []
        for r in kpi_rows:
            rows.append({
                "kpi_name": r.kpi_name,
                "value": float(r.value) if r.value is not None else None,
                "target": float(r.target) if r.target is not None else None,
                "status": r.status,
                "status_label": r.status_label,
                "trend_pct": float(r.trend_pct) if r.trend_pct is not None else None,
                "formatted_value": r.formatted_value,
                "evaluated_at": r.evaluated_at.isoformat() if r.evaluated_at else None,
            })

        assert len(rows) == 1
        row = rows[0]
        assert row["value"] is None
        assert row["target"] is None
        assert row["evaluated_at"] is None


# ---------------------------------------------------------------------------
# Bug-3613 — persona measure-lineage gate + observation on the $KPIs path
# ---------------------------------------------------------------------------

import types
import uuid
from datetime import datetime, timezone


def _kpi_latest(name, value=100.0, *, kpi_id=None):
    r = MagicMock()
    # A real id, not the auto-generated MagicMock attribute: the handler keys
    # the deployed KPI definition off it, so the fixtures must be able to bind
    # a snapshot entry to the same row.
    r.kpi_id = kpi_id if kpi_id is not None else uuid.uuid4()
    r.kpi_name = name
    r.value = value
    r.target = 90.0
    r.status = 1
    r.status_label = "Good"
    r.trend_pct = 0.02
    r.formatted_value = f"{value:.0f}"
    r.evaluated_at = datetime(2026, 6, 14, 12, 0, tzinfo=timezone.utc)
    return r


def _kpi_def(*, expression=None, target_expression=None, target_measure_id=None):
    return types.SimpleNamespace(
        expression=expression,
        target_expression=target_expression,
        target_measure_id=target_measure_id,
    )


class _ScalarsResult:
    """Mimics ``result.all()`` for (KPILatest, KPI) row pairs and
    ``result.all()`` for (name, id) measure rows, plus scalar_one_or_none."""

    def __init__(self, rows, *, scalar=None):
        self._rows = rows
        self._scalar = scalar

    def all(self):
        return list(self._rows)

    def scalar_one_or_none(self):
        return self._scalar

    def scalars(self):
        outer = self

        class _S:
            def all(self_inner):
                return list(outer._rows)

        return _S()


class _StatefulDB:
    """Returns queued results in call order for ``db.execute``."""

    def __init__(self, results):
        self._results = list(results)
        self._i = 0

    async def execute(self, *_a, **_kw):
        result = self._results[self._i]
        self._i += 1
        return result

    async def get(self, *_a, **_kw):
        """Report "no such row".

        These tests bind the deployment authority explicitly via
        ``_patch_authority``, so nothing on the handler path should reach this.
        It stays so that an unpatched path degrades to a missing row rather than
        an AttributeError, which is far easier to read in a failure.
        """
        return None


def _patch_observation(monkeypatch):
    """Stub the leaf writers/metrics so record_query_success runs without a
    real DB, returning a dict the test can assert the observation fired."""
    import shared.audit.logger as qr_logger
    import shared.db.runtime as qr_runtime
    import shared.metrics as metrics
    import src.logging.query_logger as qr_query_logger

    captured = {"log_query": 0, "miss": 0, "audit": 0}

    async def fake_log_query(**kwargs):
        captured["log_query"] += 1
        captured["log_query_kwargs"] = kwargs

    async def fake_log_query_miss(*a, **kw):
        captured["miss"] += 1

    async def fake_audit(*a, **kw):
        captured["audit"] += 1

    async def fake_write_execution_receipt(*, draft):
        captured.setdefault("receipt_drafts", []).append(draft)
        return types.SimpleNamespace(receipt_id=uuid.uuid4())

    monkeypatch.setattr('src.logging.query_logger.log_query', fake_log_query)
    monkeypatch.setattr(qr_query_logger, "log_query_miss", fake_log_query_miss)
    monkeypatch.setattr(qr_logger, "audit", fake_audit)
    monkeypatch.setattr(
        qr_runtime, "write_execution_receipt", fake_write_execution_receipt
    )

    class _Counter:
        def labels(self, *a, **kw):
            return self

        def inc(self, *a, **kw):
            pass

        def observe(self, *a, **kw):
            pass

    for name in (
        "QUERY_ROUTED_COUNT", "MODEL_QUERY_COUNT", "MODEL_QUERY_DURATION",
        "MODEL_BYTES_PROCESSED", "MODEL_ROWS_RETURNED",
    ):
        monkeypatch.setattr(metrics, name, _Counter())

    return captured


def _make_logical_query(model_id, *, limit=None):
    return LogicalQuery(
        model_id=model_id,
        protocol="jdbc",
        raw_query='SELECT * FROM "modelx$KPIs"',
        requested_measures=[],
        requested_dimensions=[],
        filters=[],
        grain=[],
        order_by=[],
        limit=limit,
        offset=None,
        query_fingerprint="kpi_fp_123",
        from_tables=["modelx$KPIs"],
    )


def _fake_model(
    model_id,
    *,
    deployed_version_id="00000000-0000-0000-0000-000000000001",
    deploy_epoch=1,
):
    return types.SimpleNamespace(
        id=uuid.UUID(model_id),
        project_id=uuid.uuid4(),
        display_name="ModelX",
        project=types.SimpleNamespace(display_name="ProjectX"),
        deployed_version_id=deployed_version_id,
        deploy_epoch=deploy_epoch,
        data_epoch=0,
    )


def _deployed_shape(*, kpi_rows=(), measures=()):
    """A minimal stand-in for the pinned ``DeployedShape``.

    $KPIs serves ONLY rows whose KPI is present in the deployed snapshot: the
    served value was evaluated under the deployed definition, so that is the
    only definition it can be authorised against. There is no live-definition
    fallback, so every test expecting a row to be served must place that KPI in
    ``kpi_rows``.
    """
    return types.SimpleNamespace(
        measures=list(measures),
        kpi_rows=list(kpi_rows),
        uda_column_ref_rows=[],
        columns_by_id={},
    )


def _deploy_row(kpi_latest, *, name=None, expression=None,
                target_expression=None, target_measure_id=None,
                parent_kpi_id=None):
    """A deployed snapshot KPI entry bound to a ``kpi_latest`` row's id.

    ``name`` defaults to the live name; pass it explicitly to model a draft
    rename, where the deployed and live names deliberately differ.
    """
    return {
        "id": str(kpi_latest.kpi_id),
        "name": kpi_latest.kpi_name if name is None else name,
        "expression": expression,
        "target_expression": target_expression,
        "target_measure_id": target_measure_id,
        "parent_kpi_id": parent_kpi_id,
        "value_measure_id": None,
        "goal_measure_id": None,
    }


def _patch_authority(monkeypatch, shape, *, mock_owner=True):
    """Bind the handler's single deployment authority for one test.

    The handler captures deployment state exactly once per request and derives
    the value epoch, the CLS blocked set, the row authorisation and the served
    name from that one capture. Passing ``None`` models an undeployed model.
    """
    from src.api import routes as routes_mod
    from src.semantic.snapshot_resolver import SnapshotAuthority

    async def _authority(_model, _db):
        if shape is None:
            return SnapshotAuthority.UNDEPLOYED, None
        return SnapshotAuthority.DEPLOYED, shape

    monkeypatch.setattr('src.semantic.snapshot_resolver.resolve_snapshot_authority', _authority)
    if shape is not None and mock_owner:
        _patch_owner_kpi_listing(monkeypatch, [row["id"] for row in shape.kpi_rows])


def test_kpi_table_has_no_local_lineage_gate():
    """Owner's 14.4b decision delegates KPI visibility to model-service.

    The router still pins deployed value/name authority and RLS artifact safety.
    """
    from src.api import routes
    assert not hasattr(routes, "_kpi_allowed_by_persona")
    assert not hasattr(routes, "_parse_persona_allowed_measure_ids")


class TestKpiTableQueryGateAndObserve:
    @pytest.mark.asyncio
    async def test_unrestricted_serves_all_kpis_and_observes(self, monkeypatch):
        from src.api.routes import _handle_kpi_table_query

        captured = _patch_observation(monkeypatch)
        model_id = str(uuid.uuid4())

        kpi_a = _kpi_latest("Revenue KPI")
        kpi_b = _kpi_latest("Cost KPI")
        _patch_authority(monkeypatch, _deployed_shape(
            kpi_rows=[_deploy_row(kpi_a), _deploy_row(kpi_b)],
        ))
        # The model is loaded FIRST: deployment state is captured once, before
        # anything reads it, and every later step derives from that capture.
        db = _StatefulDB([
            _ScalarsResult([], scalar=_fake_model(model_id)),
            _ScalarsResult([(kpi_a, _kpi_def()), (kpi_b, _kpi_def())]),
        ])

        resp = await _handle_kpi_table_query(
            db, model_id, _make_logical_query(model_id),
            persona=None, user_identity="u@t.com", tenant_id="acme",
        )

        names = {r["kpi_name"] for r in resp.rows}
        assert names == {"Revenue KPI", "Cost KPI"}
        assert resp.route_type == "kpi_metadata"
        # Observation fired: QueryLog written, query.execute audited, no miss.
        assert captured["log_query"] == 1
        assert captured["audit"] == 1
        assert captured["miss"] == 0

    @pytest.mark.asyncio
    @pytest.mark.parametrize("has_persona", [True, False])
    async def test_restricted_persona_withholds_disallowed_kpi(self, monkeypatch, has_persona):
        """The owner's bound KPI inventory decides visibility, also for a
        caller without a persona (Bug-13735)."""
        from src.api.routes import _handle_kpi_table_query

        _patch_observation(monkeypatch)
        model_id = str(uuid.uuid4())
        allowed_mid = uuid.uuid4()
        revenue_mid = uuid.uuid4()  # allowed
        cost_mid = uuid.uuid4()     # NOT in persona scope

        persona = types.SimpleNamespace(
            id=uuid.uuid4(),
            included_measure_ids=[str(revenue_mid)],
        )

        kpi_rev = _kpi_latest("Revenue KPI")
        kpi_cost = _kpi_latest("Cost KPI")
        # Measure names and KPI definitions both come from the deployed shape,
        # so neither needs a database lookup.
        _patch_authority(monkeypatch, _deployed_shape(
            measures=[
                types.SimpleNamespace(id=revenue_mid, name="Revenue"),
                types.SimpleNamespace(id=cost_mid, name="Cost"),
            ],
            kpi_rows=[
                _deploy_row(kpi_rev, expression='measure("Revenue")'),
                _deploy_row(kpi_cost, expression='measure("Cost")'),
            ],
        ))
        _patch_owner_kpi_listing(monkeypatch, [kpi_rev.kpi_id])
        db = _StatefulDB([
            _ScalarsResult([], scalar=_fake_model(model_id)),
            # (KPILatest, KPI) pairs
            _ScalarsResult([
                (kpi_rev, _kpi_def(expression='measure("Revenue")')),
                (kpi_cost, _kpi_def(expression='measure("Cost")')),
            ]),
            # Bug-6139: CLS gate probes the persona's tag restrictions. This
            # persona has none, so the helper short-circuits after that single
            # (empty) lookup and only the measure allow-list gate applies.
            _ScalarsResult([]),
        ])

        resp = await _handle_kpi_table_query(
            db, model_id, _make_logical_query(model_id),
            persona=persona if has_persona else None, user_identity="u@t.com", tenant_id="acme",
        )

        names = {r["kpi_name"] for r in resp.rows}
        assert "Revenue KPI" in names
        assert "Cost KPI" not in names, "disallowed-measure KPI must be withheld"

    @pytest.mark.asyncio
    async def test_row_limit_respected(self, monkeypatch):
        from src.api.routes import _handle_kpi_table_query

        _patch_observation(monkeypatch)
        model_id = str(uuid.uuid4())

        kpis = [(_kpi_latest(f"KPI {i}"), _kpi_def()) for i in range(5)]
        _patch_authority(monkeypatch, _deployed_shape(
            kpi_rows=[_deploy_row(latest) for latest, _ in kpis],
        ))
        db = _StatefulDB([
            _ScalarsResult([], scalar=_fake_model(model_id)),
            _ScalarsResult(kpis),
        ])

        resp = await _handle_kpi_table_query(
            db, model_id, _make_logical_query(model_id, limit=2),
            persona=None, user_identity="u@t.com", tenant_id="acme",
        )

        assert len(resp.rows) == 2
        assert resp.rows_returned == 2

    @pytest.mark.asyncio
    async def test_deleted_model_returns_404(self, monkeypatch):
        """Bug-5413: when the model row is None (since-deleted model),
        _handle_kpi_table_query must return 404 rather than silently
        skipping observation."""
        from fastapi import HTTPException
        from src.api.routes import _handle_kpi_table_query

        _patch_observation(monkeypatch)
        model_id = str(uuid.uuid4())

        # The model load is the FIRST statement the handler runs, and the only
        # one it may run before the 404: a single queued result proves nothing
        # else is read for a model that no longer exists.
        db = _StatefulDB([
            _ScalarsResult([], scalar=None),  # model is None -> deleted
        ])

        with pytest.raises(HTTPException) as exc_info:
            await _handle_kpi_table_query(
                db, model_id, _make_logical_query(model_id),
                persona=None, user_identity="u@t.com", tenant_id="acme",
            )

        assert exc_info.value.status_code == 404
        assert model_id in exc_info.value.detail


# ---------------------------------------------------------------------------
# Bug-6930 — $KPIs fails closed under active row-level security.
#
# kpi_latest holds a value pre-aggregated across ALL rows, so a row-restricted
# principal must not read it. When the principal has any active row-security rule
# on the model (and the persona carries no authorised bypass), EVERY KPI row is
# withheld — the pre-aggregated value cannot be re-filtered per-row at serve time.
# ---------------------------------------------------------------------------


def _patch_rls(monkeypatch, *, active: bool, raises: bool = False):
    """Patch the row-security authority used by _handle_kpi_table_query."""
    from src.api import routes as routes_mod
    from shared.security import RowSecurityCompileError

    async def fake_compile(*_a, **_kw):
        if raises:
            raise RowSecurityCompileError("cannot compile")
        return object() if active else None

    def fake_has_active(compiled):
        return compiled is not None

    monkeypatch.setattr('src.security.compile_row_security', fake_compile)
    monkeypatch.setattr('src.security.has_active_rules', fake_has_active)


class TestKpiTableQueryRowSecurity:
    @pytest.mark.asyncio
    async def test_active_rls_withholds_all_kpis(self, monkeypatch):
        """A row-restricted principal gets an EMPTY scorecard, not global totals."""
        from src.api.routes import _handle_kpi_table_query

        captured = _patch_observation(monkeypatch)
        _patch_rls(monkeypatch, active=True)
        _patch_authority(monkeypatch, _deployed_shape())
        model_id = str(uuid.uuid4())
        principal = types.SimpleNamespace(user_identity="u@t.com", roles=[], groups=[], claims={})

        # The withhold path still captures the model (the deleted-model 404 and
        # the observation tail both need it) but skips the KPILatest fetch, the
        # authority resolution and all gating.
        db = _StatefulDB([
            _ScalarsResult([], scalar=_fake_model(model_id)),
        ])

        resp = await _handle_kpi_table_query(
            db, model_id, _make_logical_query(model_id),
            persona=None, principal=principal,
            user_identity="u@t.com", tenant_id="acme",
        )

        assert resp.rows == [], "row-restricted principal must see NO KPI rows"
        assert resp.rows_returned == 0
        # The zero-row read is still observed for audit.
        assert captured["log_query"] == 1
        assert captured["audit"] == 1

    @pytest.mark.asyncio
    async def test_rls_compile_error_fails_closed(self, monkeypatch):
        """If row security cannot be compiled, fail closed (withhold all)."""
        from src.api.routes import _handle_kpi_table_query

        _patch_observation(monkeypatch)
        _patch_rls(monkeypatch, active=False, raises=True)
        _patch_authority(monkeypatch, _deployed_shape())
        model_id = str(uuid.uuid4())
        principal = types.SimpleNamespace(user_identity="u@t.com", roles=[], groups=[], claims={})

        db = _StatefulDB([
            _ScalarsResult([], scalar=_fake_model(model_id)),
        ])

        resp = await _handle_kpi_table_query(
            db, model_id, _make_logical_query(model_id),
            persona=None, principal=principal,
            user_identity="u@t.com", tenant_id="acme",
        )
        assert resp.rows == []

    @pytest.mark.asyncio
    async def test_bypass_persona_still_served(self, monkeypatch):
        """A bypass persona sees KPIs admitted by the owner's 14.4b verdict."""
        from src.api.routes import _handle_kpi_table_query

        _patch_observation(monkeypatch)
        _patch_rls(monkeypatch, active=True)
        model_id = str(uuid.uuid4())
        principal = types.SimpleNamespace(user_identity="a@t.com", roles=[], groups=[], claims={})
        persona = types.SimpleNamespace(
            id=uuid.uuid4(), included_measure_ids=None, bypass_row_security=True,
        )

        kpi_a = _kpi_latest("Revenue KPI")
        _patch_authority(monkeypatch, _deployed_shape(
            kpi_rows=[_deploy_row(kpi_a)],
        ))
        db = _StatefulDB([
            _ScalarsResult([], scalar=_fake_model(model_id)),
            _ScalarsResult([(kpi_a, _kpi_def())]),   # KPILatest fetch runs
            # Bug-6139 CLS gate probes the persona's tag restrictions (none here).
            _ScalarsResult([]),
        ])

        resp = await _handle_kpi_table_query(
            db, model_id, _make_logical_query(model_id),
            persona=persona, principal=principal,
            user_identity="a@t.com", tenant_id="acme",
        )
        assert {r["kpi_name"] for r in resp.rows} == {"Revenue KPI"}

    @pytest.mark.asyncio
    async def test_no_active_rls_serves_normally(self, monkeypatch):
        """An unrestricted principal (no active rules) sees KPIs as before."""
        from src.api.routes import _handle_kpi_table_query

        _patch_observation(monkeypatch)
        _patch_rls(monkeypatch, active=False)
        model_id = str(uuid.uuid4())
        principal = types.SimpleNamespace(user_identity="u@t.com", roles=[], groups=[], claims={})

        kpi_a = _kpi_latest("Revenue KPI")
        _patch_authority(monkeypatch, _deployed_shape(
            kpi_rows=[_deploy_row(kpi_a)],
        ))
        db = _StatefulDB([
            _ScalarsResult([], scalar=_fake_model(model_id)),
            _ScalarsResult([(kpi_a, _kpi_def())]),
        ])

        resp = await _handle_kpi_table_query(
            db, model_id, _make_logical_query(model_id),
            persona=None, principal=principal,
            user_identity="u@t.com", tenant_id="acme",
        )
        assert {r["kpi_name"] for r in resp.rows} == {"Revenue KPI"}


# ---------------------------------------------------------------------------
# Bug-8305 — $KPIs kpi_name is DEPLOYED-SNAPSHOT-authoritative
# ---------------------------------------------------------------------------

class TestKpiNameSnapshotAuthority:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("value,expected", [(D("1500"), "$1,500.00"),
                                                  (D("9007199254740993.125"), "$9,007,199,254,740,993.13")])
    async def test_formatted_value_uses_deployed_format_not_live_latest(self, monkeypatch, value, expected):
        """Bug-8369: kpi_latest.formatted_value is produced with the LIVE format
        token on every evaluation, including draft ones. $KPIs re-formats the
        served value from the deployed definition's format fields."""
        from src.api.routes import _handle_kpi_table_query

        _patch_observation(monkeypatch)
        model_id = str(uuid.uuid4())

        latest = _kpi_latest("Revenue", value=value)
        latest.formatted_value = "150000.0%"  # a draft switched the token to percent
        row = _deploy_row(latest)
        row.update({
            "format_token": "currency", "format_custom": None,
            "unit_label": None, "null_display_value": "N/A",
        })
        _patch_authority(monkeypatch, _deployed_shape(kpi_rows=[row]))

        db = _StatefulDB([
            _ScalarsResult([], scalar=_fake_model(model_id)),
            _ScalarsResult([(latest, _kpi_def())]),
            # A money KPI reads the model's locale.currency setting, then its
            # project's; neither is set, so the built-in USD applies.
            _ScalarsResult([], scalar=None),
            _ScalarsResult([], scalar=None),
        ])

        resp = await _handle_kpi_table_query(
            db, model_id, _make_logical_query(model_id),
            persona=None, user_identity="u@t.com", tenant_id="acme",
        )

        assert [r["formatted_value"] for r in resp.rows] == [expected]
        assert D(str(resp.rows[0]["value"])) == value

    @pytest.mark.asyncio
    async def test_money_kpi_formatted_value_uses_model_currency(self, monkeypatch):
        """Bug-10665: a money KPI's $KPIs formatted_value uses the model's
        locale.currency setting (model -> project -> USD), like every other
        money value of the model."""
        from src.api.routes import _handle_kpi_table_query

        _patch_observation(monkeypatch)
        model_id = str(uuid.uuid4())

        latest = _kpi_latest("Revenue", value=1500.0)
        row = _deploy_row(latest)
        row.update({
            "format_token": "currency", "format_custom": None,
            "unit_label": None, "null_display_value": "N/A",
        })
        _patch_authority(monkeypatch, _deployed_shape(kpi_rows=[row]))

        db = _StatefulDB([
            _ScalarsResult([], scalar=_fake_model(model_id)),
            _ScalarsResult([(latest, _kpi_def())]),
            _ScalarsResult([], scalar="EUR"),  # the model's locale.currency
        ])

        resp = await _handle_kpi_table_query(
            db, model_id, _make_logical_query(model_id),
            persona=None, user_identity="u@t.com", tenant_id="acme",
        )

        assert [r["formatted_value"] for r in resp.rows] == ["€1,500.00"]

    @pytest.mark.asyncio
    async def test_kpi_name_uses_deployed_snapshot_not_live_latest(self, monkeypatch):
        """Bug-8305: a DRAFT rename (reflected in kpi_latest.kpi_name via a
        scorecard evaluation) must NOT leak into $KPIs. The served name comes
        from the deployed definition — the same one that authorised the row, so
        the name and the authorisation cannot come from different versions."""
        from src.api.routes import _handle_kpi_table_query

        _patch_observation(monkeypatch)
        model_id = str(uuid.uuid4())

        latest = _kpi_latest("RENAMED-DRAFT")  # live/draft name after a rename
        # The deployment froze the KPI under its published name.
        _patch_authority(monkeypatch, _deployed_shape(
            kpi_rows=[_deploy_row(latest, name="Published Revenue")],
        ))

        db = _StatefulDB([
            _ScalarsResult([], scalar=_fake_model(model_id)),
            _ScalarsResult([(latest, _kpi_def())]),
        ])

        resp = await _handle_kpi_table_query(
            db, model_id, _make_logical_query(model_id),
            persona=None, user_identity="u@t.com", tenant_id="acme",
        )

        assert [r["kpi_name"] for r in resp.rows] == ["Published Revenue"]
        # The value stays sourced from kpi_latest (unchanged by this fix).
        assert resp.rows[0]["value"] == 100.0

    @pytest.mark.asyncio
    async def test_kpi_absent_from_the_deployment_is_withheld_even_unrestricted(
        self, monkeypatch,
    ):
        """A KPI the deployed snapshot does not describe is WITHHELD, including
        for a caller under no persona or row restriction at all.

        This replaces an earlier contract in which such a row was served under
        its live name. That fallback existed for deployments predating KPI
        serialisation, whose snapshots carry no KPI section, but it meant a
        value could be served with nothing authoritative to authorise it
        against — decided by the age of the deployment rather than by any
        security property. The rule is now unconditional (user decision,
        2026-09-01): those deployments serve an empty scorecard until they are
        redeployed, which is the behaviour operations expects.
        """
        from src.api.routes import _handle_kpi_table_query

        _patch_observation(monkeypatch)
        model_id = str(uuid.uuid4())

        latest = _kpi_latest("Latest Name")
        _patch_authority(monkeypatch, _deployed_shape(kpi_rows=[]))  # no entry

        db = _StatefulDB([
            _ScalarsResult([], scalar=_fake_model(model_id)),
            _ScalarsResult([(latest, _kpi_def())]),
        ])

        resp = await _handle_kpi_table_query(
            db, model_id, _make_logical_query(model_id),
            persona=None, user_identity="u@t.com", tenant_id="acme",
        )

        assert resp.rows == [], (
            "a KPI absent from the deployed snapshot has no authoritative "
            "definition to be checked against and must not be served"
        )
        # The zero-row read is still observed for audit.
        assert resp.rows_returned == 0


class TestKpiDeployedDefinitionAuthority:
    """Bug-9490 (review F1) — authorise the DEPLOYED KPI definition.

    The scorecard serves a value evaluated under the deployed definition. It
    used to authorise that value against the LIVE one, so editing a KPI in
    draft decided what an already-deployed value had been checked for.

    These drive the real handler. A unit test of the authorisation function
    alone proves the function can tell two definitions apart; it does NOT prove
    the handler hands it the deployed one, which is the whole defect. Reverting
    the fix must fail a test here.
    """

    @pytest.mark.asyncio
    async def test_deployed_definition_withholds_a_kpi_a_clean_draft_would_serve(
        self, monkeypatch,
    ):
        from src.api import routes as routes_mod
        from src.api.routes import _handle_kpi_table_query
        from src.semantic.snapshot_resolver import SnapshotAuthority

        _patch_observation(monkeypatch)
        model_id = str(uuid.uuid4())
        salary_mid = uuid.uuid4()      # restricted by the persona
        headcount_mid = uuid.uuid4()   # clean

        persona = types.SimpleNamespace(
            id=uuid.uuid4(), included_measure_ids=[str(headcount_mid)],
        )

        kpi_id = uuid.uuid4()
        payroll = _kpi_latest("Payroll KPI")
        payroll.kpi_id = kpi_id

        # DEPLOYED definition reads the restricted measure.
        deployed_shape = types.SimpleNamespace(
            # With a pinned shape the handler resolves measure names from it,
            # not from the database — so no name lookup is queued below.
            measures=[
                types.SimpleNamespace(id=salary_mid, name="Salary"),
                types.SimpleNamespace(id=headcount_mid, name="Headcount"),
            ],
            uda_column_ref_rows=[], columns_by_id={},
            kpi_rows=[{
                "id": str(kpi_id), "name": "Payroll KPI",
                "expression": 'measure("Salary")', "parent_kpi_id": None,
                "value_measure_id": None, "goal_measure_id": None,
                "target_measure_id": None,
            }],
        )

        async def _authority(*_a, **_kw):
            return SnapshotAuthority.DEPLOYED, deployed_shape

        monkeypatch.setattr('src.semantic.snapshot_resolver.resolve_snapshot_authority', _authority)

        _patch_owner_kpi_listing(monkeypatch, [])
        db = _StatefulDB([
            _ScalarsResult([], scalar=_fake_model(model_id)),
            # The LIVE row the join returns reads the CLEAN measure — this is
            # the draft edit that used to decide the outcome.
            _ScalarsResult([(payroll, _kpi_def(expression='measure("Headcount")'))]),
            _ScalarsResult([]),  # persona tag restrictions: none
        ])

        resp = await _handle_kpi_table_query(
            db, model_id, _make_logical_query(model_id),
            persona=persona, user_identity="u@t.com", tenant_id="acme",
        )

        assert [r["kpi_name"] for r in resp.rows] == [], (
            "the DEPLOYED definition reads a measure outside the persona scope, "
            "so the served value must be withheld — authorising the clean draft "
            "definition instead is the Bug-9490 F1 bypass"
        )

    @pytest.mark.asyncio
    async def test_a_kpi_absent_from_the_deployment_is_withheld(self, monkeypatch):
        """No deployed definition means nothing authoritative to check against."""
        from src.api import routes as routes_mod
        from src.api.routes import _handle_kpi_table_query
        from src.semantic.snapshot_resolver import SnapshotAuthority

        _patch_observation(monkeypatch)
        model_id = str(uuid.uuid4())
        headcount_mid = uuid.uuid4()
        persona = types.SimpleNamespace(
            id=uuid.uuid4(), included_measure_ids=[str(headcount_mid)],
        )

        ghost = _kpi_latest("Draft Only KPI")
        ghost.kpi_id = uuid.uuid4()

        deployed_shape = types.SimpleNamespace(
            measures=[types.SimpleNamespace(id=headcount_mid, name="Headcount")],
            uda_column_ref_rows=[], columns_by_id={}, kpi_rows=[],
        )

        async def _authority(*_a, **_kw):
            return SnapshotAuthority.DEPLOYED, deployed_shape

        monkeypatch.setattr('src.semantic.snapshot_resolver.resolve_snapshot_authority', _authority)

        db = _StatefulDB([
            _ScalarsResult([], scalar=_fake_model(model_id)),
            _ScalarsResult([(ghost, _kpi_def(expression='measure("Headcount")'))]),
            _ScalarsResult([]),
        ])

        resp = await _handle_kpi_table_query(
            db, model_id, _make_logical_query(model_id),
            persona=persona, user_identity="u@t.com", tenant_id="acme",
        )
        assert [r["kpi_name"] for r in resp.rows] == []

    @pytest.mark.asyncio
    async def test_unrestricted_persona_still_receives_its_scorecard(
        self, monkeypatch,
    ):
        """Owner's 14.4b verdict admits an unrestricted persona's scorecard."""
        from src.api import routes as routes_mod
        from src.api.routes import _handle_kpi_table_query
        from src.semantic.snapshot_resolver import SnapshotAuthority

        _patch_observation(monkeypatch)
        model_id = str(uuid.uuid4())
        kpi_id = uuid.uuid4()
        row = _kpi_latest("Revenue KPI")
        row.kpi_id = kpi_id
        _patch_owner_kpi_listing(monkeypatch, [kpi_id])

        persona = types.SimpleNamespace(id=uuid.uuid4(), included_measure_ids=[])

        deployed_shape = types.SimpleNamespace(
            measures=[], uda_column_ref_rows=[], columns_by_id={},
            kpi_rows=[{
                "id": str(kpi_id), "name": "Revenue KPI", "expression": None,
                "parent_kpi_id": None, "value_measure_id": None,
                "goal_measure_id": None, "target_measure_id": None,
            }],
        )

        async def _authority(*_a, **_kw):
            return SnapshotAuthority.DEPLOYED, deployed_shape

        monkeypatch.setattr('src.semantic.snapshot_resolver.resolve_snapshot_authority', _authority)

        db = _StatefulDB([
            _ScalarsResult([], scalar=_fake_model(model_id)),
            _ScalarsResult([(row, _kpi_def())]),
            _ScalarsResult([]),  # persona tag restrictions: none
        ])

        resp = await _handle_kpi_table_query(
            db, model_id, _make_logical_query(model_id),
            persona=persona, user_identity="u@t.com", tenant_id="acme",
        )
        assert [r["kpi_name"] for r in resp.rows] == ["Revenue KPI"], (
            "an unrestricted persona received an empty scorecard"
        )


class TestKpiSingleDeploymentAuthority:
    """Consolidation (review 1B/1C) — ONE deployment authority per request.

    The handler used to decide deployment three separate times: the value query
    joined live ``Model.deploy_epoch``, the security shape was resolved only
    when a persona happened to exist, and the served names came from an
    independent ``ModelVersion`` reload. Nothing tied the three to one moment,
    so a deploy landing mid-request could pair a value evaluated under the NEW
    definition with lineage and metadata from the OLD one.

    These guard the property that replaced it: deployment state is captured
    once, and every consumer derives from that single capture.
    """

    class _RecordingDB(_StatefulDB):
        """``_StatefulDB`` that keeps the text of every statement executed."""

        def __init__(self, results):
            super().__init__(results)
            self.statements: list[str] = []

        async def execute(self, stmt, *a, **kw):
            self.statements.append(str(stmt))
            return await super().execute(stmt, *a, **kw)

    @pytest.mark.asyncio
    async def test_deployment_state_is_read_exactly_once(self, monkeypatch):
        """One model load and one authority resolution for the whole request.

        A second read of either is a second point in time, which is the defect
        this consolidation removed.
        """
        from src.api import routes as routes_mod
        from src.api.routes import _handle_kpi_table_query
        from src.semantic.snapshot_resolver import SnapshotAuthority

        _patch_observation(monkeypatch)
        model_id = str(uuid.uuid4())
        latest = _kpi_latest("Revenue KPI")
        shape = _deployed_shape(kpi_rows=[_deploy_row(latest)])

        calls = {"authority": 0}

        async def _authority(_model, _db):
            calls["authority"] += 1
            return SnapshotAuthority.DEPLOYED, shape

        monkeypatch.setattr('src.semantic.snapshot_resolver.resolve_snapshot_authority', _authority)

        _patch_owner_kpi_listing(monkeypatch, [latest.kpi_id])
        db = self._RecordingDB([
            _ScalarsResult([], scalar=_fake_model(model_id)),
            _ScalarsResult([(latest, _kpi_def())]),
        ])

        resp = await _handle_kpi_table_query(
            db, model_id, _make_logical_query(model_id),
            persona=None, user_identity="u@t.com", tenant_id="acme",
        )

        assert [r["kpi_name"] for r in resp.rows] == ["Revenue KPI"]
        assert calls["authority"] == 1, (
            "the deployment authority must be resolved once per request"
        )
        model_reads = [t for t in db.statements if "FROM models " in t]
        assert len(model_reads) == 1, (
            f"expected exactly one model load, got {len(model_reads)}: {db.statements}"
        )

    @pytest.mark.asyncio
    async def test_value_query_pins_the_captured_epoch_without_rereading_it(
        self, monkeypatch,
    ):
        """The value query filters on the CAPTURED epoch, not a fresh join.

        Joining ``Model`` re-read deployment state at statement time, so a
        deploy landing between the capture and the value fetch could hand back
        a value from one deployment to be authorised against another's lineage.
        """
        from src.api.routes import _handle_kpi_table_query

        _patch_observation(monkeypatch)
        model_id = str(uuid.uuid4())
        latest = _kpi_latest("Revenue KPI")
        _patch_authority(monkeypatch, _deployed_shape(
            kpi_rows=[_deploy_row(latest)],
        ))

        db = self._RecordingDB([
            _ScalarsResult([], scalar=_fake_model(model_id, deploy_epoch=7)),
            _ScalarsResult([(latest, _kpi_def())]),
        ])

        await _handle_kpi_table_query(
            db, model_id, _make_logical_query(model_id),
            persona=None, user_identity="u@t.com", tenant_id="acme",
        )

        value_queries = [t for t in db.statements if "kpi_latest" in t]
        assert len(value_queries) == 1, db.statements
        value_query = value_queries[0]
        assert "evaluated_for_epoch" in value_query, (
            "the served value must be pinned to a deploy epoch"
        )
        assert "FROM models " not in value_query and "JOIN models " not in value_query, (
            "the value query must use the captured epoch, not re-read the "
            f"model's deployment state: {value_query}"
        )

    @pytest.mark.asyncio
    async def test_undeployed_model_serves_nothing(self, monkeypatch):
        """No deploy pointer means no captured version, so no rows are served
        even if stale ``kpi_latest`` rows survive an undeploy."""
        from src.api.routes import _handle_kpi_table_query

        _patch_observation(monkeypatch)
        model_id = str(uuid.uuid4())
        latest = _kpi_latest("Stale KPI")
        _patch_authority(monkeypatch, None)  # UNDEPLOYED

        db = _StatefulDB([
            _ScalarsResult([], scalar=_fake_model(
                model_id, deployed_version_id=None,
            )),
            _ScalarsResult([(latest, _kpi_def())]),
        ])

        resp = await _handle_kpi_table_query(
            db, model_id, _make_logical_query(model_id),
            persona=None, user_identity="u@t.com", tenant_id="acme",
        )
        assert resp.rows == []

    @pytest.mark.asyncio
    async def test_unreadable_deployment_snapshot_returns_typed_conflict(
        self, monkeypatch,
    ):
        """A deployed model whose snapshot cannot be read is NOT 'undeployed'.

        Serving it would fall back to live draft metadata. It is refused, and —
        unlike before this consolidation — the check runs for every row-serving
        caller, not only when a persona happens to be bound.
        """
        from fastapi import HTTPException
        from src.api import routes as routes_mod
        from src.api.routes import _handle_kpi_table_query
        from src.semantic.snapshot_resolver import SnapshotAuthority

        _patch_observation(monkeypatch)
        model_id = str(uuid.uuid4())

        async def _authority(_model, _db):
            return SnapshotAuthority.DEPLOYED_SNAPSHOT_INVALID, None

        monkeypatch.setattr('src.semantic.snapshot_resolver.resolve_snapshot_authority', _authority)

        db = _StatefulDB([
            _ScalarsResult([], scalar=_fake_model(model_id)),
        ])

        with pytest.raises(HTTPException) as exc_info:
            await _handle_kpi_table_query(
                db, model_id, _make_logical_query(model_id),
                persona=None, user_identity="u@t.com", tenant_id="acme",
            )
        assert exc_info.value.status_code == 409
        assert exc_info.value.detail["error_code"] == "DEPLOYED_SNAPSHOT_INVALID"

    @pytest.mark.asyncio
    async def test_missing_deploy_epoch_serves_nothing(self, monkeypatch):
        """A deployed model with no epoch stamp must serve no rows.

        The value predicate compares the CAPTURED epoch, and ``column == None``
        compiles to ``IS NULL`` — which MATCHES every unstamped legacy
        ``kpi_latest`` row rather than rejecting it. The join this replaced
        failed closed on that case for free, because SQL ``NULL = NULL`` is not
        true, so the capture has to refuse it explicitly.
        """
        from src.api.routes import _handle_kpi_table_query

        _patch_observation(monkeypatch)
        model_id = str(uuid.uuid4())
        latest = _kpi_latest("Unstamped KPI")
        _patch_authority(monkeypatch, _deployed_shape(
            kpi_rows=[_deploy_row(latest)],
        ))

        db = self._RecordingDB([
            _ScalarsResult([], scalar=_fake_model(model_id, deploy_epoch=None)),
            # Queued but must never be consumed: the epoch check comes first.
            _ScalarsResult([(latest, _kpi_def())]),
        ])

        resp = await _handle_kpi_table_query(
            db, model_id, _make_logical_query(model_id),
            persona=None, user_identity="u@t.com", tenant_id="acme",
        )

        assert resp.rows == []
        assert not [t for t in db.statements if "kpi_latest" in t], (
            "no value query should be issued when the epoch cannot be pinned"
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("mode,owner_status", [
    ("requested", 200), ("requested", 422), ("requested", 503),
    ("default_filters", 200), ("rls", 200), ("automatic_rls", 200), ("omitted", 200),
    ("actual_denial", 200), ("mixed_denial", 200), ("selected_denial", 200),
    ("implicit_group", 200), ("implicit_group_empty", 200),
    ("precise", 200), ("statement", 200), ("empty", 200), ("compile_error", 503),
    ("placeholder", 200), ("timestamp_groups", 200), ("owner_empty", 200),
    ("listing_unavailable", 200), ("listing_malformed", 200),
])
async def test_scoped_kpi_virtual_table_uses_live_owner_without_reading_global_values(monkeypatch, mode, owner_status):
    """Bug-13230 and Bug-14068: the live owner supplies scoped scorecard values."""
    import src.api.query_success_log as qr_query_success_log

    import json
    import uuid
    import httpx
    from types import SimpleNamespace
    from fastapi import HTTPException
    from src.api import routes
    model_id, project_id, version_id, kpi_id = [uuid.uuid4() for _ in range(4)]
    model = SimpleNamespace(id=model_id, project_id=project_id, deployed_version_id=version_id, deploy_epoch=3)
    db = AsyncMock()
    async def metadata_only(stmt):
        # A scoped value must never come from the global historical artifact.
        entities = {item["entity"] for item in stmt.column_descriptions}
        assert entities == {routes.Model}, "A scoped request attempted a global value read"
        return SimpleNamespace(scalar_one_or_none=lambda: model)
    db.execute.side_effect = metadata_only
    implicit_group = mode in {"implicit_group", "implicit_group_empty"}
    definitions = [{'id': str(kpi_id), 'name': 'Revenue'}]
    if mode == "omitted":
        definitions.append({'id': str(uuid.uuid4()), 'name': 'Restricted KPI'})
    elif mode in {"empty", "implicit_group_empty"}:
        definitions = []
    elif mode == "statement":
        definitions.extend([{'id': str(uuid.uuid4()), 'name': 'High'}, {'id': str(uuid.uuid4()), 'name': 'Low'}])
    elif mode == "placeholder":
        definitions.extend([{'id': str(uuid.uuid4()), 'name': 'Restricted KPI'},
                            {'id': str(uuid.uuid4()), 'name': 'Nullable KPI'}])
    elif mode == "timestamp_groups":
        definitions.append({'id': str(uuid.uuid4()), 'name': 'Cost'})
    elif mode in {"mixed_denial", "selected_denial"}:
        definitions.append({"id": str(uuid.uuid4()), "name": "Orders"})
    visible_definitions = [row for row in definitions if row['name'] != 'Restricted KPI']
    if mode == "owner_empty":
        visible_definitions = []
    fact_groups = [{"id": str(uuid.uuid4())}] if implicit_group else []
    shape = SimpleNamespace(kpi_rows=definitions, fact_groups=fact_groups)
    monkeypatch.setattr('src.semantic.snapshot_resolver.resolve_snapshot_authority', AsyncMock(
        return_value=(routes.SnapshotAuthority.DEPLOYED, shape),
    ))
    observed = []
    async def observe(_db, **kwargs):
        observed.append(kwargs)
    monkeypatch.setattr(qr_query_success_log, "record_query_success", observe)
    requests = []
    value = D("9007199254740993.125") if mode == "precise" else 42.0
    target = value if mode == "precise" else 50.0
    trend = value if mode == "precise" else None
    evaluated_at = datetime(2026, 11, 6, tzinfo=timezone.utc)
    def owner(request):
        from shared.schemas.pydantic_models import KPIBatchResponse, KPIEvaluateResponse
        requests.append(request)
        if request.method == "GET":
            if mode == "listing_unavailable":
                return httpx.Response(503)
            if mode == "listing_malformed":
                return httpx.Response(200, json={"items": []})
            return httpx.Response(200, json=visible_definitions)
        results = [KPIEvaluateResponse(kpi_id=str(kpi_id), value=value, target=target, evaluated_at=evaluated_at,
            formatted_value="42", status=0, status_label="Near target", trend_pct=trend)]
        if mode == "statement":
            results = [KPIEvaluateResponse(kpi_id=row["id"], value=amount)
                       for row, amount in zip(definitions, (100, 250, 1))]
        elif mode == "placeholder":
            results = [
                KPIEvaluateResponse(kpi_id=kpi_id, withheld=True),
                KPIEvaluateResponse(kpi_id=definitions[2]["id"], value=None),
            ]
        elif mode == "timestamp_groups":
            results.append(KPIEvaluateResponse(kpi_id=definitions[1]["id"], value=12, evaluated_at=evaluated_at))
        elif mode == "actual_denial":
            results = [KPIEvaluateResponse(kpi_id=kpi_id, row_security_restricted=True)]
        elif mode in {"mixed_denial", "selected_denial"}:
            results[0].security_rules_applied = ["revenue-policy"]
            results.append(KPIEvaluateResponse(kpi_id=definitions[1]["id"], row_security_restricted=True))
        return httpx.Response(owner_status, content=KPIBatchResponse(results=results).model_dump_json())
    from shared.config import bootstrap
    monkeypatch.setitem(bootstrap._SNAPSHOT, "query.kpi_inventory_timeout_seconds", 7)
    monkeypatch.setitem(bootstrap._SNAPSHOT, "query.kpi_batch_timeout_seconds", 89)
    real_client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real_client(transport=httpx.MockTransport(owner), **kw))
    scope = routes.ExecuteRequest(model_id=str(model_id), raw_query='SELECT * FROM "Sales$KPIs"',
        fact_group_id=str(uuid.uuid4()), model_fact_groups={"operand": str(uuid.uuid4())},
        model_personas={"operand": str(uuid.uuid4())})
    if mode == "statement":
        scope.raw_query = ('SELECT kpi_name, value + 1 AS adjusted FROM "Sales$KPIs" '
                           'WHERE value > 10 ORDER BY value DESC LIMIT 1 OFFSET 1')
    elif mode == "placeholder":
        scope.raw_query = 'SELECT kpi_name, value FROM "Sales$KPIs" ORDER BY kpi_name'
    elif mode in {"owner_empty", "implicit_group_empty"}:
        scope.raw_query = 'SELECT COUNT(*) AS total FROM "Sales$KPIs"'
    elif mode == "timestamp_groups":
        scope.raw_query = (
            'SELECT evaluated_at, COUNT(*) AS total FROM "Sales$KPIs" '
            "WHERE evaluated_at < '2026-11-07T00:00:00Z' GROUP BY evaluated_at"
        )
    elif mode == "selected_denial":
        scope.raw_query = 'SELECT kpi_name, value FROM "Sales$KPIs" WHERE kpi_name = \'Orders\''
    logical = routes._parse(scope)
    persona = SimpleNamespace(id=uuid.uuid4(), default_filters={"region": "EU"})
    principal = None
    if implicit_group:
        persona.default_filters = {}
    if mode in {"rls", "automatic_rls", "compile_error", "actual_denial", "mixed_denial", "selected_denial"}:
        principal = SimpleNamespace(user_identity="caller")
        _patch_rls(monkeypatch, active=True, raises=mode == "compile_error")
        persona.default_filters = {}
        if mode == "automatic_rls":
            persona = None
    context = {"query_scope": scope} if mode == "requested" else {}
    if mode == "statement":
        context["server_row_cap"] = 1
    if owner_status != 200 or mode in {"listing_unavailable", "listing_malformed"}:
        with pytest.raises(HTTPException) as refused:
            await routes._handle_kpi_table_query(db, str(model_id), logical,
                persona=persona, principal=principal, bearer="current-bearer", **context)
        assert refused.value.status_code == (owner_status if owner_status != 200 else 503)
        assert not observed
        if mode in {"listing_unavailable", "listing_malformed"}:
            assert refused.value.detail["sqlstate"] == "58000"
            assert [request.method for request in requests] == ["GET"]
            return
    else:
        answer = await routes._handle_kpi_table_query(db, str(model_id), logical,
            persona=persona, principal=principal, bearer="current-bearer", **context)
        if mode == "empty":
            assert answer.rows == [] and requests == []
            assert observed[0]["rows_returned"] == 0
            return
        if mode == "implicit_group_empty":
            assert answer.rows == [{"total": 0}] and requests == []
            assert observed[0]["rows_returned"] == 1
            return
        if mode == "statement":
            assert answer.rows == [{"kpi_name": "Revenue", "adjusted": D("101")}]
            assert observed[0]["rows_returned"] == 1
            assert [request.method for request in requests] == ["GET", "POST"]
            assert [req.extensions["timeout"]["read"] for req in requests] == [7, 89]
            return
        if mode == "placeholder":
            assert answer.rows == [{"kpi_name": "Nullable KPI", "value": None}]
        elif mode == "owner_empty":
            assert answer.rows == [{"total": 0}]
            assert [request.method for request in requests] == ["GET"]
            return
        elif mode == "timestamp_groups":
            assert len(answer.rows) == 1 and answer.rows[0]["total"] == 2
            assert datetime.fromisoformat(answer.rows[0]["evaluated_at"]) == evaluated_at
        elif mode in {"actual_denial", "selected_denial"}:
            denied_name = "Revenue" if mode == "actual_denial" else "Orders"
            assert [(row["kpi_name"], row["value"]) for row in answer.rows] == [(denied_name, None)]
            assert answer.security_rules_applied == ["__deny_all__"]
        elif mode == "mixed_denial":
            assert {row["kpi_name"]: row["value"] for row in answer.rows} == {"Revenue": 42, "Orders": None}
            assert answer.security_rules_applied == ["revenue-policy"]
        else:
            timestamp = answer.rows[0]["evaluated_at"]
            assert datetime.fromisoformat(timestamp) == evaluated_at
            assert answer.rows == [{"kpi_name": "Revenue", "value": value, "target": target,
                "formatted_value": "42", "status": 0, "status_label": "Near target",
                "trend_pct": trend, "evaluated_at": timestamp}]
        if mode in {"requested", "implicit_group"}:
            assert answer.kpi_artifact_skip_reason is None
        else:
            assert answer.kpi_artifact_skip_reason in {"rls_live", "default_filters_live"}
        if mode in {"rls", "automatic_rls"}:
            assert answer.security_rules_applied == []
        assert observed[0]["rows_returned"] == (2 if mode == "mixed_denial" else 1)
    request = requests[-1]
    assert request.url.path.endswith("/kpis/evaluate-batch")
    assert request.headers["authorization"] == "Bearer current-bearer"
    if persona is not None:
        assert request.url.params["persona_id"] == str(persona.id)
    else:
        assert "persona_id" not in request.url.params
    assert request.url.params["expected_deployed_version_id"] == str(version_id)
    assert request.url.params["expected_deploy_epoch"] == requests[0].url.params["expected_deploy_epoch"]
    if mode == "requested":
        for scoped_request in requests:
            assert scoped_request.url.params["fact_group_id"] == scope.fact_group_id
            assert scoped_request.url.params.get_list("model_fact_group") == [f"operand:{scope.model_fact_groups['operand']}"]
            assert scoped_request.url.params.get_list("model_persona") == [f"operand:{scope.model_personas['operand']}"]
    assert [request.method for request in requests] == ["GET", "POST"]
    assert requests[0].headers["authorization"] == "Bearer current-bearer"
    assert json.loads(request.content) == {"kpi_ids": [row["id"] for row in visible_definitions], "session_vars": scope.session_vars if mode == "requested" else {}}


@pytest.mark.asyncio
@pytest.mark.parametrize("protocol", ["jdbc", "mcp"])
@pytest.mark.parametrize("session_vars", [{"app.region": "EU"}, {"app.region": ""}])
async def test_kpi_table_refuses_parameter_context_before_any_read(monkeypatch, protocol, session_vars):
    """Bug-11744: every channel reaches the same fail-closed KPI owner."""
    from fastapi import HTTPException
    from src.api import routes
    import httpx
    from src.parsing.sql_parser import parse_sql_to_ir

    db = AsyncMock()
    scope = routes.ExecuteRequest(model_id="model", protocol=protocol,
        raw_query='SELECT * FROM "Sales$KPIs"', session_vars=session_vars)
    owner_client = MagicMock(side_effect=AssertionError("No live KPI read may start"))
    monkeypatch.setattr(httpx, "AsyncClient", owner_client)
    with pytest.raises(HTTPException) as denied:
        await routes._handle_kpi_table_query(
            db, "model", parse_sql_to_ir(scope.raw_query, "model"), query_scope=scope,
        )
    assert denied.value.status_code == 403
    assert denied.value.detail == (
        "$KPIs cannot be queried through JDBC in a session-variable "
        "context, because cached KPI rows cannot apply a SET app.* filter "
        "at read time. RESET the session variable, or query the "
        "underlying measure instead."
    )
    db.execute.assert_not_awaited()
    owner_client.assert_not_called()


@pytest.mark.parametrize(("set_sql", "expected"), [
    ('SELECT 16777217::INTEGER AS x FROM "m$KPIs" EXCEPT SELECT 16777216::INTEGER AS x FROM "m$KPIs" INTERSECT SELECT 0::REAL AS x FROM "m$KPIs"', [[16777216.0]]),
    ('SELECT 1 AS x FROM "m$KPIs" INTERSECT SELECT 1 AS x FROM "m$KPIs" EXCEPT SELECT 2 AS x FROM "m$KPIs"', [[1]]),
    ('(SELECT 1 AS x FROM "m$KPIs" EXCEPT SELECT 2 AS x FROM "m$KPIs") INTERSECT SELECT 2 AS x FROM "m$KPIs"', []),
    ('SELECT 1 AS x FROM "m$KPIs" UNION ALL SELECT 2 AS x FROM "m$KPIs" INTERSECT SELECT 2 AS x FROM "m$KPIs" ORDER BY x DESC LIMIT 1', [[2]]),
    ('(SELECT 2 AS x FROM "m$KPIs" UNION SELECT 1 AS x FROM "m$KPIs" ORDER BY x LIMIT 1) INTERSECT SELECT 2 AS x FROM "m$KPIs"', []),
    ('SELECT 1 AS x FROM "m$KPIs" UNION ALL SELECT 1 AS x FROM "m$KPIs" INTERSECT SELECT 1 AS x FROM "m$KPIs"', [[1], [1]]),
])
def test_scorecard_sets_preserve_postgres_precedence_and_query_boundaries(set_sql, expected):
    """Bug-12827: grouping determines membership, coercion and final limits."""
    from shared.semantic.kpi_rowset import evaluate_kpi_query

    _, rows, error = evaluate_kpi_query(
        f'SELECT x FROM ({set_sql}) s ORDER BY x', ["kpi_name"], [["one"]],
    )
    assert error is None
    assert rows == expected
