import pytest
from pydantic import ValidationError

from src.api.agent_config import AgentConfigPatch, AgentConfigUpsert
from src.api.conversations import FeedbackBody
from src.api.input_limits import FEEDBACK_CHARACTERS, RUBRIC_BYTES
from src.api.rubrics import RubricBody


def test_agent_config_accepts_tessallite_chart_palette():
    assert AgentConfigUpsert(chart_color_palette="tessallite").chart_color_palette == "tessallite"
    assert AgentConfigPatch(chart_color_palette="tessallite").chart_color_palette == "tessallite"


def test_agent_config_rejects_unknown_chart_palette():
    try:
        AgentConfigUpsert(chart_color_palette="unknown")
    except ValidationError:
        return
    raise AssertionError("unknown chart palette should be rejected")


@pytest.mark.parametrize("fields", [
    {"enabled": None}, {"agent_role": None}, {"feedback_enabled": None},
    {"judge_mode": None}, {"judge_mode": "other"}, {"conversation_retention_days": 0},
    {"conversation_retention_days": 10**9}, {"session_history_depth": 101},
    {"session_history_depth": 0}, {"daily_cost_budget_usd": -1},
    {"daily_cost_budget_usd": 0.001}, {"daily_cost_budget_usd": 100_000_000},
    {"daily_token_budget": 2**31}, {"max_query_complexity": -1},
    {"display_name": "d" * 256}, {"default_locale": "x" * 17},
])
def test_invalid_settings_are_refused_before_persistence(fields):
    for schema in (AgentConfigPatch, AgentConfigUpsert):
        with pytest.raises(ValidationError):
            schema(**fields)


def test_rubric_rejects_unrenderable_and_oversized_instructions():
    for section in ({"title": [1]}, {"body": "x" * RUBRIC_BYTES}):
        with pytest.raises(ValidationError):
            RubricBody(name="Quality", sections=[section])


def test_feedback_comment_limit_allows_the_boundary():
    comment = "x" * FEEDBACK_CHARACTERS
    assert FeedbackBody(vote="up", comment=comment).comment == comment
    with pytest.raises(ValidationError):
        FeedbackBody(vote="up", comment=comment + "x")
