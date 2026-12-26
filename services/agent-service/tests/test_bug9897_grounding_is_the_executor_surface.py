"""Bug-9897 / persona-layering rule 4, audit row A45.

The agent's grounding catalogue was narrowed by ``ProjectPersonaModelScope``
(an agent-service object) while every query it issues is enforced by the
query-router against the model ``Persona`` it resolves from the caller's JWT.
Two policies over two different objects: the planner could be told a measure
exists, plan around it, and only discover at a 403 that the executor never had
it -- and, worse for a governance surface, be told a CLS-restricted measure
exists at all.

The catalogue is now the EXECUTOR's own answer: the query-router headless
metadata endpoints, which run ``resolve_execution_persona`` (the resolution
``/execute`` performs), the persona allow-list and the transitive
column-level-security closure over the deployed shape. The ProjectPersona scope
may then only narrow further (owner decision 4.6(a)).

Marked ``executor_surface_real`` so the conftest passthrough -- which
neutralises this hop for the prompt-rendering suites -- does not apply.
"""
from __future__ import annotations

import sys
import uuid
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from shared.db.models import AgentConversation  # noqa: E402
from src.exec.model_surface import (  # noqa: E402
    ExecutorModelSurface,
    load_executor_surfaces,
)
from src.prompt.assembler import (  # noqa: E402
    _ModelProfile,
    _apply_executor_surface,
    _persona_field_scopes,
)

pytestmark = pytest.mark.executor_surface_real

MODEL_A = uuid.UUID("11111111-1111-1111-1111-111111111111")
MODEL_B = uuid.UUID("22222222-2222-2222-2222-222222222222")


def _profile(model_id=MODEL_A):
    """A profile carrying the model's FULL surface, as the DB loader builds it."""
    return _ModelProfile(
        id=model_id,
        slug="sales",
        display_name="Sales",
        overview=None,
        analytical_capabilities=None,
        abbreviation_conflict_rules=None,
        example_questions=[],
        measure_names=["revenue", "salary_cost"],
        dimension_names=["region", "employee_email"],
        filterable_where_names=["region", "employee_email", "revenue"],
        sortable_names=["revenue", "salary_cost", "region"],
        calendar_aliases=[],
        dimension_aliases=[],
        dimension_value_hints={},
        measure_metadata={
            "revenue": "meta-revenue",
            "salary_cost": "meta-salary",
            # A cross-model REFERENCE measure: present only in metadata, never
            # in this model's executable measure_names.
            "group_revenue": "meta-group",
        },
        dimensions={
            "region": {"kind": "dimension"},
            "employee_email": {"kind": "dimension"},
        },
    )


def _surface(measures, dimensions, model_id=MODEL_A):
    return {model_id: ExecutorModelSurface(
        model_id=model_id,
        measure_names=frozenset(measures),
        dimension_names=frozenset(dimensions),
    )}


class TestTheCatalogueIsNarrowedToWhatTheExecutorAccepts:
    def test_a_measure_the_executor_refuses_is_not_advertised(self):
        """``salary_cost`` reaches a column-level-security restricted column,
        so the router withholds it. The prompt must not name it either."""
        [narrowed] = _apply_executor_surface(
            [_profile()], _surface(["revenue"], ["region", "employee_email"]),
        )
        assert narrowed.measure_names == ["revenue"]
        assert "salary_cost" not in narrowed.measure_metadata

    def test_a_dimension_the_executor_refuses_is_not_advertised(self):
        [narrowed] = _apply_executor_surface(
            [_profile()], _surface(["revenue", "salary_cost"], ["region"]),
        )
        assert narrowed.dimension_names == ["region"]
        assert set(narrowed.dimensions) == {"region"}

    def test_withheld_names_are_stripped_from_every_derived_list(self):
        """A name the executor refuses must not survive in the filter/sort
        vocabulary the planner is shown either."""
        [narrowed] = _apply_executor_surface(
            [_profile()], _surface(["revenue"], ["region"]),
        )
        assert "employee_email" not in narrowed.filterable_where_names
        assert "salary_cost" not in narrowed.sortable_names

    def test_the_source_profile_is_not_mutated(self):
        """Bug-7935 invariant: profiles are shared across concurrent requests,
        so one caller's narrowing must never reach another's prompt."""
        profile = _profile()
        _apply_executor_surface([profile], _surface(["revenue"], ["region"]))
        assert profile.measure_names == ["revenue", "salary_cost"]
        assert profile.dimension_names == ["region", "employee_email"]

    def test_only_authorized_cross_model_reference_names_survive(self):
        [narrowed] = _apply_executor_surface(
            [_profile()], _surface(["revenue", "group_revenue"], ["region"]),
        )
        assert "group_revenue" in narrowed.measure_metadata
        [restricted] = _apply_executor_surface(
            [_profile()], _surface(["revenue"], ["region"]),
        )
        assert "group_revenue" not in restricted.measure_metadata


class TestFailClosed:
    def test_a_model_with_no_verdict_is_dropped(self):
        assert _apply_executor_surface([_profile()], {}) == []

    def test_a_model_the_executor_accepts_no_measure_for_is_dropped(self):
        assert _apply_executor_surface([_profile()], _surface([], ["region"])) == []

    def test_only_the_verdicted_models_survive(self):
        profiles = [_profile(MODEL_A), _profile(MODEL_B)]
        kept = _apply_executor_surface(
            profiles, _surface(["revenue"], ["region"], model_id=MODEL_A),
        )
        assert [p.id for p in kept] == [MODEL_A]


class TestModelPersonaAuthority:
    def test_resolved_empty_surface_denies_instead_of_widening(self):
        assert _apply_executor_surface([_profile()], _surface([], [])) == []

    def test_explicit_model_persona_surface_is_the_only_field_scope(self):
        [final] = _apply_executor_surface(
            [_profile()], _surface(["revenue"], ["region"]),
        )
        assert final.measure_names == ["revenue"]
        assert final.dimension_names == ["region"]
        assert "salary_cost" not in final.measure_metadata
        assert "group_revenue" not in final.measure_metadata


class TestThePromptAndTheChokepointCarryOneSurface:
    def test_the_execution_scope_equals_what_the_prompt_advertises(self):
        """The biconditional: what the catalogue shows is exactly what the
        chokepoint accepts, for the same identity."""
        [narrowed] = _apply_executor_surface(
            [_profile()], _surface(["revenue"], ["region"]),
        )
        scopes = _persona_field_scopes([narrowed])
        assert scopes[MODEL_A].measures == frozenset(narrowed.measure_names)
        assert scopes[MODEL_A].dimensions == frozenset(narrowed.dimension_names)
        assert "salary_cost" not in scopes[MODEL_A].measures


class TestTheVerdictComesFromTheExecutorItself:
    @pytest.mark.asyncio
    async def test_it_asks_the_query_router_with_the_callers_own_bearer(self):
        """Lane 15.3 replaces two headless list calls with one bound surface."""
        seen: list[httpx.Request] = []

        def _handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            body = {"measures": ["m1"], "dimensions": ["d1"],
                    "hierarchies": [], "measure_names": ["revenue"],
                    "dimension_names": ["region"]}
            return httpx.Response(200, json=body)

        transport = httpx.MockTransport(_handler)
        real_client = httpx.AsyncClient

        def _client(*args, **kwargs):
            kwargs["transport"] = transport
            return real_client(*args, **kwargs)

        with patch("src.exec.model_surface.httpx.AsyncClient", _client):
            surfaces = await load_executor_surfaces([MODEL_A], "caller-jwt")

        assert surfaces[MODEL_A].measure_names == frozenset({"revenue"})
        assert surfaces[MODEL_A].dimension_names == frozenset({"region"})
        # A reply without the owner's disclosure decision never discloses.
        assert surfaces[MODEL_A].physical_metadata_disclosed is False
        assert {r.headers["authorization"] for r in seen} == {"Bearer caller-jwt"}
        assert len(seen) == 1
        for request in seen:
            assert request.url.path == f"/api/v1/models/{MODEL_A}/field-surface"

    @pytest.mark.asyncio
    async def test_no_bearer_yields_no_verdict(self):
        assert await load_executor_surfaces([MODEL_A], None) == {}
        assert await load_executor_surfaces([MODEL_A], "") == {}

    @pytest.mark.asyncio
    async def test_a_refused_or_unreachable_model_yields_no_verdict(self):
        def _handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(403, json={"detail": "denied"})

        transport = httpx.MockTransport(_handler)
        real_client = httpx.AsyncClient

        def _client(*args, **kwargs):
            kwargs["transport"] = transport
            return real_client(*args, **kwargs)

        with patch("src.exec.model_surface.httpx.AsyncClient", _client):
            surfaces = await load_executor_surfaces([MODEL_A], "caller-jwt")

        assert surfaces == {}

    @pytest.mark.asyncio
    async def test_one_models_failure_does_not_lose_the_others(self):
        def _handler(request: httpx.Request) -> httpx.Response:
            if str(MODEL_B) in request.url.path:
                return httpx.Response(500, json={"detail": "boom"})
            body = {"measures": ["m1"], "dimensions": ["d1"],
                    "hierarchies": [], "measure_names": ["revenue"],
                    "dimension_names": ["region"]}
            return httpx.Response(200, json=body)

        transport = httpx.MockTransport(_handler)
        real_client = httpx.AsyncClient

        def _client(*args, **kwargs):
            kwargs["transport"] = transport
            return real_client(*args, **kwargs)

        with patch("src.exec.model_surface.httpx.AsyncClient", _client):
            surfaces = await load_executor_surfaces([MODEL_A, MODEL_B], "jwt")

        assert set(surfaces) == {MODEL_A}

@pytest.mark.asyncio
async def test_surface_owner_receives_current_home_and_foreign_groups_without_automatic_fallback():
    group_a, group_b = str(uuid.uuid4()), str(uuid.uuid4())
    seen = []
    def owner(request):
        seen.append(request)
        assert request.headers["authorization"] == "Bearer caller"
        mid = request.url.path.split("/")[-2]
        assert request.url.params["fact_group_id"] == (group_a if mid == str(MODEL_A) else group_b)
        assert request.url.params["model_fact_group"] == (
            f"{MODEL_B}:{group_b}" if mid == str(MODEL_A) else f"{MODEL_A}:{group_a}")
        return httpx.Response(200, json={"measure_names": ["revenue"], "dimension_names": ["region"]})
    client = httpx.AsyncClient(transport=httpx.MockTransport(owner))
    with patch("src.exec.model_surface.httpx.AsyncClient", return_value=client):
        surfaces = await load_executor_surfaces(
            [MODEL_A, MODEL_B], "caller", {str(MODEL_A): "persona-a"},
            model_fact_groups={str(MODEL_A): group_a, str(MODEL_B): group_b},
        )
    assert surfaces[MODEL_A].measure_names == frozenset({"revenue"})
    assert surfaces[MODEL_B].dimension_names == frozenset({"region"})
    assert seen[0].url.params["persona_id"] == "persona-a"


@pytest.mark.asyncio
@pytest.mark.parametrize("choose_group", [False, True])
async def test_scoped_derived_catalogues_use_existing_owners_not_a_dependency_guess(choose_group):
    from src.prompt.assembler import _KpiInfo, _NamedSetInfo, _scoped_derived_catalogues
    from src.exec.model_surface import ExecutorSurfaceUnavailable
    keep, excluded, group = uuid.uuid4(), uuid.uuid4(), str(uuid.uuid4())
    profile = _profile()
    profile.kpis = [_KpiInfo(keep, "kept", None, None, "certified", expression="not a client policy expression"),
                    _KpiInfo(excluded, "excluded", None, None, "certified")]
    profile.named_sets = [_NamedSetInfo(keep, "kept", None, None, "certified")]
    groups = {str(MODEL_A): group, str(MODEL_B): "foreign-group"} if choose_group else {}
    def owner(request):
        assert request.url.params.get("fact_group_id") == (group if choose_group else None)
        assert request.url.params["persona_id"] == "persona-a"
        assert request.url.params.get("model_fact_group") == (f"{MODEL_B}:foreign-group" if choose_group else None)
        return httpx.Response(200, json=[{"id": str(keep), "certification_status": "certified"}])
    client = httpx.AsyncClient(transport=httpx.MockTransport(owner))
    with patch("src.prompt.assembler.httpx.AsyncClient", return_value=client):
        [scoped] = await _scoped_derived_catalogues([profile], uuid.uuid4(), "caller",
            {str(MODEL_A): "persona-a"}, groups)
    [narrowed] = _apply_executor_surface([scoped], _surface(["revenue"], ["region"]))
    assert [item.id for item in narrowed.kpis] == [keep]
    assert [item.id for item in narrowed.named_sets] == [keep]
    assert narrowed.surface_restricted
    assert [item.id for item in profile.kpis] == [keep, excluded]
    if not choose_group:
        from dataclasses import replace
        full = replace(profile, kpis=profile.kpis[:1], overview="Complete visible context")
        client = httpx.AsyncClient(transport=httpx.MockTransport(owner))
        with patch("src.prompt.assembler.httpx.AsyncClient", return_value=client):
            [served] = await _scoped_derived_catalogues([full], uuid.uuid4(), "caller",
                {str(MODEL_A): "persona-a"}, {})
        [narrowed] = _apply_executor_surface([served], _surface(full.measure_names, full.dimension_names))
        assert not narrowed.surface_restricted
        assert narrowed.overview == "Complete visible context"
    failed = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(503)))
    with patch("src.prompt.assembler.httpx.AsyncClient", return_value=failed):
        with pytest.raises(ExecutorSurfaceUnavailable):
            await _scoped_derived_catalogues([profile], uuid.uuid4(), "caller", {}, groups)


@pytest.mark.asyncio
@pytest.mark.parametrize("explicit_persona", [True, False])
@pytest.mark.parametrize("choose_group,narrow_fields,row_scope_only,disclosed", [
    (False, False, True, False), (False, False, False, False), (False, True, False, False),
    (True, False, False, False), (True, True, False, False),
    (False, False, True, True), (True, False, False, True),
])
async def test_prompt_uses_served_derived_catalogues_with_or_without_a_group(
    choose_group, narrow_fields, row_scope_only, disclosed, explicit_persona,
):
    """Bug-11148: the owner's verdict survives to the planner without a local
    dependency/name policy, including served SQL-backed named lists.

    Bug-14984: physical calendar tables, columns and derived-field SQL reach
    the planner and the judge only when the router discloses them for the
    resolved persona, whether the persona was selected or resolved by the
    router, and even when every logical field stays visible.
    """
    from datetime import date
    from unittest.mock import AsyncMock
    from src.prompt import assembler as A
    from tests.test_planner_inputs import _allow_db, _cfg

    keep, excluded = uuid.uuid4(), uuid.uuid4()
    persona, group = str(uuid.uuid4()), str(uuid.uuid4())
    profile = _profile()
    profile.dimension_names.append("reporting_month")
    profile.dimensions["reporting_month"] = {
        "is_time_dim": True, "time_grain": "month", "data_type": "DATE",
    }
    profile.dimension_descriptions["reporting_month"] = "Business reporting period"
    profile.dimension_definitions["reporting_month"] = "MONTH(private_dates.internal_day)"
    profile.dimension_fingerprints = A.build_fingerprint_index(profile.dimension_definitions)
    profile.overview = "Whole catalogue narrative"
    profile.calendar_aliases = [{"table_name": "private_dates", "year_column": "private_year"}]
    profile.measure_metadata = {name: A.MeasureRoleMetadata(name=name) for name in profile.measure_metadata}
    profile.kpis = [
        A._KpiInfo(keep, "owner_served_kpi", None, None, "certified", expression="1"),
        A._KpiInfo(excluded, "owner_hidden_kpi", None, None, "draft", expression="1"),
    ]
    profile.named_sets = [A._NamedSetInfo(
        keep, "owner_served_sql_regions", None, None, "draft",
        builder_definition={"type": "sql_query", "query": "SELECT region FROM sales GROUP BY region"},
    )]
    # A row restriction need not narrow any catalogue, including KPIs.
    if row_scope_only:
        profile.kpis = profile.kpis[:1]
    groups = {str(MODEL_A): group} if choose_group else None
    seen = []
    def owner(request):
        seen.append(request)
        assert request.headers["Authorization"] == "Bearer caller"
        assert request.url.params.get("persona_id") == (persona if explicit_persona else None)
        assert request.url.params.get("fact_group_id") == (group if choose_group else None)
        if request.url.path.endswith("/field-surface"):
            assert request.url.params["include_physical_disclosure"] == "true"
            return httpx.Response(200, json={
                "measure_names": ["revenue"] if narrow_fields else profile.measure_names,
                "dimension_names": ["region"] if narrow_fields else profile.dimension_names,
                "physical_metadata_disclosed": disclosed,
            })
        assert request.url.path.endswith(("/kpis", "/named-sets"))
        assert request.url.params["deployed_only"] == "true"
        return httpx.Response(200, json=[{"id": str(keep), "certification_status": "certified"}])

    real_client = httpx.AsyncClient
    with patch("src.exec.model_surface.httpx.AsyncClient", lambda *a, **kw: real_client(*a, **kw, transport=httpx.MockTransport(owner))), \
         patch.object(A, "_load_model_profiles", AsyncMock(return_value=[profile])), \
         patch.object(A, "list_glossary_cards", AsyncMock(return_value=[])), \
         patch.object(A, "retrieve_alias_maps", AsyncMock(return_value=[])), \
         patch.object(A, "_conversation_history", AsyncMock(return_value=[])), \
         patch.object(A, "_model_local_today", AsyncMock(return_value=("UTC", date(2026, 10, 12)))):
        cfg, conv = _cfg(), AgentConversation(id=uuid.uuid4())
        scope = dict(
            jwt_token="caller", model_fact_groups=groups,
            model_personas={str(MODEL_A): persona} if explicit_persona else None,
        )
        bundle = await A.assemble_prompt(_allow_db([MODEL_A]), cfg, conv, "show regions", **scope)
        rebuilt = await A.assemble_prompt(
            _allow_db([MODEL_A]), cfg, conv, "show regions", exclude_turn_id=uuid.uuid4(),
            reference_dates=bundle.reference_dates, **scope,
        )
    [served] = bundle.model_profiles
    assert [item.id for item in served.kpis] == [keep]
    assert [item.id for item in served.named_sets] == [keep]
    assert served.named_sets[0].certification_status == "certified"
    assert served.derived_catalogue_bound
    assert served.surface_restricted != row_scope_only
    assert "owner_served_sql_regions" in bundle.user and "owner_hidden_kpi" not in bundle.system + bundle.user
    assert (profile.overview in bundle.system + bundle.user) == row_scope_only
    from src.judge.judge import build_judge_evidence
    evidence = build_judge_evidence(
        rebuilt.system, rebuilt.system_sections, rebuilt.grounding_matches, "distilled",
    )
    physical = ("private_dates", "private_year", "internal_day")
    if disclosed and row_scope_only and not choose_group:
        assert all(key in bundle.system + bundle.user for key in physical)
    for text in (bundle.system + bundle.user, evidence):
        if not disclosed or not row_scope_only or choose_group:
            assert all(key not in text for key in physical)
        if not narrow_fields:
            assert "reporting_month" in text and "Business reporting period" in text
            assert "month grain" in text and "type DATE" in text
    if not narrow_fields:
        assert served.dimension_definitions == profile.dimension_definitions
        assert served.dimension_fingerprints == profile.dimension_fingerprints
    assert {r.url.path.rsplit("/", 1)[-1] for r in seen} == {"field-surface", "kpis", "named-sets"}
    assert [item.id for item in profile.kpis] == ([keep] if row_scope_only else [keep, excluded])

@pytest.mark.asyncio
@pytest.mark.parametrize("owner_status,selected", [(404, MODEL_A), (200, MODEL_B)])
async def test_requested_missing_or_foreign_group_refuses_prompt_before_any_wider_model_fallback(owner_status, selected):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, MagicMock
    from src.prompt.assembler import assemble_prompt
    from src.exec.model_surface import RequestedGroupUnavailable
    db = AsyncMock()
    query = MagicMock()
    query.scalars.return_value.all.return_value = [MODEL_A]
    db.execute.return_value = query
    cfg = SimpleNamespace(project_id=uuid.uuid4())
    seen = []
    def owner(request):
        seen.append(request)
        return httpx.Response(owner_status, json={"measure_names": ["revenue"], "dimension_names": ["region"]})
    real_client = httpx.AsyncClient
    with patch("src.prompt.assembler._load_model_profiles", AsyncMock(return_value=[_profile()])), \
         patch("src.exec.model_surface.httpx.AsyncClient", lambda *a, **kw: real_client(*a, **kw, transport=httpx.MockTransport(owner))):
        with pytest.raises(RequestedGroupUnavailable):
            await assemble_prompt(db, cfg, AgentConversation(id=uuid.uuid4()), "show revenue", jwt_token="caller",
                model_fact_groups={str(selected): str(uuid.uuid4())})
    assert seen and all(request.url.path.endswith("/field-surface") for request in seen)
