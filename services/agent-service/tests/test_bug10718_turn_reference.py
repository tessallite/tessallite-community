"""Bug-10718: one reference instant per turn, dated for the model that answers.

The planner, narrator and judge count relative dates from the civil date of
one instant in each model's own timezone. The judge rebuild reuses the turn's
instant, and an unusable timezone setting is stated, never presented as the
configured zone's date.
"""
from __future__ import annotations

import types
import uuid
from datetime import date, datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from shared.db.models import AgentConversation
from src.pipeline import run_turn
from src.prompt import assembler as A
from src.prompt.assembler import (
    _ModelProfile,
    _format_date_anchor,
    _model_local_today,
    assemble_prompt,
    model_narration_system,
    model_reference,
)

TOKYO_ID = uuid.uuid4()
LA_ID = uuid.uuid4()
LONDON_ID = uuid.uuid4()
LONDON_2_ID = uuid.uuid4()
ZONES = {
    TOKYO_ID: "Asia/Tokyo", LA_ID: "America/Los_Angeles",
    LONDON_ID: "Europe/London", LONDON_2_ID: "Europe/London",
}
NAMES = {
    TOKYO_ID: "Tokyo Sales", LA_ID: "LA Sales",
    LONDON_ID: "London Sales", LONDON_2_ID: "London Retail",
}

# 23:30 UTC on 3 Oct 2026 is 4 Oct in Tokyo and 3 Oct in Los Angeles.
NEAR_MIDNIGHT = datetime(2026, 10, 3, 23, 30, tzinfo=timezone.utc)


def _setting(zone_by_model: dict):
    async def _get_setting(key, *, tenant_session, project_id, model_id):
        assert key == "locale.timezone"
        return zone_by_model.get(model_id, "GMT")
    return _get_setting


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("zone", "instant", "expected"),
    [
        ("Asia/Tokyo", NEAR_MIDNIGHT, date(2026, 10, 4)),
        ("America/Los_Angeles", NEAR_MIDNIGHT, date(2026, 10, 3)),
        # US daylight saving starts 2026-03-08 02:00 local (07:00 UTC).
        ("America/New_York", datetime(2026, 3, 8, 4, 30, tzinfo=timezone.utc), date(2026, 3, 7)),
        ("America/New_York", datetime(2026, 3, 8, 7, 30, tzinfo=timezone.utc), date(2026, 3, 8)),
        ("GMT", NEAR_MIDNIGHT, date(2026, 10, 3)),
    ],
)
async def test_model_date_is_the_instant_in_the_model_zone(zone, instant, expected):
    with patch("shared.config.resolver.get_setting", _setting({TOKYO_ID: zone})):
        label, today = await _model_local_today(None, uuid.uuid4(), TOKYO_ID, instant)
    assert (label, today) == (zone, expected)


@pytest.mark.asyncio
async def test_an_unknown_zone_is_stated_not_presented_as_configured():
    with patch("shared.config.resolver.get_setting", _setting({TOKYO_ID: "Mars/Olympus"})):
        label, today = await _model_local_today(None, uuid.uuid4(), TOKYO_ID, NEAR_MIDNIGHT)
    assert label == "GMT (the configured time zone 'Mars/Olympus' is not recognised)"
    assert today == date(2026, 10, 3)


@pytest.mark.asyncio
async def test_an_unreadable_setting_is_stated_not_silent():
    with patch("shared.config.resolver.get_setting", AsyncMock(side_effect=RuntimeError("db down"))):
        label, today = await _model_local_today(None, uuid.uuid4(), TOKYO_ID, NEAR_MIDNIGHT)
    assert label == "GMT (the time zone setting could not be read)"
    assert today == date(2026, 10, 3)


def _profile(model_id: uuid.UUID) -> _ModelProfile:
    return _ModelProfile(
        id=model_id,
        slug=NAMES[model_id].lower().replace(" ", "_"),
        display_name=NAMES[model_id],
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


def _db(allow_ids):
    allow_result = MagicMock()
    allow_result.scalars.return_value.all.return_value = list(allow_ids)
    empty_result = MagicMock()
    empty_result.scalars.return_value.all.return_value = []
    empty_result.scalar_one_or_none.return_value = None
    db = AsyncMock()
    db.execute = AsyncMock(side_effect=[allow_result] + [empty_result] * 20)
    return db


def _cfg(primary=None):
    return types.SimpleNamespace(
        id=uuid.uuid4(),
        project_id=uuid.uuid4(),
        primary_model_id=primary,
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


async def _assemble(model_ids, instant, primary=None, overview=None, pin=None):
    async def _profiles(db, project_id, allow_ids):
        profiles = [_profile(mid) for mid in allow_ids]
        if overview:
            profiles[0].overview = overview
        return profiles

    with patch.object(A, "_load_model_profiles", side_effect=_profiles), \
         patch.object(A, "list_glossary_cards", AsyncMock(return_value=[])), \
         patch.object(A, "retrieve_alias_maps", AsyncMock(return_value=[])), \
         patch.object(A, "_conversation_history", AsyncMock(return_value=[])), \
         patch("shared.config.resolver.get_setting", _setting(ZONES)):
        return await assemble_prompt(
            _db(model_ids), _cfg(primary), conversation=AgentConversation(id=uuid.uuid4()),
            user_message="revenue last month", reference_instant=instant, pinned_model_id=pin,
        )


@pytest.mark.asyncio
async def test_models_in_different_zones_each_get_their_own_date():
    bundle = await _assemble([TOKYO_ID, LA_ID], NEAR_MIDNIGHT, primary=LA_ID)

    assert bundle.reference_instant == NEAR_MIDNIGHT
    assert bundle.reference_dates == {
        str(TOKYO_ID): ("Asia/Tokyo", date(2026, 10, 4)),
        str(LA_ID): ("America/Los_Angeles", date(2026, 10, 3)),
    }
    anchor = bundle.date_anchor
    tokyo_block = anchor.index("Tokyo Sales")
    la_block = anchor.index("LA Sales")
    tokyo_text = anchor[tokyo_block:la_block] if tokyo_block < la_block else anchor[tokyo_block:]
    la_text = anchor[la_block:tokyo_block] if la_block < tokyo_block else anchor[la_block:]
    assert "CURRENT_DATE = 2026-10-04" in tokyo_text
    assert "TIMEZONE = Asia/Tokyo" in tokyo_text
    assert "CURRENT_DATE = 2026-10-03" in la_text
    assert "TIMEZONE = America/Los_Angeles" in la_text
    assert anchor in bundle.user

    # The narrator reads the date of the model the plan used.
    assert "CURRENT_DATE = 2026-10-03" in bundle.narration_system
    tokyo_narration = model_narration_system(bundle, str(TOKYO_ID).upper())
    assert "CURRENT_DATE = 2026-10-04" in tokyo_narration
    assert "TIMEZONE = Asia/Tokyo" in tokyo_narration
    from src.api.conversations import _repair_system
    assert _repair_system(bundle, {"query": {"model_id": str(TOKYO_ID)}}) == tokyo_narration
    assert model_narration_system(bundle, LA_ID) == bundle.narration_system
    assert model_reference(bundle, TOKYO_ID) == (
        str(TOKYO_ID), ("Asia/Tokyo", date(2026, 10, 4)),
    )


@pytest.mark.asyncio
async def test_models_in_one_zone_keep_the_single_anchor():
    bundle = await _assemble([LONDON_ID, LONDON_2_ID], NEAR_MIDNIGHT)

    assert bundle.date_anchor == _format_date_anchor(
        date(2026, 10, 4), "Europe/London", NEAR_MIDNIGHT,
    )
    assert bundle.narration_system_by_model == {}


@pytest.mark.asyncio
async def test_the_judge_rebuild_reuses_the_turn_instant():
    """A rebuild after the clock moved past midnight still sees the turn's dates."""
    turn_instant = datetime(2031, 1, 1, 0, 5, tzinfo=timezone.utc)
    first = await _assemble([LONDON_ID], turn_instant)
    rebuilt = await _assemble([LONDON_ID], turn_instant)

    assert first.date_anchor == rebuilt.date_anchor
    assert "CURRENT_DATE = 2031-01-01" in rebuilt.date_anchor
    assert rebuilt.narration_system == first.narration_system


@pytest.mark.asyncio
async def test_run_turn_builds_the_prompt_on_the_callers_instant():
    model_id = uuid.uuid4()
    bundle = types.SimpleNamespace(
        system="system",
        user="user",
        narration_system="narration",
        allow_list_model_ids=[model_id],
        model_profiles=[],
        persona_scopes=None,
        prior_questions=[],
        previous_plan=None,
    )
    assembler = AsyncMock(return_value=bundle)
    adapter = MagicMock()
    adapter.complete = AsyncMock(return_value=(
        '{"refuse": {"reason": "out_of_scope", '
        '"message": "This test does not run a query."}}'
    ))
    adapter.last_usage = {"input_tokens": 1, "output_tokens": 1}
    cfg = types.SimpleNamespace(
        project_id=uuid.uuid4(),
        judge_mode="async",
        safety_policy="",
        max_query_complexity=0,
        chart_type_selector="none",
        agent_output_format="plain",
    )
    conversation = types.SimpleNamespace(
        id=uuid.uuid4(), persona_id=None, pinned_model_id=None,
    )

    with patch("src.pipeline.assemble_prompt", assembler), \
         patch("src.pipeline.resolve_agent_llm_failover_configs", AsyncMock(return_value=[
             types.SimpleNamespace(provider="test", model_name="planner", timeout_seconds=30)
         ])), \
         patch("src.pipeline.build_adapter", return_value=adapter), \
         patch("src.pipeline.RetryingAdapter", side_effect=lambda value: value), \
         patch("src.pipeline.check_budget", AsyncMock(return_value=None)):
        await run_turn(
            db=AsyncMock(),
            cfg=cfg,
            conversation=conversation,
            user_message="This test does not run a query.",
            jwt_token="token",
            reference_instant=NEAR_MIDNIGHT,
        )

    assert assembler.await_args.kwargs["reference_instant"] == NEAR_MIDNIGHT


@pytest.mark.asyncio
@pytest.mark.parametrize("catalogue_topic", [None, "models"])
async def test_the_streaming_judge_rebuilds_on_the_turns_instant(catalogue_topic):
    from src.api import conversations
    from src.sse.events import EventPublisher
    from tests.test_bug_8290_judge_pending_lifecycle import (
        _cfg as _judge_cfg,
        _drain_events,
        _stream_outcome,
        _turn,
    )
    from src.judge.judge import JudgeOutcome

    cfg = _judge_cfg("transparent", judge_mode="sync")
    conv = types.SimpleNamespace(
        id=uuid.uuid4(), project_id=cfg.project_id, persona_id=None,
        caller_ref="u", title="t", last_active_at=None, model_personas={},
        pinned_model_id=None,
    )
    turn = _turn("ok")
    turn.conversation_id = conv.id
    from shared.tests.scoped_records import scoped_scalar

    db = AsyncMock()
    cfg_result = MagicMock()
    cfg_result.scalar_one_or_none.return_value = cfg
    db.execute = AsyncMock(return_value=cfg_result)
    db.get = AsyncMock(return_value=conv)
    db.scalar = AsyncMock(side_effect=scoped_scalar(db))
    db.refresh = AsyncMock()
    db.commit = AsyncMock()

    async def _gen(*a, **kw):
        yield db

    outcome = _stream_outcome()
    if catalogue_topic:
        outcome.plan = {"describe_model": {"model_id": "m1", "topic": catalogue_topic}}
    run_turn_mock = AsyncMock(return_value=outcome)
    assembler = AsyncMock(return_value=types.SimpleNamespace(
        system="sys", system_sections=[("## PROJECT CONTEXT", "sys")],
        grounding_matches="", date_anchor="anchor", narration_system="narration",
    ))
    publisher = EventPublisher()
    with (
        patch.object(conversations, "get_tenant_db", _gen),
        patch.object(conversations, "run_turn", run_turn_mock),
        patch.object(conversations, "persist_turn", AsyncMock(return_value=turn)),
        patch("src.prompt.assembler.assemble_prompt", assembler),
        patch.object(conversations, "run_judge", AsyncMock(
            return_value=JudgeOutcome(verdict="pass", reasoning="r", metrics={}),
        )),
        patch.object(conversations, "_prior_turns_for_judge", AsyncMock(return_value=[])),
        patch.object(conversations, "record_turn_cost", AsyncMock()),
        patch.object(conversations, "dispatch_event", AsyncMock()),
    ):
        await conversations._run_turn_into_publisher(
            tenant_id="t",
            project_id=cfg.project_id,
            conversation_id=conv.id,
            turn_index=0,
            user_message="What is revenue?",
            jwt_token="jwt",
            started=0.0,
            publisher=publisher,
            caller_owner=None,
        )
    await _drain_events(publisher)

    instant = run_turn_mock.await_args.kwargs["reference_instant"]
    assert instant.tzinfo is not None
    assert assembler.await_args.kwargs["reference_instant"] == instant
    # Bug-10677: streaming and synchronous judges require the same governed
    # catalogue only when verifying a model-list answer.
    assert assembler.await_args.kwargs.get("include_selectable_catalogue", False) is (catalogue_topic == "models")


@pytest.mark.asyncio
async def test_the_anchor_states_the_time_of_day():
    """Two instants on the same day give different "up to now" anchors."""
    morning = await _assemble([LONDON_ID], datetime(2026, 10, 3, 8, 0, tzinfo=timezone.utc))
    evening = await _assemble([LONDON_ID], datetime(2026, 10, 3, 18, 0, tzinfo=timezone.utc))
    assert "REFERENCE_INSTANT = 2026-10-03T08:00:00+00:00" in morning.date_anchor
    assert "REFERENCE_INSTANT = 2026-10-03T18:00:00+00:00" in evening.date_anchor
    assert "REFERENCE_INSTANT = 2026-10-03T18:00:00+00:00" in evening.narration_system


@pytest.mark.asyncio
async def test_a_judge_rebuild_with_frozen_dates_ignores_a_changed_zone():
    async def _profiles(db, project_id, allow_ids):
        return [_profile(mid) for mid in allow_ids]

    frozen = {str(TOKYO_ID): ("Asia/Tokyo", date(2026, 10, 4))}
    reader = AsyncMock(return_value="America/Los_Angeles")
    with patch.object(A, "_load_model_profiles", side_effect=_profiles), \
         patch.object(A, "list_glossary_cards", AsyncMock(return_value=[])), \
         patch.object(A, "retrieve_alias_maps", AsyncMock(return_value=[])), \
         patch.object(A, "_conversation_history", AsyncMock(return_value=[])), \
         patch("shared.config.resolver.get_setting", reader):
        bundle = await assemble_prompt(
            _db([TOKYO_ID]), _cfg(), conversation=AgentConversation(id=uuid.uuid4()),
            user_message="revenue last month", reference_instant=NEAR_MIDNIGHT,
            reference_dates=frozen,
        )
    reader.assert_not_awaited()
    assert bundle.reference_dates == frozen
    assert "CURRENT_DATE = 2026-10-04" in bundle.date_anchor
    assert "TIMEZONE = Asia/Tokyo" in bundle.date_anchor


def test_an_outcome_carries_the_turns_dates():
    from src.pipeline import _TURN_REFERENCE_DATES, TurnOutcome

    frozen = {str(LONDON_ID): ("Europe/London", date(2026, 10, 3))}
    token = _TURN_REFERENCE_DATES.set(frozen)
    try:
        outcome = TurnOutcome(
            answer_text="", status="ok", plan=None, semantic_query=None,
            routed_sql=None, route=None, rows_returned=0, guardrail_actions=[],
        )
    finally:
        _TURN_REFERENCE_DATES.reset(token)
    assert outcome.reference_dates == frozen


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", ["rest", "stream"])
@pytest.mark.parametrize("case,mode", [
    ("model", "sync"), ("models", "sync"), ("missing", "sync"),
    ("definition", "sync"), ("missing", "async"), ("models", "async"),
    ("missing", "off"),
])
async def test_metadata_release_uses_original_evidence(transport, case, mode):
    from fastapi import BackgroundTasks
    from src.api import conversations
    from src.auth.middleware import CurrentUser
    from src.exec.model_surface import ExecutorSurfaceUnavailable
    from src.pipeline import _run_describe_model_branch
    from src.sse.events import EventPublisher
    from src.tools.spec import DescribeModelToolCall
    from shared.tests.scoped_records import scoped_scalar
    from tests.test_bug_8290_judge_pending_lifecycle import _cfg as judge_cfg, _drain_events, _turn

    cfg = judge_cfg(judge_mode=mode)
    cfg.judge_rubric_id = None
    conv = types.SimpleNamespace(
        id=uuid.uuid4(), project_id=cfg.project_id, persona_id=None, caller_ref="u",
        caller_kind="tenant_user", title="Sales", model_personas={}, pinned_model_id=LA_ID,
    )
    db = AsyncMock()
    result = MagicMock()
    result.scalar_one_or_none.return_value = cfg
    result.scalars.return_value.all.return_value = [LA_ID]
    db.execute.return_value = result
    turn = _turn("ok")
    turn.conversation_id = conv.id
    db.get.side_effect = lambda model, key: conv if model is AgentConversation else turn
    db.scalar = scoped_scalar(db)

    async def tenant_db(*args, **kwargs):
        yield db

    overview = "Retail sales across the Pacific coast."
    bundle = await _assemble([LA_ID, TOKYO_ID], NEAR_MIDNIGHT, overview=overview, pin=LA_ID)
    other = A.SelectableModelInfo(TOKYO_ID, "Tokyo Sales", overview="Japan retail network.")
    topic = "models" if case == "models" else "model"
    with patch("src.pipeline.load_selectable_models", AsyncMock(return_value=[other])):
        outcome = await _run_describe_model_branch(
            cfg, DescribeModelToolCall(str(LA_ID), "", topic=topic), "jwt", None,
            prompt_messages=None, llm_raw_response=None, model_persona_id=None,
            bundle=bundle, db=db,
        )
    if case in {"missing", "definition"}:
        outcome.judge_bundle = None
    if case == "definition":
        outcome.plan = {"describe_model": {"model_id": str(LA_ID)}}
        outcome.definition_evidence = {"definition_text": "Revenue less approved returns."}
        outcome.answer_text = "Net revenue"
    turn.answer_text, turn.llm_plan = outcome.answer_text, outcome.plan
    adapter = MagicMock()
    adapter.complete = AsyncMock(return_value='{"verdict":"pass","reasoning":"ok","metrics":{}}')
    adapter.last_usage = {"input_tokens": 0, "output_tokens": 0}
    background = BackgroundTasks()
    pending = []
    with (
        patch.object(conversations, "get_tenant_db", tenant_db),
        patch.object(conversations, "_require_project_access_and_agent", AsyncMock(return_value=cfg)),
        patch.object(conversations, "_reserve_turn", AsyncMock(return_value=conversations._TurnReservation(
            turn_index=0, existing_turn_id=turn.id, existing_status="streaming", is_duplicate=False,
        ))),
        patch.object(conversations, "run_turn", AsyncMock(return_value=outcome)),
        patch.object(conversations, "persist_turn", AsyncMock(return_value=turn)),
        patch.object(A, "load_executor_surfaces", AsyncMock(side_effect=ExecutorSurfaceUnavailable([LA_ID], ["offline"]))),
        patch.object(A, "_load_model_profiles", AsyncMock(return_value=[_profile(LA_ID)])),
        patch.object(conversations, "_prior_turns_for_judge", AsyncMock(return_value=[])),
        patch.object(conversations, "_spawn_background", pending.append),
        patch.object(conversations, "dispatch_event", AsyncMock()),
        patch("src.judge.judge.resolve_agent_llm_config", AsyncMock(return_value=types.SimpleNamespace(provider="mock"))),
        patch("src.judge.judge.build_adapter", return_value=adapter),
        patch("src.judge.judge._resolve_judge_context_mode", AsyncMock(return_value="distilled")),
    ):
        if transport == "rest":
            response = await conversations.send_message(
                cfg.project_id, conv.id, conversations.MessageSend(text="Describe the model"),
                background, current_user=CurrentUser(user_id="u", tenant_id="t", email="u@example.com",
                                                     role="tenant_admin"), idempotency_key=None,
            )
            delivered = response.answer_text
            await background()
        else:
            publisher = EventPublisher()
            await conversations._run_turn_into_publisher(
                tenant_id="t", project_id=cfg.project_id, conversation_id=conv.id,
                turn_index=0, user_message="Describe the model", jwt_token="jwt",
                started=0.0, publisher=publisher, caller_owner=("tenant_user", "u"),
            )
            events = await _drain_events(publisher)
            delivered = next(e["data"]["answer_text"] for e in events if e["event"] == "turn.completed")
        for task in pending:
            await task

    blocked = case == "missing" and mode == "sync"
    assert turn.status == ("judge_blocked" if blocked else "ok")
    if blocked:
        assert outcome.answer_text not in delivered
    else:
        assert delivered == outcome.answer_text
    if case == "missing":
        assert turn.judge_verdict == (None if mode == "off" else "unknown")
        adapter.complete.assert_not_awaited()
    else:
        assert turn.judge_verdict == "pass"
        prompt = adapter.complete.await_args.args[1]
        if case == "definition":
            assert outcome.definition_evidence["definition_text"] in prompt
            assert "definition_receipt" not in turn.llm_plan
        else:
            context = prompt.split("## 3. AGENT OUTPUT")[0]
            assert overview in context and bundle.date_anchor in context
            assert (other.overview in context) == (case == "models")
            assert other.overview not in str(turn.llm_plan)
