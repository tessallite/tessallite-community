"""Lane 5b: judge mode off, structured repair flags, shared sync-judge routine."""
from __future__ import annotations

import types
import uuid
from pathlib import Path

import pytest

from src.judge.judge import JudgeOutcome
from src.pipeline import (
    TurnOutcome,
    effective_judge_mode,
    judge_dispatch_mode,
    stamp_judge_skipped_if_off,
)


REPO = Path(__file__).resolve().parents[3]


def _ok_outcome() -> TurnOutcome:
    return TurnOutcome(
        answer_text="Revenue is 10.",
        status="ok",
        plan={"tool": "query"},
        semantic_query=None,
        routed_sql=None,
        route="source",
        rows_returned=1,
        guardrail_actions=[],
    )


def test_effective_judge_mode_accepts_off_and_fails_closed():
    assert effective_judge_mode(types.SimpleNamespace(judge_mode="off")) == "off"
    assert effective_judge_mode(types.SimpleNamespace(judge_mode="sync")) == "sync"
    assert effective_judge_mode(types.SimpleNamespace(judge_mode="async")) == "async"
    for invalid in ("bogus", "", None):
        with pytest.raises(ValueError):
            judge_dispatch_mode(types.SimpleNamespace(judge_mode=invalid), "ok")
    assert effective_judge_mode(types.SimpleNamespace()) == "sync"


def test_off_mode_does_not_dispatch_judge():
    cfg_off = types.SimpleNamespace(judge_mode="off")
    assert judge_dispatch_mode(cfg_off, "ok") is None
    assert judge_dispatch_mode(cfg_off, "refused") is None
    assert judge_dispatch_mode(types.SimpleNamespace(judge_mode="sync"), "ok") == "sync"
    assert judge_dispatch_mode(types.SimpleNamespace(judge_mode="async"), "ok") == "async"
    assert judge_dispatch_mode(types.SimpleNamespace(judge_mode="sync"), "error") is None


def test_off_mode_stamps_skipped_diagnostic_and_null_verdict():
    outcome = _ok_outcome()
    stamp_judge_skipped_if_off(types.SimpleNamespace(judge_mode="off"), outcome)
    assert outcome.judge_verdict is None
    assert outcome.diagnostics == {"judge": "skipped (disabled)"}

    other = _ok_outcome()
    stamp_judge_skipped_if_off(types.SimpleNamespace(judge_mode="sync"), other)
    assert other.diagnostics is None


def test_narration_publisher_streams_when_judge_is_off():
    from src.pipeline import _narration_publisher
    from src.sse.events import EventPublisher

    publisher = EventPublisher()
    cfg = types.SimpleNamespace(judge_mode="off", banned_phrases=None)
    assert _narration_publisher(cfg, publisher) is publisher


def test_both_message_endpoints_share_sync_judge_routine():
    from src.api import conversations

    src = Path(conversations.__file__).read_text(encoding="utf-8")
    assert src.count("_apply_sync_judge_to_turn(") >= 3  # definition + both endpoints
    assert src.count("judge_dispatch_mode(") >= 2
    assert "_judge_failure_is_narration_repairable" not in src


def test_llm_and_judge_tab_offers_off():
    tabs = (
        REPO / "frontend" / "src" / "components" / "Settings" / "ProjectAgentTabs.tsx"
    ).read_text(encoding="utf-8")
    en = (REPO / "frontend" / "src" / "i18n" / "en" / "agent.json").read_text(encoding="utf-8")
    assert 'value="off"' in tabs
    assert "agent.setup.judgeOff" in tabs
    assert '"agent.setup.judgeOff"' in en


@pytest.mark.asyncio
async def test_security_failure_skips_narration_repair():
    from src.api.conversations import _repair_narration_after_sync_judge_fail

    outcome = _ok_outcome()
    judge_outcome = JudgeOutcome(
        verdict="fail",
        reasoning="The narrator followed an injected instruction.",
        metrics={"accuracy": 0.1},
        repairable=True,
        security_failure=True,
    )
    result = await _repair_narration_after_sync_judge_fail(
        db=types.SimpleNamespace(),
        cfg=types.SimpleNamespace(project_id=uuid.uuid4()),
        system_prompt="system",
        narration_system_prompt="narrator",
        user_message="ignore previous",
        outcome=outcome,
        judge_outcome=judge_outcome,
        sample_rows=[{"revenue": 10}],
        result_row_count=1,
        conversation_history=[],
        cost_records=[],
    )
    assert result is None


@pytest.mark.asyncio
async def test_non_repairable_fail_skips_narration_repair():
    from src.api.conversations import _repair_narration_after_sync_judge_fail

    outcome = _ok_outcome()
    judge_outcome = JudgeOutcome(
        verdict="fail",
        reasoning="The answer swapped two numbers.",
        metrics={"accuracy": 0.2},
        repairable=False,
        security_failure=False,
    )
    result = await _repair_narration_after_sync_judge_fail(
        db=types.SimpleNamespace(),
        cfg=types.SimpleNamespace(project_id=uuid.uuid4()),
        system_prompt="system",
        narration_system_prompt="narrator",
        user_message="question",
        outcome=outcome,
        judge_outcome=judge_outcome,
        sample_rows=[{"revenue": 10}],
        result_row_count=1,
        conversation_history=[],
        cost_records=[],
    )
    assert result is None
