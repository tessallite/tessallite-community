"""What the planner is given: the model as the caller may see it, the model's
description, the descriptions of its attributes, and the glossary. Aggregates
only make a query faster; they are not part of the model, so no prompt lists
them or reasons from them.
"""
from __future__ import annotations

import types
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from shared.db.models import AgentConversation
from src.derived import context as C
from src.prompt import assembler as A
from src.prompt.assembler import _ModelProfile, _format_model_layer, _narrow_profile

PROJECT_ID = uuid.uuid4()
MODEL_ID = uuid.uuid4()

# Words a prompt would need in order to speak about the stores that speed a
# query up. "aggregate" alone is not listed: it also names SUM/COUNT functions.
_ACCELERATION_WORDS = ("rollup", "pre-aggregat", "preaggregat", "pocket")


def _profile(**overrides) -> _ModelProfile:
    values = dict(
        id=MODEL_ID,
        slug="sales",
        display_name="Sales",
        overview=None,
        analytical_capabilities=None,
        abbreviation_conflict_rules=None,
        example_questions=[],
        measure_names=["revenue", "cost"],
        dimension_names=["region", "order_month"],
        filterable_where_names=["region", "order_month"],
        sortable_names=["region", "order_month", "revenue"],
        calendar_aliases=[],
        dimension_aliases=[],
        dimension_value_hints={},
    )
    values.update(overrides)
    return _ModelProfile(**values)


def _cfg() -> types.SimpleNamespace:
    return types.SimpleNamespace(
        id=uuid.uuid4(), project_id=PROJECT_ID, primary_model_id=None,
        pinned_model_id=None, session_history_depth=20, agent_role="data analyst",
        safety_policy="", default_locale="en-GB", project_brief="",
        disclosure_text="", brand_guidelines="", content_rules="",
        chart_type_selector="auto", chart_renderer="echarts",
    )


def _allow_db(model_ids=None) -> AsyncMock:
    allow = MagicMock()
    allow.scalars.return_value.all.return_value = [MODEL_ID] if model_ids is None else model_ids
    empty = MagicMock()
    empty.scalars.return_value.all.return_value = []
    db = AsyncMock()
    db.execute = AsyncMock(side_effect=[allow] + [empty] * 20)
    return db


@pytest.mark.asyncio
async def test_bug11124_selected_query_is_not_blocked_by_an_unrelated_catalogue():
    """An enabled pin fixes the query target before metadata fanout.

    The other model is permitted in the project, but its catalogue is busy.
    That cannot prevent an ordinary request for the selected model. Listing
    all models remains a separate, governed metadata-tool operation.
    """
    from src.exec.model_surface import ExecutorSurfaceUnavailable
    from src.pipeline import _run_describe_model_branch
    from src.tools.spec import DescribeModelToolCall
    from datetime import date

    other_id = uuid.uuid4()
    current, other = _profile(), _profile(
        id=other_id, slug="unrelated_catalogue", display_name="Unrelated Finance Catalogue",
    )

    async def profiles(_db, _project, ids):
        return [p for p in [current, other] if p.id in ids]

    async def surfaces(ids, token, choices, **kwargs):
        assert token == "caller-token"
        assert choices == {str(MODEL_ID): "selected-persona"}
        if other_id in ids:
            raise ExecutorSurfaceUnavailable([other_id], ["unrelated catalogue timed out"])
        return {MODEL_ID: A.ExecutorModelSurface(
            model_id=MODEL_ID, measure_names=frozenset(current.measure_names),
            dimension_names=frozenset(current.dimension_names),
        )}

    db, cfg = _allow_db([MODEL_ID, other_id]), _cfg()
    with patch.object(A, "_load_model_profiles", side_effect=profiles) as loader, \
         patch.object(A, "load_executor_surfaces", side_effect=surfaces), \
         patch.object(A, "list_glossary_cards", AsyncMock(return_value=[])), \
         patch.object(A, "retrieve_alias_maps", AsyncMock(return_value=[])), \
         patch.object(A, "_conversation_history", AsyncMock(return_value=[])), \
         patch.object(A, "_model_local_today", AsyncMock(return_value=("UTC", date(2026, 10, 10)))):
        bundle = await A.assemble_prompt(
            db, cfg, conversation=AgentConversation(id=uuid.uuid4()),
            user_message="monthly revenue by region", pinned_model_id=MODEL_ID,
            jwt_token="caller-token", model_personas={str(MODEL_ID): "selected-persona"},
        )
        assert list(loader.call_args.args[2]) == [MODEL_ID]
        # Full listing must report its unavailable owner, not silently present
        # the selected-only context as the complete project catalogue.
        listing = await _run_describe_model_branch(
            cfg, DescribeModelToolCall(model_id=str(MODEL_ID), answer="", topic="models"),
            "caller-token", None, prompt_messages=None, llm_raw_response=None,
            model_persona_id="selected-persona", bundle=bundle, db=db,
        )

    assert bundle.allow_list_model_ids == [MODEL_ID]
    assert [p.id for p in bundle.model_profiles] == [MODEL_ID]
    assert bundle.catalogue_model_ids == [MODEL_ID, other_id]
    assert bundle.model_catalogue_deferred is True
    assert "Unrelated Finance Catalogue" not in bundle.system + bundle.user
    assert listing.status == "error"
    assert listing.guardrail_actions[0]["reason"] == "model_catalogue_unavailable"
    assert "Models available to you" not in listing.answer_text


async def _bundle(profile: _ModelProfile):
    async def _profiles(_db, _project_id, _ids):
        return [profile]

    with patch.object(A, "_load_model_profiles", side_effect=_profiles), \
         patch.object(A, "list_glossary_cards", AsyncMock(return_value=[])), \
         patch.object(A, "retrieve_alias_maps", AsyncMock(return_value=[])), \
         patch.object(A, "_conversation_history", AsyncMock(return_value=[])):
        return await A.assemble_prompt(
            _allow_db(), _cfg(), conversation=AgentConversation(id=uuid.uuid4()),
            user_message="monthly revenue by region",
        )


@pytest.mark.asyncio
async def test_no_prompt_speaks_about_the_stores_that_speed_a_query_up():
    bundle = await _bundle(_profile(context_available=False))
    for label, text in (
        ("planner system", bundle.system),
        ("planner user", bundle.user),
        ("narrator", bundle.narration_system),
    ):
        lowered = text.lower()
        for word in _ACCELERATION_WORDS:
            assert word not in lowered, f"{label} prompt mentions {word!r}"


@pytest.mark.asyncio
async def test_the_project_is_named_beside_its_brief():
    async def _profiles(_db, _project_id, _ids):
        return [_profile()]

    db = _allow_db()
    db.get = AsyncMock(return_value=types.SimpleNamespace(display_name=" Retail Analytics "))
    cfg = _cfg()
    cfg.project_brief = "Sales and stock for the retail business."
    with patch.object(A, "_load_model_profiles", side_effect=_profiles), \
         patch.object(A, "list_glossary_cards", AsyncMock(return_value=[])), \
         patch.object(A, "retrieve_alias_maps", AsyncMock(return_value=[])), \
         patch.object(A, "_conversation_history", AsyncMock(return_value=[])), \
         patch.object(A, "_model_local_today", AsyncMock(return_value=("UTC", __import__("datetime").date(2026, 10, 9)))):
        bundle = await A.assemble_prompt(
            db, cfg, conversation=AgentConversation(id=uuid.uuid4()), user_message="revenue by region",
        )

    context = dict(bundle.system_sections)["## PROJECT CONTEXT"]
    assert "Project: Retail Analytics." in context
    assert "Sales and stock for the retail business." in context


@pytest.mark.asyncio
async def test_planner_is_told_to_use_a_listed_attribute_before_writing_a_function():
    bundle = await _bundle(_profile())
    assert "MODEL-FIRST DIMENSION RULE" in bundle.system
    assert "The listed attribute is the modeller's own definition" in bundle.system
    assert "Use a transformation only when no listed dimension, hierarchy level or measure" in bundle.system


@pytest.mark.asyncio
async def test_deriving_the_context_holds_no_aggregate_list_and_reads_no_aggregates():
    # Bug-11070: the stored aggregate list was removed; derivation must not
    # bring one back.
    record = types.SimpleNamespace(
        calendar_aliases=[], dimension_aliases=[], derived_at=None,
    )
    db = AsyncMock()
    db.get = AsyncMock(side_effect=[record, types.SimpleNamespace(id=MODEL_ID)])
    snapshot = {"dimensions": [{"name": "order_month"}], "measures": [{"name": "revenue"}]}

    with patch("shared.deploy_resolver_core.load_deployed_snapshot", AsyncMock(return_value=snapshot)):
        out = await C.derive_model_context(db, PROJECT_ID, MODEL_ID, persist=False)

    assert out is record
    assert not hasattr(record, "aggregates_summary")
    assert record.dimension_aliases == [
        {"alias": "order_month", "canonical": "order_month", "is_base": True}
    ]
    # The model is the only input: nothing else is queried.
    db.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_an_aggregate_list_stored_earlier_never_reaches_the_planner():
    model = MagicMock()
    model.id = MODEL_ID
    model.slug = "sales"
    model.display_name = "Sales"
    model.glossary_max_distinct = 20
    models_result = MagicMock()
    models_result.scalars.return_value.all.return_value = [model]
    empty = MagicMock()
    empty.scalars.return_value.all.return_value = []
    empty.all.return_value = []
    db = AsyncMock()
    db.get = AsyncMock(return_value=None)

    stored = MagicMock()
    stored.model_id = MODEL_ID
    stored.derived_at = "2026-10-01T00:00:00+00:00"
    stored.aggregates_summary = [
        {"name": "agg_by_month", "status": "active", "grain": ["order_month"], "measures": []}
    ]
    stored.model_overview = None
    stored.analytical_capabilities = None
    stored.abbreviation_conflict_rules = None
    stored.example_questions = []
    dims = [("order_month", False, None, None, "c1", None, None, "order_month", None, "text", None)]

    context = MagicMock()
    context.scalars.return_value.all.return_value = [stored]
    db.execute.side_effect = [models_result, context] + [empty] * 40
    with patch.object(A, "_deployed_semantics", AsyncMock(return_value=(dims, [], [], {}))):
        profiles = await A._load_model_profiles(db, PROJECT_ID, [MODEL_ID])

    assert profiles[0].dimension_names == ["order_month"]
    text = _format_model_layer(profiles)
    assert "agg_by_month" not in text
    assert not hasattr(profiles[0], "aggregates_summary")


def test_the_model_description_is_shown_and_withheld_with_the_other_free_text():
    profile = _profile(description="Orders booked through every sales channel.")
    assert "Model description:\nOrders booked through every sales channel." in _format_model_layer([profile])
    # Free text cannot be proven to stay inside a narrowed surface, so it is
    # withheld from a caller who does not see the whole model.
    restricted = _narrow_profile(profile, {"revenue"}, {"region"})
    assert "Orders booked" not in _format_model_layer([restricted])


def test_the_model_description_comes_from_the_deployed_model():
    assert A._model_description({"model": {"description": "  Deployed text  "}}) == "Deployed text"
    assert A._model_description({"model": {"description": "   "}}) is None
    assert A._model_description({}) is None


@pytest.mark.asyncio
async def test_a_field_without_a_description_is_described_by_its_user_defined_attribute():
    snapshot = {
        "columns": [],
        "user_defined_attributes": [
            {"id": "u1", "expression": "upper(region_code)", "output_data_type": "text",
             "description": "Region code in capitals"},
            {"id": "u2", "expression": "price * qty", "output_data_type": "numeric",
             "description": "Line value before tax"},
        ],
        "dimensions": [
            {"name": "region_upper", "user_defined_attribute_id": "u1", "description": None},
            {"name": "region_named", "user_defined_attribute_id": "u1", "description": "Own text"},
        ],
        "hierarchies": [],
        "measures": [
            {"id": "m1", "name": "line_value", "user_defined_attribute_id": "u2", "description": ""},
            {"id": "m2", "name": "line_value_named", "user_defined_attribute_id": "u2",
             "description": "Own measure text"},
        ],
    }
    model = types.SimpleNamespace(id=MODEL_ID, deployed_version_id=uuid.uuid4())
    with patch("shared.deploy_resolver_core.load_deployed_snapshot", AsyncMock(return_value=snapshot)):
        dims, _levels, measures, _served = await A._deployed_semantics(AsyncMock(), model)

    assert {d[0]: d[3] for d in dims} == {
        "region_upper": "Region code in capitals", "region_named": "Own text",
    }
    assert {m.name: m.description for m in measures} == {
        "line_value": "Line value before tax", "line_value_named": "Own measure text",
    }
