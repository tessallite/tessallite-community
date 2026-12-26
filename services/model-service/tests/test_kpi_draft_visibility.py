"""F-017-12 / Bug-8728: KPI draft visibility follows the caller's EFFECTIVE
project/model binding (``caller_has_role``), not the coarse token role.

This is the guard the F-017-12 fix terminates in — it does NOT use the
``kpi_effective_role`` shim other KPI unit tests apply. Instead it patches
``caller_has_role`` per test to a binding-specific decision and proves:

  * a MEMBER token with a modeler BINDING sees drafts (token role alone would
    have hidden them — the pre-fix bug), and
  * a coarse ADMIN token with a restrictive binding does NOT see drafts.

Mirrors ``test_named_sets_draft_visibility`` (the sibling that already migrated
to ``caller_has_role``).
"""
from __future__ import annotations

import types
import uuid
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from fastapi import HTTPException
from src.api.kpis import _KpiBindProof, _ensure_kpi_model_scope
from src.auth.middleware import CurrentUser, get_current_user
from src.main import app

from .conftest import (
    NOW,
    TEST_MODEL_ID,
    TEST_PROJECT_ID,
    TEST_TENANT,
    async_gen_from,
    make_mock_db,
)
from .result_fakes import FakeScalarResult

# NOTE: deliberately NOT using the kpi_effective_role shim here — this file
# exercises the real caller_has_role wiring, patched per test.
pytestmark = pytest.mark.unit

PREFIX = f"/api/v1/projects/{TEST_PROJECT_ID}/models/{TEST_MODEL_ID}/kpis"


class _ScalarResult:
    def __init__(self, items):
        self._items = items

    def scalars(self):
        return FakeScalarResult(self._items)

    def all(self):
        return list(self._items)


def _draft_kpi(name: str = "Draft KPI") -> types.SimpleNamespace:
    return types.SimpleNamespace(
        id=uuid.uuid4(),
        model_id=TEST_MODEL_ID,
        project_id=TEST_PROJECT_ID,
        name=name,
        display_name=name,
        description=None,
        display_folder=None,
        value_measure_id=None,
        goal_measure_id=None,
        status_expression=None,
        status_graphic="Traffic Light",
        trend_graphic="Standard Arrow",
        weight=1.0,
        parent_kpi_id=None,
        certification_status="draft",
        owner_user_id=None,
        created_at=NOW,
        updated_at=NOW,
        expression=None,
        kpi_type=None,
        calc_agg_mode="automatic",
        inner_agg=None,
        inner_grain=None,
        outer_agg=None,
        at_grain=None,
        non_additive_agg=None,
        carry_forward=False,
        target_type=None,
        target_value=None,
        target_measure_id=None,
        target_expression=None,
        target_period=None,
        direction="higher_is_better",
        presentation_type=None,
        presentation_meta=None,
        trend_period="month",
        trend_threshold=0.01,
        trend_sparkline_periods=12,
        format_token=None,
        format_custom=None,
        unit_label=None,
        null_display_value="N/A",
        indicator_type=None,
        time_dimension_id=None,
        snapshot_frequency=None,
        snapshot_retention=None,
        created_by=None,
        is_deployed=False,
        deployed_at=None,
        evaluation_order=None,
        replacement_id=None,
    )


def _make_user(role: str) -> CurrentUser:
    return CurrentUser(
        user_id="user@example.com",
        tenant_id=TEST_TENANT,
        email="user@example.com",
        role=role,
    )


@pytest.fixture(autouse=True)
def _clear_overrides():
    yield
    app.dependency_overrides.pop(get_current_user, None)


class TestListDraftVisibilityUsesBinding:
    @pytest.mark.asyncio
    async def test_member_token_with_modeler_binding_sees_drafts(self, client):
        # A MEMBER token — under the pre-fix coarse-role gate this caller was
        # NOT privileged and drafts were hidden. With the effective binding
        # (caller_has_role -> True) the modeller sees the draft.
        member = _make_user(role="member")
        app.dependency_overrides[get_current_user] = lambda: member
        db = make_mock_db()
        db.execute = AsyncMock(return_value=_ScalarResult([_draft_kpi()]))

        with (
            patch("src.api.kpis.ensure_model_in_project", new=AsyncMock()),
            patch("src.api.kpis.get_tenant_db", async_gen_from(db)),
            patch(
                "src.api.kpis.caller_has_role", new=AsyncMock(return_value=True)
            ) as has_role,
            patch(
                "src.api.kpis.resolve_effective_persona",
                new=AsyncMock(return_value=None),
            ),
        ):
            resp = await client.get(PREFIX)

        assert resp.status_code == 200
        assert [row["name"] for row in resp.json()] == ["Draft KPI"]
        # The gate consulted the EFFECTIVE binding with the modeler threshold.
        has_role.assert_awaited_once_with(
            db, member, TEST_PROJECT_ID, "modeler", TEST_MODEL_ID,
        )

    @pytest.mark.asyncio
    async def test_persona_list_of_undeployed_model_says_to_deploy_it(self, client, monkeypatch):
        """Bug-19453: the router refuses to bind a model that was never deployed.
        The list repeats that reason instead of reporting an outage."""
        from src.api import kpis, named_set_visibility

        app.dependency_overrides[get_current_user] = lambda: _make_user(role="member")
        draft = _draft_kpi()
        model = types.SimpleNamespace(id=TEST_MODEL_ID, deployed_version_id=None, deploy_epoch=0)
        db = make_mock_db()
        db.execute = AsyncMock(return_value=_ScalarResult([draft]))
        db.get = AsyncMock(return_value=model)
        reason = 'Model "Sales" is not deployed; click Deploy in the Model Builder.'
        real_client = httpx.AsyncClient
        monkeypatch.setattr(named_set_visibility.httpx, "AsyncClient", lambda **kw: real_client(
            **kw, transport=httpx.MockTransport(lambda _: httpx.Response(409, json={"detail": reason})),
        ))
        for name, value in {
            "get_tenant_db": async_gen_from(db),
            "caller_has_role": AsyncMock(return_value=True),
            "resolve_effective_persona": AsyncMock(return_value=types.SimpleNamespace(id=uuid.uuid4())),
            "_kpi_visibility_rows": AsyncMock(return_value=({draft.id: draft}, [], None)),
            "_kpi_policy_fingerprint": AsyncMock(return_value="policy"),
            "_kpi_bind_proof": AsyncMock(return_value=_KpiBindProof(None, ("SELECT 1",), None)),
        }.items():
            monkeypatch.setattr(kpis, name, value)

        resp = await client.get(PREFIX)

        assert (resp.status_code, resp.json()["detail"]) == (409, reason)

    @pytest.mark.asyncio
    async def test_restrictive_binding_hides_drafts_despite_admin_token(self, client):
        # A coarse ADMIN token whose effective binding is restrictive
        # (caller_has_role -> False) must have drafts filtered out in SQL.
        admin = _make_user(role="admin")
        app.dependency_overrides[get_current_user] = lambda: admin
        db = make_mock_db()
        db.execute = AsyncMock(return_value=_ScalarResult([]))

        with (
            patch("src.api.kpis.ensure_model_in_project", new=AsyncMock()),
            patch("src.api.kpis.get_tenant_db", async_gen_from(db)),
            patch(
                "src.api.kpis.caller_has_role", new=AsyncMock(return_value=False)
            ),
            patch(
                "src.api.kpis.resolve_effective_persona",
                new=AsyncMock(return_value=None),
            ),
            patch("src.api.kpis.resolve_served_kpis", new=AsyncMock(return_value=([], []))) as resolve,
            patch("src.api.kpis._kpi_visibility_rows", new=AsyncMock(return_value=({}, [], None))),
        ):
            resp = await client.get(PREFIX)

        assert resp.status_code == 200
        assert resp.json() == []
        resolve.assert_awaited_once()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("targeted", [False, True])
    async def test_deployed_list_uses_snapshot_after_live_edit_demotes_kpi(self, client, targeted):
        viewer = _make_user(role="viewer")
        app.dependency_overrides[get_current_user] = lambda: viewer
        live = _draft_kpi("Certified KPI")
        live.certification_status = "draft"  # definition edit demoted live row
        live.is_deployed = True  # ordinary edit does not unpublish a KPI
        served = types.SimpleNamespace(**vars(live))
        served.certification_status = "certified"
        served.is_deployed = True
        live.name = "Draft rename"
        other = _draft_kpi("Other")
        other.is_deployed = True
        other.certification_status = "certified"
        model = types.SimpleNamespace(
            project_id=TEST_PROJECT_ID, deployed_version_id=uuid.uuid4(),
        )
        db = make_mock_db()
        db.execute = AsyncMock(return_value=_ScalarResult([live, other]))
        db.get = AsyncMock(return_value=model)
        with (
            patch("src.api.kpis._deployed_kpi_measures", new=AsyncMock(return_value={})),
            patch("src.api.kpis.get_tenant_db", async_gen_from(db)),
            patch("src.api.kpis.caller_has_role", new=AsyncMock(return_value=False)),
            patch("src.api.kpis.resolve_served_kpis", new=AsyncMock(
                return_value=([types.SimpleNamespace(kpi=k) for k in (served, other)], []),
            )),
            patch("src.api.kpis.resolve_effective_persona", new=AsyncMock(return_value=None)),
            patch("src.api.kpis._kpi_visibility_rows", new=AsyncMock(
                return_value=({served.id: served, other.id: other}, [], None),
            )),
            patch("src.api.kpis.deployed_kpi_ids_by_name", new=AsyncMock(return_value={served.id})),
            patch("src.api.kpis._kpi_bind_proof", new=AsyncMock(return_value=_KpiBindProof(True, (), None))) as probe,
        ):
            params = {"deployed_only": "true"}
            if targeted:
                params["exact_name"] = served.name
            response = await client.get(PREFIX, params=params)
            expected = [served] if targeted else [served, other]
            assert {call.args[0].id for call in probe.await_args_list} == {k.id for k in expected}

        assert response.status_code == 200
        assert [row["name"] for row in response.json()] == [k.name for k in expected]
        query = str(db.execute.await_args.args[0])
        where_clause = query.partition("WHERE")[2].partition("ORDER BY")[0]
        assert "certification_status" not in where_clause
        assert "is_deployed" not in where_clause

    @pytest.mark.asyncio
    @pytest.mark.parametrize("deployment_changed", [True, False])
    async def test_targeted_missing_kpi_enforces_deployment_admission_without_probing(
        self, client, deployment_changed,
    ):
        from src.api import kpis as kpi_api

        viewer = _make_user(role="viewer")
        app.dependency_overrides[get_current_user] = lambda: viewer
        pinned_version = uuid.uuid4()
        model_version = uuid.uuid4() if deployment_changed else pinned_version
        model = types.SimpleNamespace(
            project_id=TEST_PROJECT_ID,
            deployed_version_id=model_version,
            deploy_epoch=2 if deployment_changed else 1,
        )
        db = make_mock_db()
        db.get = AsyncMock(return_value=model)
        db.execute = AsyncMock(return_value=_ScalarResult([]))
        surface = {
            "model_id": str(TEST_MODEL_ID),
            "deployed_version_id": str(pinned_version),
            "persona_id": None,
            "fact_group_id": str(uuid.uuid4()),
            "measures": [],
            "dimensions": [],
            "hierarchies": [],
            "columns": [],
            "user_defined_attributes": [],
            "targets": [],
        }
        with (
            patch("src.api._field_surface.bound_field_surface", new=AsyncMock(return_value=surface)),
            patch("src.api.kpis.get_tenant_db", async_gen_from(db)),
            patch("src.api.kpis.caller_has_role", new=AsyncMock(return_value=False)),
            patch("src.api.kpis.deployed_kpi_ids_by_name", new=AsyncMock(return_value=set())),
            patch("src.api.kpis.resolve_served_kpis", new=AsyncMock(return_value=([], []))),
            patch("src.api.kpis.resolve_effective_persona", new=AsyncMock(return_value=None)),
            patch("src.api.kpis._kpi_visibility_rows", new=AsyncMock()) as visibility_rows,
            patch("src.api.kpis._kpi_bind_proof", new=AsyncMock()) as probe,
        ):
            response = await client.get(
                PREFIX,
                params={
                    "deployed_only": "true",
                    "exact_name": "MissingKpi",
                    "fact_group_id": surface["fact_group_id"],
                },
            )
        if deployment_changed:
            assert response.status_code == 409
            assert "changed" in response.json()["detail"].lower()
        else:
            assert response.status_code == 200
            assert response.json() == []
        visibility_rows.assert_not_awaited()
        probe.assert_not_awaited()
        assert kpi_api._kpi_query_scope.get() is None


    @pytest.mark.asyncio
    async def test_deployed_list_omits_unpublished_kpi_still_in_snapshot(self, client):
        viewer = _make_user(role="viewer")
        app.dependency_overrides[get_current_user] = lambda: viewer
        live = _draft_kpi("Certified KPI")
        live.certification_status = "draft"  # definition edit demoted live row
        live.is_deployed = False  # explicit unpublish; snapshot still contains the KPI
        served = types.SimpleNamespace(**vars(live))
        served.certification_status = "certified"
        served.is_deployed = False
        model = types.SimpleNamespace(
            project_id=TEST_PROJECT_ID, deployed_version_id=uuid.uuid4(),
        )
        db = make_mock_db()
        db.execute = AsyncMock(return_value=_ScalarResult([live]))
        db.get = AsyncMock(return_value=model)
        with (
            patch("src.api.kpis.get_tenant_db", async_gen_from(db)),
            patch("src.api.kpis.caller_has_role", new=AsyncMock(return_value=False)),
            patch("src.api.kpis.resolve_served_kpis", new=AsyncMock(
                return_value=([types.SimpleNamespace(kpi=served)], []),
            )),
            patch("src.api.kpis.resolve_effective_persona", new=AsyncMock(return_value=None)),
            patch("src.api.kpis._kpi_visibility_rows", new=AsyncMock(
                return_value=({served.id: served}, [], None),
            )),
            patch("src.api.kpis._kpi_bind_proof", new=AsyncMock(return_value=_KpiBindProof(True, (), None))),
        ):
            response = await client.get(PREFIX, params={"deployed_only": "true"})

        assert response.status_code == 200
        assert response.json() == []
        query = str(db.execute.await_args.args[0])
        where_clause = query.partition("WHERE")[2].partition("ORDER BY")[0]
        assert "certification_status" not in where_clause
        assert "is_deployed" not in where_clause


class TestGetDraftVisibilityUsesBinding:
    @pytest.mark.asyncio
    async def test_member_with_modeler_binding_can_get_draft(self, client):
        member = _make_user(role="member")
        app.dependency_overrides[get_current_user] = lambda: member
        draft = _draft_kpi()
        db = make_mock_db()
        db.get = AsyncMock(return_value=draft)

        with (
            patch("src.api.kpis.get_tenant_db", async_gen_from(db)),
            patch(
                "src.api.kpis.caller_has_role", new=AsyncMock(return_value=True)
            ) as has_role,
            patch(
                "src.api.kpis.resolve_effective_persona",
                new=AsyncMock(return_value=None),
            ),
        ):
            resp = await client.get(f"{PREFIX}/{draft.id}")

        assert resp.status_code == 200
        assert resp.json()["name"] == "Draft KPI"
        has_role.assert_awaited_once_with(
            db, member, TEST_PROJECT_ID, "modeler", TEST_MODEL_ID,
        )

    @pytest.mark.asyncio
    async def test_non_privileged_binding_cannot_get_draft(self, client):
        viewer = _make_user(role="admin")  # coarse admin, restrictive binding
        app.dependency_overrides[get_current_user] = lambda: viewer
        draft = _draft_kpi()
        db = make_mock_db()
        db.get = AsyncMock(return_value=draft)

        with (
            patch("src.api.kpis.get_tenant_db", async_gen_from(db)),
            patch(
                "src.api.kpis.caller_has_role", new=AsyncMock(return_value=False)
            ),
            patch(
                "src.api.kpis.resolve_effective_persona",
                new=AsyncMock(return_value=None),
            ),
        ):
            resp = await client.get(f"{PREFIX}/{draft.id}")

        assert resp.status_code == 404

    @pytest.mark.asyncio
    async def test_viewer_gets_deployed_detail_after_live_edit(self, client):
        viewer = _make_user(role="viewer")
        app.dependency_overrides[get_current_user] = lambda: viewer
        live = _draft_kpi("Revenue")
        # Definition edit demotes certification but retains publication until
        # model redeploy or explicit unpublish.
        live.certification_status = "draft"
        live.is_deployed = True
        live.expression = "measure('Revenue') * 2"
        served = types.SimpleNamespace(**vars(live))
        served.expression = "measure('Revenue')"
        child_measure = types.SimpleNamespace(
            measure_type="composite", semantic_program_id=uuid.uuid4(),
            cross_model_source_measure_id=uuid.uuid4(),
        )
        model = types.SimpleNamespace(
            project_id=TEST_PROJECT_ID, deployed_version_id=uuid.uuid4(),
        )
        db = make_mock_db()

        async def get_row(model_cls, _row_id):
            return live if model_cls.__name__ == "KPI" else model

        db.get = AsyncMock(side_effect=get_row)
        with (
            patch("src.api.kpis._deployed_kpi_measures", new=AsyncMock(return_value={})),
            patch("src.api.kpis.get_tenant_db", async_gen_from(db)),
            patch("src.api.kpis.caller_has_role", new=AsyncMock(return_value=False)),
            patch("src.api.kpis.resolve_effective_persona", new=AsyncMock(return_value=None)),
            patch("src.api.kpis._kpi_visibility_rows", new=AsyncMock(
                return_value=({live.id: served}, [child_measure], None),
            )),
            patch("src.api.kpis._kpi_binds_for_persona", new=AsyncMock(
                side_effect=[True, False, True],
            )) as bind,
        ):
            allowed_before = await client.get(f"{PREFIX}/{live.id}")
            denied = await client.get(f"{PREFIX}/{live.id}")
            allowed_after = await client.get(f"{PREFIX}/{live.id}")

        assert allowed_before.status_code == 200
        assert allowed_before.json()["expression"] is None
        assert allowed_before.json()["native_metadata"]["value_measure_name"] == "Revenue"
        assert denied.status_code == 404
        assert allowed_after.status_code == 200
        assert allowed_after.json()["expression"] is None
        assert allowed_after.json()["native_metadata"]["value_measure_name"] == "Revenue"
        assert all(call.kwargs["persona_id"] is None for call in bind.await_args_list)

    @pytest.mark.asyncio
    async def test_authorized_builder_gets_live_draft_detail(self, client):
        builder = _make_user(role="member")
        app.dependency_overrides[get_current_user] = lambda: builder
        live = _draft_kpi("Revenue draft")
        live.expression = "measure('Revenue') * 3"
        model = types.SimpleNamespace(
            project_id=TEST_PROJECT_ID, deployed_version_id=uuid.uuid4(),
        )
        db = make_mock_db()

        async def get_row(model_cls, _row_id):
            return live if model_cls.__name__ == "KPI" else model

        db.get = AsyncMock(side_effect=get_row)
        with (
            patch("src.api.kpis.get_tenant_db", async_gen_from(db)),
            patch("src.api.kpis.caller_has_role", new=AsyncMock(return_value=True)),
            patch("src.api.kpis.resolve_effective_persona", new=AsyncMock(return_value=None)),
            patch("src.api.kpis._kpi_visibility_rows", new=AsyncMock()) as resolver,
        ):
            response = await client.get(f"{PREFIX}/{live.id}")

        assert response.status_code == 200
        assert response.json()["expression"] == "measure('Revenue') * 3"
        resolver.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_authorized_builder_gets_live_certified_undeployed_detail(self, client):
        builder = _make_user(role="member")
        app.dependency_overrides[get_current_user] = lambda: builder
        live = _draft_kpi("Certified, not deployed")
        live.certification_status = "certified"
        live.expression = "measure('Revenue') * 3"
        db = make_mock_db()
        db.get = AsyncMock(return_value=live)

        with (
            patch("src.api.kpis.get_tenant_db", async_gen_from(db)),
            patch("src.api.kpis.caller_has_role", new=AsyncMock(return_value=True)),
            patch("src.api.kpis._kpi_visibility_rows", new=AsyncMock()) as resolver,
        ):
            response = await client.get(f"{PREFIX}/{live.id}")

        assert response.status_code == 200
        assert response.json()["expression"] == "measure('Revenue') * 3"
        resolver.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_viewer_cannot_get_snapshot_kpi_after_explicit_unpublish(self, client):
        viewer = _make_user(role="viewer")
        app.dependency_overrides[get_current_user] = lambda: viewer
        live = _draft_kpi("Revenue")
        live.certification_status = "draft"
        live.is_deployed = False
        served = types.SimpleNamespace(**vars(live))
        model = types.SimpleNamespace(
            project_id=TEST_PROJECT_ID, deployed_version_id=uuid.uuid4(),
        )
        db = make_mock_db()

        async def get_row(model_cls, _row_id):
            return live if model_cls.__name__ == "KPI" else model
        db.get = AsyncMock(side_effect=get_row)
        persona = types.SimpleNamespace(id=uuid.uuid4())
        with (
            patch("src.api.kpis.get_tenant_db", async_gen_from(db)),
            patch("src.api.kpis.caller_has_role", new=AsyncMock(return_value=False)),
            patch("src.api.kpis.resolve_effective_persona", new=AsyncMock(side_effect=[None, persona])),
            patch("src.api.kpis._kpi_visibility_rows", new=AsyncMock(
                return_value=({live.id: served}, [], None),
            )),
            patch("src.api.kpis._kpi_binds_for_persona", new=AsyncMock(return_value=True)) as bind,
        ):
            without_persona = await client.get(f"{PREFIX}/{live.id}")
            with_persona = await client.get(f"{PREFIX}/{live.id}?persona_id={persona.id}")
        assert without_persona.status_code == 404
        assert with_persona.status_code == 404
        bind.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_default_viewer_list_serves_pinned_published_draft_edit(self, client):
        viewer = _make_user(role="viewer")
        app.dependency_overrides[get_current_user] = lambda: viewer
        live = _draft_kpi("Revenue")
        live.certification_status = "draft"
        live.is_deployed = True
        live.expression = "measure('Revenue') * 2"
        served = types.SimpleNamespace(**vars(live))
        served.expression = "measure('Revenue')"
        model = types.SimpleNamespace(
            project_id=TEST_PROJECT_ID, deployed_version_id=uuid.uuid4(),
        )
        db = make_mock_db()
        db.execute = AsyncMock(return_value=_ScalarResult([live]))
        db.get = AsyncMock(return_value=model)
        with (
            patch("src.api.kpis._deployed_kpi_measures", new=AsyncMock(return_value={})),
            patch("src.api.kpis.get_tenant_db", async_gen_from(db)),
            patch("src.api.kpis.caller_has_role", new=AsyncMock(return_value=False)),
            patch("src.api.kpis.resolve_served_kpis", new=AsyncMock(
                return_value=([types.SimpleNamespace(kpi=served)], []),
            )),
            patch("src.api.kpis.resolve_effective_persona", new=AsyncMock(return_value=None)),
            patch("src.api.kpis._kpi_visibility_rows", new=AsyncMock(
                return_value=({served.id: served}, [], None),
            )),
            patch("src.api.kpis._kpi_bind_proof", new=AsyncMock(return_value=_KpiBindProof(True, (), None))),
        ):
            response = await client.get(PREFIX)
        assert response.status_code == 200
        assert response.json()[0]["expression"] is None
        assert response.json()[0]["native_metadata"]["value_measure_name"] == "Revenue"


class TestLaneBResourceBoundaries:
    @pytest.mark.asyncio
    async def test_default_viewer_list_does_not_enumerate_certified_unpublished_kpi(self, client):
        viewer = _make_user(role="viewer")
        app.dependency_overrides[get_current_user] = lambda: viewer
        live = _draft_kpi("Certified unpublished")
        live.certification_status = "certified"
        live.is_deployed = False
        served = types.SimpleNamespace(**vars(live))
        model = types.SimpleNamespace(
            project_id=TEST_PROJECT_ID, deployed_version_id=uuid.uuid4(),
        )
        db = make_mock_db()
        db.execute = AsyncMock(return_value=_ScalarResult([live]))
        db.get = AsyncMock(return_value=model)
        with (
            patch("src.api.kpis.get_tenant_db", async_gen_from(db)),
            patch("src.api.kpis.caller_has_role", new=AsyncMock(return_value=False)),
            patch("src.api.kpis.resolve_served_kpis", new=AsyncMock(
                return_value=([types.SimpleNamespace(kpi=served)], []),
            )) as resolve,
            patch("src.api.kpis.resolve_effective_persona", new=AsyncMock(return_value=None)),
            patch("src.api.kpis._kpi_visibility_rows", new=AsyncMock(
                return_value=({served.id: served}, [], None),
            )),
            patch("src.api.kpis._kpi_bind_proof", new=AsyncMock(return_value=_KpiBindProof(True, (), None))),
        ):
            response = await client.get(PREFIX)

        assert response.status_code == 200
        assert response.json() == []
        resolve.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_cross_project_model_denied_before_authorization_or_mutation(self):
        from src.api.kpis import ensure_model_in_project
        user = _make_user(role="modeler")
        db = make_mock_db()
        # A model with a different actual project must fail the canonical owner
        # check before model-role lookup; this shared router dependency runs
        # before mutation route bodies acquire locks or alter/audit/commit state.
        db.get = AsyncMock(return_value=types.SimpleNamespace(project_id=uuid.uuid4()))
        with (
            patch("src.api.kpis.get_tenant_db", async_gen_from(db)),
            patch("src.api.kpis.load_authorized_model", new=AsyncMock()) as authorize,
            pytest.raises(HTTPException) as exc,
        ):
            await _ensure_kpi_model_scope(
                project_id=TEST_PROJECT_ID, model_id=TEST_MODEL_ID,
                current_user=user,
            )
        assert exc.value.status_code == 404
        authorize.assert_not_awaited()
        db.commit.assert_not_awaited()
    @pytest.mark.asyncio
    async def test_historical_version_and_usage_reads_deny_hidden_kpi(self):
        from fastapi import HTTPException
        from src.api.kpis import list_kpi_usage, list_kpi_versions, report_kpi_usage
        user = _make_user(role="viewer")
        model = types.SimpleNamespace(project_id=TEST_PROJECT_ID)
        for route, extra in (
            (list_kpi_versions, {}),
            (list_kpi_usage, {}),
            (report_kpi_usage, {"body": None}),
        ):
            db = make_mock_db()
            db.get = AsyncMock(return_value=model)
            with (
                patch("src.api.kpis.get_tenant_db", async_gen_from(db)),
                patch("src.api.kpis.caller_has_role", new=AsyncMock(return_value=False)),
                patch("src.api.kpis._load_visible_kpi_or_404", new=AsyncMock(
                    side_effect=HTTPException(status_code=404, detail="KPI not found"),
                )) as visible,
                pytest.raises(HTTPException) as exc,
            ):
                await route(
                    model_id=TEST_MODEL_ID,
                    kpi_id=uuid.uuid4(), current_user=user, **extra,
                )
            assert exc.value.status_code == 404
            visible.assert_awaited_once()
            db.execute.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_builder_can_read_authoring_version_history(self):
        from src.api.kpis import list_kpi_versions
        builder = _make_user(role="member")
        model = types.SimpleNamespace(project_id=TEST_PROJECT_ID)
        kpi = _draft_kpi("Builder draft")
        db = make_mock_db()
        db.get = AsyncMock(side_effect=[model, model, kpi])
        definition = {"filters": [{"values": ["EMEA"]}]}
        stored = types.SimpleNamespace(
            id=uuid.uuid4(), version_number=1, changed_at=NOW,
            snapshot={"business_definition": definition},
        )
        db.execute = AsyncMock(return_value=_ScalarResult([stored]))
        with (
            patch("src.api.kpis.get_tenant_db", async_gen_from(db)),
            patch("src.api.kpis.caller_has_role", new=AsyncMock(return_value=True)),
        ):
            result = await list_kpi_versions(
                model_id=TEST_MODEL_ID, kpi_id=kpi.id, current_user=builder,
            )
        assert result[0].snapshot["business_definition"] == definition
        db.execute.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_viewer_history_returns_version_metadata_without_saved_definition(self):
        from src.api.kpis import list_kpi_versions
        viewer = _make_user(role="member")
        model = types.SimpleNamespace(project_id=TEST_PROJECT_ID)
        kpi = _draft_kpi("Published KPI")
        stored = types.SimpleNamespace(
            id=uuid.uuid4(), version_number=1, changed_at=NOW,
            changed_by="author@example.test",
            change_summary="Changed the private margin target",
            snapshot={
                "name": "Private historical KPI",
                "expression": "[Private margin]",
                "target_expression": "[Private target]",
                "business_definition": {"filters": [{"values": ["EMEA"]}]},
            },
        )
        db = make_mock_db()
        db.get = AsyncMock(return_value=model)
        db.execute = AsyncMock(return_value=_ScalarResult([stored]))
        with (
            patch("src.api.kpis.get_tenant_db", async_gen_from(db)),
            patch("src.api.kpis._load_visible_kpi_or_404", new=AsyncMock(return_value=kpi)),
            patch("src.api.kpis.caller_has_role", new=AsyncMock(return_value=False)),
        ):
            result = await list_kpi_versions(
                model_id=TEST_MODEL_ID, kpi_id=kpi.id, current_user=viewer,
            )
        version, = result
        assert (version.id, version.version_number, version.changed_by, version.changed_at) == (
            stored.id, 1, "author@example.test", NOW,
        )
        assert version.change_summary is None
        assert version.snapshot == {}
        assert stored.snapshot["target_expression"] == "[Private target]"

    @pytest.mark.asyncio
    async def test_cross_project_mutations_fail_before_lock_audit_or_commit(self, client):
        from src.api.kpis import acquire_model_definition_lock, audit_required
        user = _make_user(role="modeler")
        app.dependency_overrides[get_current_user] = lambda: user
        kpi_id = uuid.uuid4()
        # Each route uses the shared router-level ownership dependency. A model
        # actually parented by another project must be rejected before mutation.
        actions = (
            ("post", "", {"name": "cross-project KPI"}),
            ("patch", f"/{kpi_id}", {}),
            ("delete", f"/{kpi_id}", None),
            ("post", f"/{kpi_id}/versions/1/revert", None),
            ("post", f"/{kpi_id}/certify", {}),
            ("post", f"/{kpi_id}/deprecate", {}),
            ("post", f"/{kpi_id}/deploy", None),
            ("post", f"/{kpi_id}/undeploy", None),
            ("post", f"/{kpi_id}/usage", {"usage_type": "view"}),
        )
        for method, suffix, body in actions:
            db = make_mock_db()
            db.get = AsyncMock(return_value=types.SimpleNamespace(project_id=uuid.uuid4()))
            with (
                patch("src.api.kpis.get_tenant_db", async_gen_from(db)),
                patch("src.api.kpis.load_authorized_model", new=AsyncMock()),
                patch("src.api.kpis.caller_has_role", new=AsyncMock(return_value=True)),
                patch("src.api.kpis.acquire_model_definition_lock", new=AsyncMock()) as lock,
                patch("src.api.kpis.audit_required", new=AsyncMock()) as audit,
            ):
                request = getattr(client, method)
                response = await request(PREFIX + suffix, json=body) if body is not None else await request(PREFIX + suffix)
            assert response.status_code == 404, (method, suffix, response.text)
            lock.assert_not_awaited()
            audit.assert_not_awaited()
            db.commit.assert_not_awaited()
            db.add.assert_not_called()

    @pytest.mark.asyncio
    async def test_persona_hidden_kpi_is_denied_by_shared_history_admission(self):
        from src.api.kpis import _load_visible_kpi_or_404
        viewer = _make_user(role="viewer")
        kpi = _draft_kpi("Hidden certified")
        kpi.certification_status = "certified"
        model = types.SimpleNamespace(project_id=TEST_PROJECT_ID)
        db = make_mock_db()
        db.get = AsyncMock(side_effect=[kpi, model])
        with (
            patch("src.api.kpis.ensure_model_in_project", new=AsyncMock()),
            patch("src.api.kpis.caller_has_role", new=AsyncMock(return_value=False)),
            patch("src.api.kpis.resolve_effective_persona", new=AsyncMock(
                return_value=types.SimpleNamespace(id=uuid.uuid4()),
            )),
            patch("src.api.kpis._kpi_visibility_rows", new=AsyncMock(
                return_value=({}, [], None),
            )),
            pytest.raises(HTTPException) as exc,
        ):
            await _load_visible_kpi_or_404(
                db, project_id=TEST_PROJECT_ID, model_id=TEST_MODEL_ID,
                kpi_id=kpi.id, current_user=viewer,
            )
        assert exc.value.status_code == 404
