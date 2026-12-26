"""Bug-6575 — defense-in-depth prompt hygiene for embed-token model_ids.

The AUTHORITATIVE model-scope enforcement for a restricted embed token lives at
the query-router (``enforce_model_scope``): a restricted user cannot EXECUTE a
query against a disallowed model. These tests guard the ADDITIONAL, earlier
filter added here: the NAMES / metadata of models outside the embed token's
``model_ids`` allow-list must never be assembled into the LLM prompt, nor
advertised by the selectable-models picker, in the first place.

Test escape: the assembler intersected the project allow-list with persona and
pin scopes but never with the embed token's ``model_ids``, so a restricted
embed user's disallowed model names were still put in front of the planner LLM.
Guard: ``_apply_embed_model_scope`` runs before ``_load_model_profiles`` in
``assemble_prompt`` / ``load_selectable_models``.
Tier: T1.
"""
from __future__ import annotations

import json
import types
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from shared.db.models import AgentConversation
from src.prompt import assembler as A
from src.prompt.assembler import (
    SelectableModelInfo,
    _apply_embed_model_scope,
    _ModelProfile,
    assemble_prompt,
    load_selectable_models,
)


# ---------------------------------------------------------------------------
# Pure helper — the intersection contract
# ---------------------------------------------------------------------------


def test_none_embed_scope_is_a_noop():
    a, b = uuid.uuid4(), uuid.uuid4()
    assert _apply_embed_model_scope([a, b], None) == [a, b]


def test_embed_scope_narrows_to_permitted_ids():
    a, b, c = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    # Embed token permits only `a` and `c` (lowercased string form).
    permitted = [str(a).lower(), str(c).lower()]
    assert _apply_embed_model_scope([a, b, c], permitted) == [a, c]


def test_embed_scope_is_order_preserving_on_allow_ids():
    a, b, c = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    permitted = [str(c).lower(), str(a).lower()]  # token order differs
    # Result follows allow_ids order, not the token order.
    assert _apply_embed_model_scope([a, b, c], permitted) == [a, c]


def test_embed_scope_cannot_widen_beyond_allow_list():
    a, b, outside = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    # Token names a model that is NOT on the project allow-list; it cannot be
    # added — intersection only narrows.
    permitted = [str(a).lower(), str(outside).lower()]
    assert _apply_embed_model_scope([a, b], permitted) == [a]


def test_empty_embed_scope_removes_everything():
    a, b = uuid.uuid4(), uuid.uuid4()
    assert _apply_embed_model_scope([a, b], []) == []


def test_embed_scope_case_insensitive_match():
    a = uuid.uuid4()
    # Middleware lowercases the claim; assert we match regardless of allow-id
    # string casing by comparing on the lowercased form.
    assert _apply_embed_model_scope([a], [str(a).upper().lower()]) == [a]


# ---------------------------------------------------------------------------
# assemble_prompt — restricted model names never reach the LLM prompt
# ---------------------------------------------------------------------------


def _profile(model_id: uuid.UUID, display_name: str) -> _ModelProfile:
    return _ModelProfile(
        id=model_id,
        slug=display_name.lower(),
        display_name=display_name,
        overview=None,
        analytical_capabilities=None,
        abbreviation_conflict_rules=None,
        example_questions=[],
        measure_names=["revenue"],
        dimension_names=["country"],
        filterable_where_names=["country"],
        sortable_names=["country", "revenue"],
        calendar_aliases=[],
        dimension_aliases=[],
        dimension_value_hints={},
    )


ALLOWED_ID = uuid.uuid4()
RESTRICTED_ID = uuid.uuid4()
ALLOWED_NAME = "Sales Model Alpha"
RESTRICTED_NAME = "Finance Model Bravo"


def _make_db_returning_allow_ids(allow_ids: list[uuid.UUID]) -> AsyncMock:
    """A mock DB for a project with an enabled agent and this allow-list;
    every other query returns empty."""
    allow_result = MagicMock()
    allow_result.scalars.return_value.all.return_value = list(allow_ids)

    empty_result = MagicMock()
    empty_result.scalars.return_value.all.return_value = []
    empty_result.scalar_one_or_none.return_value = None

    db = AsyncMock(info={})
    config_result = MagicMock()
    config_result.scalar_one_or_none.return_value = types.SimpleNamespace(enabled=True)

    async def execute(stmt, *_args, **_kwargs):
        text = str(stmt).lower()
        if "from project_agent_models" in text:
            return allow_result
        if "from project_agent_config" in text:
            return config_result
        return empty_result

    db.execute = AsyncMock(side_effect=execute)
    return db


def _cfg() -> types.SimpleNamespace:
    return types.SimpleNamespace(
        id=uuid.uuid4(),
        project_id=uuid.uuid4(),
        primary_model_id=None,
        pinned_model_id=None,
        session_history_depth=20,
        agent_role="data analyst",
        safety_policy="",
        default_locale="en-GB",
        project_brief="",
        disclosure_text="",
        brand_guidelines="",
        content_rules="",
        chart_type_selector="auto",
        chart_renderer="echarts",
    )


async def _profiles_for_ids(db, project_id, allow_list_ids):
    """Stand-in for _load_model_profiles: build a profile per id it is asked
    for, so the test proves that only the intersected ids ever reach profile
    loading (and therefore the prompt text)."""
    name_by_id = {ALLOWED_ID: ALLOWED_NAME, RESTRICTED_ID: RESTRICTED_NAME}
    return [
        _profile(mid, name_by_id.get(mid, f"Model {mid}"))
        for mid in allow_list_ids
    ]


@pytest.mark.asyncio
async def test_restricted_model_name_absent_from_prompt_allowed_present():
    """An embed token permitting only ALLOWED_ID must yield a system prompt
    that names the allowed model and NOT the restricted model, even though both
    are on the project allow-list."""
    db = _make_db_returning_allow_ids([ALLOWED_ID, RESTRICTED_ID])

    with patch.object(A, "_load_model_profiles", side_effect=_profiles_for_ids), \
         patch.object(A, "list_glossary_cards", AsyncMock(return_value=[])), \
         patch.object(A, "retrieve_alias_maps", AsyncMock(return_value=[])), \
         patch.object(A, "_conversation_history", AsyncMock(return_value=[])):
        bundle = await assemble_prompt(
            db,
            _cfg(),
            conversation=AgentConversation(id=uuid.uuid4()),
            user_message="what is revenue",
            embed_model_ids=[str(ALLOWED_ID).lower()],
        )

    assert ALLOWED_NAME in bundle.user
    assert RESTRICTED_NAME not in bundle.system + bundle.user
    # The allow-list carried into pipeline enforcement is also narrowed.
    assert bundle.allow_list_model_ids == [ALLOWED_ID]


@pytest.mark.asyncio
async def test_no_embed_scope_shows_all_allow_listed_models():
    """A non-embed caller (embed_model_ids=None) sees every allow-listed
    model — the new filter must not narrow the default path."""
    db = _make_db_returning_allow_ids([ALLOWED_ID, RESTRICTED_ID])

    with patch.object(A, "_load_model_profiles", side_effect=_profiles_for_ids), \
         patch.object(A, "list_glossary_cards", AsyncMock(return_value=[])), \
         patch.object(A, "retrieve_alias_maps", AsyncMock(return_value=[])), \
         patch.object(A, "_conversation_history", AsyncMock(return_value=[])):
        bundle = await assemble_prompt(
            db,
            _cfg(),
            conversation=AgentConversation(id=uuid.uuid4()),
            user_message="what is revenue",
            embed_model_ids=None,
        )

    assert ALLOWED_NAME in bundle.user
    assert RESTRICTED_NAME in bundle.user
    assert set(bundle.allow_list_model_ids) == {ALLOWED_ID, RESTRICTED_ID}


# ---------------------------------------------------------------------------
# load_selectable_models — the in-chat picker respects the embed scope
# ---------------------------------------------------------------------------


@pytest.mark.executor_surface_real
@pytest.mark.asyncio
async def test_example_questions_follow_the_served_catalogue(client, auth):
    from src.api import agent_config

    auth.raw_token = str(uuid.uuid4())
    project_id, persona_id = uuid.uuid4(), uuid.uuid4()
    profile = _profile(ALLOWED_ID, ALLOWED_NAME)
    profile.example_questions = [
        {"q": " Show revenue ", "decomposition": "internal"}, {"q": "Show revenue"},
        {"q": "  "}, {"q": None}, None,
    ]

    async def tenant_db(_tenant):
        yield _make_db_returning_allow_ids([ALLOWED_ID, RESTRICTED_ID])

    kpi_id, set_id, foreign_persona, group = (str(uuid.uuid4()) for _ in range(4))
    profile.kpis = [A._KpiInfo(uuid.UUID(kpi_id), "Margin", None, None, "certified")]
    profile.named_sets = [A._NamedSetInfo(uuid.UUID(set_id), "Stores", None, None, "certified")]
    hidden = None

    def owner(request):
        assert request.headers["Authorization"] == f"Bearer {auth.raw_token}"
        family = request.url.path.rsplit("/", 1)[-1]
        params = request.url.params
        if family == "field-surface":
            restricted = params.get("persona_id") == str(persona_id)
            return httpx.Response(200, json={
                "measure_names": ["revenue"], "dimension_names": [] if restricted else ["country"],
            })
        if hidden == "unavailable":
            return httpx.Response(503)
        denied = hidden == family or params.get("model_persona") == f"{RESTRICTED_ID}:{foreign_persona}"
        rows = [] if denied else [{
            "id": kpi_id if family == "kpis" else set_id, "certification_status": "certified",
        }]
        return httpx.Response(200, json=rows)

    real_client = httpx.AsyncClient

    def downstream(**kwargs):
        return real_client(transport=httpx.MockTransport(owner), **kwargs)

    async def profiles(_db, _project, ids):
        return [profile if mid == ALLOWED_ID else _profile(mid, RESTRICTED_NAME) for mid in ids]

    with (
        patch.object(agent_config, "get_tenant_db", tenant_db),
        patch.object(agent_config, "require_project_chat_access", AsyncMock()),
        patch.object(A, "_load_model_profiles", profiles),
        patch.object(httpx, "AsyncClient", downstream),
    ):
        path = f"/api/v1/projects/{project_id}/agent/selectable-models"

        async def examples(**choices):
            response = await client.get(path, params={
                "example_model_id": str(ALLOWED_ID), **choices,
            })
            assert response.status_code == 200
            return [m["example_questions"] for m in response.json()]

        assert await examples() == [["Show revenue"]]
        assert await examples(example_model_id=str(uuid.uuid4())) == []
        assert await examples(persona_id=str(persona_id)) == [[]]
        assert await examples(fact_group_id=group) == [[]]
        assert await examples(model_fact_groups=json.dumps({str(RESTRICTED_ID): group})) == [[]]
        assert await examples(model_fact_groups=json.dumps({str(uuid.uuid4()): group})) == []
        assert await examples(model_personas=json.dumps({str(RESTRICTED_ID): foreign_persona})) == [[]]
        for hidden in ("kpis", "named-sets"):
            assert await examples() == [[]]
        hidden = "unavailable"
        params = {"example_model_id": str(ALLOWED_ID)}
        assert (await client.get(path, params=params)).status_code == 503
        malformed = await client.get(path, params={**params, "model_fact_groups": "invalid"})
        assert malformed.status_code == 422
        picker = await client.get(path)
        assert [m["example_questions"] for m in picker.json()] == [[], []]


@pytest.mark.asyncio
async def test_selectable_models_hide_restricted_names():
    db = AsyncMock()

    with patch.object(A, "_load_model_profiles", side_effect=_profiles_for_ids):
        allowed = await load_selectable_models(
            db,
            project_id=uuid.uuid4(),
            allow_list_ids=[ALLOWED_ID, RESTRICTED_ID],
            embed_model_ids=[str(ALLOWED_ID).lower()],
        )

    assert [m.display_name for m in allowed] == [ALLOWED_NAME]
    assert all(isinstance(m, SelectableModelInfo) for m in allowed)
    assert RESTRICTED_ID not in [m.id for m in allowed]


@pytest.mark.asyncio
async def test_selectable_models_no_scope_returns_all():
    db = AsyncMock()

    with patch.object(A, "_load_model_profiles", side_effect=_profiles_for_ids):
        models = await load_selectable_models(
            db,
            project_id=uuid.uuid4(),
            allow_list_ids=[ALLOWED_ID, RESTRICTED_ID],
            embed_model_ids=None,
        )

    assert {m.id for m in models} == {ALLOWED_ID, RESTRICTED_ID}


@pytest.mark.executor_surface_real
@pytest.mark.asyncio
@pytest.mark.parametrize("include_selectable_catalogue", [False, True])
@pytest.mark.parametrize("embed_restricted", [False, True])
async def test_discovery_matches_picker_scope_without_widening_selected_model(embed_restricted, include_selectable_catalogue):
    """Bugs-10677/11124: lazy listing retains picker scope and persona filtering."""
    from src.exec.model_surface import ExecutorModelSurface
    from src.pipeline import _allow_list_refusal_outcome, _run_describe_model_branch
    from src.tools.spec import DescribeModelToolCall

    current_id, other_id, denied_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    profiles = [
        _profile(current_id, "Sales"), _profile(other_id, "Finance"),
        _profile(denied_id, "Forbidden model"),
    ]
    profiles[0].overview = "Approved sales."
    profiles[1].overview = "Confidential salary purpose."
    profiles[1].analytical_capabilities = "Salary and revenue analysis."
    profiles[1].measure_names += ["salary"]
    profiles[1].example_questions = [{"q": "Show salary."}]
    scopes = {
        mid: ExecutorModelSurface(model_id=mid, measure_names={"revenue"}, dimension_names={"country"})
        for mid in [current_id, other_id]
    }  # denied_id has no authoritative surface: excluded, never advertised.
    embed_ids = [str(current_id)] if embed_restricted else None
    cfg = _cfg()
    cfg.primary_model_id = other_id  # the pin must override the project primary.
    db = _make_db_returning_allow_ids([current_id, other_id, denied_id])

    async def load_profiles(db, project_id, allow_list_ids):
        assert project_id == cfg.project_id
        return [p for p in profiles if p.id in allow_list_ids]

    with (
        patch.object(A, "_load_model_profiles", side_effect=load_profiles),
        patch.object(A, "load_executor_surfaces", AsyncMock(return_value=scopes)) as owner,
        patch.object(A, "_scoped_derived_catalogues",
                     AsyncMock(side_effect=lambda profiles, *_a, **_k: profiles)) as served,
        patch.object(A, "list_glossary_cards", AsyncMock(return_value=[])),
        patch.object(A, "retrieve_alias_maps", AsyncMock(return_value=[])),
        patch.object(A, "_conversation_history", AsyncMock(return_value=[])),
    ):
        bundle = await assemble_prompt(
            db, cfg, conversation=AgentConversation(id=uuid.uuid4()), user_message="What other models are available?",
            pinned_model_id=current_id, embed_model_ids=embed_ids, jwt_token="caller-token",
            model_personas={str(current_id): "chosen-persona"},
            include_selectable_catalogue=include_selectable_catalogue,
        )
        # With no fact group chosen, KPIs and named sets still come from their owner's served lists.
        assert served.await_count == 1
        picker = await load_selectable_models(
            db, project_id=cfg.project_id, allow_list_ids=[current_id, other_id, denied_id],
            embed_model_ids=embed_ids, jwt_token="caller-token",
        )
        call = DescribeModelToolCall(model_id=str(current_id), answer="", topic="models")
        outcome = await _run_describe_model_branch(
            cfg, call, "caller-token", None, prompt_messages=None, llm_raw_response=None,
            model_persona_id="chosen-persona", bundle=bundle, db=db,
        )

    expected = {current_id} if embed_restricted else {current_id, other_id}
    assert {p.id for p in picker} == expected
    assert {p.id for p in bundle.selectable_model_profiles} == (expected if include_selectable_catalogue else {current_id})
    assert bundle.model_catalogue_deferred is not include_selectable_catalogue
    assert bundle.catalogue_model_ids == ([current_id] if embed_restricted else [current_id, other_id, denied_id])
    assert bundle.allow_list_model_ids == [current_id]
    assert [p.id for p in bundle.model_profiles] == [current_id]
    assert "Forbidden model" not in bundle.system + bundle.user
    assert "salary" not in (bundle.system + bundle.user).lower()
    available = bundle.user.split("## SELECTABLE MODEL CATALOGUE", 1)[0]
    assert "Sales" in available and "Finance" not in available
    assert outcome.status == "ok"
    answer = outcome.answer_text
    assert "Sales (current model): Approved sales." in answer
    if embed_restricted:
        assert "Finance" not in answer
    else:
        assert "Finance: Purpose unavailable for your current access." in answer
    assert "Forbidden model" not in answer and "salary" not in answer.lower()
    # A planner cannot use an advertised other model as the conversation target.
    refusal = await _allow_list_refusal_outcome(
        DescribeModelToolCall(model_id=str(other_id), answer="", topic="model"),
        bundle, None, None,
    )
    assert refusal is not None and refusal.status == "refused"
    assert refusal.guardrail_actions[0]["reason"] == "model_not_allow_listed"
    assert owner.call_args_list[0].args[1] == "caller-token"
    assert owner.call_args_list[0].args[2] == {str(current_id): "chosen-persona"}
    assert owner.call_args_list[0].args[0] == (bundle.catalogue_model_ids if include_selectable_catalogue else [current_id])
    catalogue_call = owner.call_args_list[0] if include_selectable_catalogue else owner.call_args_list[-1]
    assert catalogue_call.args[0] == bundle.catalogue_model_ids
    assert catalogue_call.args[1] == "caller-token"
    assert catalogue_call.args[2] == {str(current_id): "chosen-persona"}
    assert catalogue_call.kwargs == {"raise_on_transient": True}
