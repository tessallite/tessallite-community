"""Bug-10077 — a conversation pinned to a model the agent cannot use is
refused with the reason, never answered from the project default.

Live case: the Excel add-in pinned "Investor Demo — Authoring Sandbox"
(not enabled for the agent in project1); the planner silently answered from
modely for 24 conversations.
"""
from __future__ import annotations

import types
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.pipeline import run_turn

ENABLED_MODEL = uuid.uuid4()
PINNED_NOT_ENABLED = uuid.uuid4()


def _cfg():
    return types.SimpleNamespace(
        id=uuid.uuid4(), project_id=uuid.uuid4(), judge_mode="async",
        safety_policy="", max_query_complexity=0,
        chart_type_selector="none", agent_output_format="plain", include_data_table=False,
    )


def _bundle(allow_ids):
    return types.SimpleNamespace(
        system="system", user="user", narration_system="narration",
        allow_list_model_ids=list(allow_ids), model_profiles=[], persona_scopes=None,
        prior_questions=[], previous_plan=None,
    )


def _db(display_name="Investor Demo — Authoring Sandbox"):
    db = AsyncMock()
    db.get = AsyncMock(return_value=types.SimpleNamespace(display_name=display_name, slug="demo"))
    return db


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "allow_ids", [[ENABLED_MODEL], []],
    ids=["another model is available", "no model is available (Bug-19737)"],
)
async def test_pin_to_a_model_not_enabled_for_the_agent_is_refused_with_the_reason(allow_ids):
    adapter = MagicMock()
    adapter.complete = AsyncMock(side_effect=AssertionError("planner must not be called"))
    with patch("src.pipeline.assemble_prompt", AsyncMock(return_value=_bundle(allow_ids))), \
         patch("src.pipeline.build_adapter", return_value=adapter), \
         patch("src.pipeline.check_budget", AsyncMock(return_value=None)):
        outcome = await run_turn(
            db=_db(), cfg=_cfg(),
            conversation=types.SimpleNamespace(
                id=uuid.uuid4(), persona_id=None, pinned_model_id=PINNED_NOT_ENABLED,
            ),
            user_message="trend of base amount in the last 12 months",
            jwt_token="token",
        )

    assert outcome.status == "refused"
    assert outcome.plan == {"tool": "refuse", "reason": "pinned_model_not_enabled"}
    assert "Investor Demo — Authoring Sandbox" not in outcome.answer_text
    assert str(PINNED_NOT_ENABLED) not in outcome.answer_text
    assert "not enabled for the conversational agent" in outcome.answer_text
    assert "Agent Setup" in outcome.answer_text
    assert outcome.semantic_query is None and outcome.rows_returned == 0
    adapter.complete.assert_not_called()


@pytest.mark.asyncio
async def test_pin_to_an_enabled_model_is_not_refused_by_this_check():
    """The pin narrows to that model; the turn proceeds (here it stops at the
    next gate, LLM configuration, which proves the pin check let it through)."""
    with patch("src.pipeline.assemble_prompt", AsyncMock(return_value=_bundle([ENABLED_MODEL]))), \
         patch("src.pipeline.resolve_agent_llm_failover_configs",
               AsyncMock(side_effect=ValueError("no llm configured"))):
        outcome = await run_turn(
            db=_db(), cfg=_cfg(),
            conversation=types.SimpleNamespace(
                id=uuid.uuid4(), persona_id=None, pinned_model_id=ENABLED_MODEL,
            ),
            user_message="trend of base amount in the last 12 months",
            jwt_token="token",
        )

    assert outcome.plan["reason"] == "no_llm_config"
