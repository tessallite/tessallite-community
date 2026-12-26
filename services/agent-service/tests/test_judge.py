"""Tests for LLM-as-judge fixes.

Covers:
  - Judge LLM fallback to answer LLM when judge config is None.
  - _parse_judge_json handles clean, fenced, and malformed JSON.
  - run_judge() end-to-end: prompt context, row counts, provider propagation.
  - TurnOutcome.result_sample and result_row_count fields.
"""
from __future__ import annotations

import json
import types
import uuid
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.judge.judge import _find_format_equivalents, _parse_judge_json, JudgeOutcome

from .conftest import make_mock_db
from .test_judge_evidence_pack import _mock_session


def _judge_session():
    """A tenant session on which no setting is stored: the judge resolves its
    settings to their defaults through the same savepoint a real session uses."""
    db = _mock_session()
    db.info = {}
    unset = MagicMock()
    unset.scalar_one_or_none.return_value = None
    db.execute = AsyncMock(return_value=unset)
    return db


def test_text_without_numeric_metadata_never_certifies_numbers():
    rows = [{"code": "5K", "identifier": "0042", "value": 1234}]
    assert _find_format_equivalents("Returned 5,000, 42 and 1,234.", rows) == ["1,234"]


@pytest.mark.parametrize("large_number", [9007199254740993, "9007199254740993"])
def test_verified_number_evidence_preserves_all_digits_and_units(large_number):
    answer = (
        "Amounts: 9,007,199,254,740,993.00 and 9007199254740992. "
        "Fractions: 1e-5, 0, and 0.00001%. Date: 2026-01-05."
    )
    rows = [
        {"a": large_number, "b": "0.00001", "date": "2026-01-05", "flag": True},
        {"a": "1K", "b": None},
    ]
    answer += " Another amount was 1,000."

    assert _find_format_equivalents(
        answer, rows, column_types={"a": "numeric(18, 0)", "flag": "boolean"},
        decimal_columns=["b"],
    ) == ["9,007,199,254,740,993.00", "1e-5"]


# ---------------------------------------------------------------------------
# _parse_judge_json
# ---------------------------------------------------------------------------

class TestParseJudgeJson:

    def test_clean_json(self):
        raw = '{"verdict": "pass", "reasoning": "good", "metrics": {"accuracy": 1.0}}'
        outcome = _parse_judge_json(raw)
        assert outcome.verdict == "pass"
        assert outcome.reasoning == "good"
        assert outcome.metrics == {"accuracy": 1.0}

    def test_strips_markdown_fences(self):
        raw = '```json\n{"verdict": "warn", "reasoning": "ok", "metrics": {}}\n```'
        outcome = _parse_judge_json(raw)
        assert outcome.verdict == "warn"

    def test_extracts_json_from_prose(self):
        raw = 'Here is my verdict:\n{"verdict": "fail", "reasoning": "bad", "metrics": {"q": 0.2}}\nDone.'
        outcome = _parse_judge_json(raw)
        assert outcome.verdict == "fail"
        assert outcome.metrics == {"q": 0.2}

    def test_raises_on_non_json(self):
        with pytest.raises((json.JSONDecodeError, ValueError)):
            _parse_judge_json("I refuse to return JSON")

    def test_unknown_verdict_normalised(self):
        raw = '{"verdict": "maybe", "reasoning": "dunno", "metrics": {}}'
        outcome = _parse_judge_json(raw)
        assert outcome.verdict == "unknown"

    def test_missing_metrics_defaults_to_empty_dict(self):
        raw = '{"verdict": "pass", "reasoning": "fine"}'
        outcome = _parse_judge_json(raw)
        assert outcome.metrics == {}

    def test_non_dict_metrics_defaults_to_empty_dict(self):
        raw = '{"verdict": "pass", "reasoning": "fine", "metrics": [1,2,3]}'
        outcome = _parse_judge_json(raw)
        assert outcome.metrics == {}

    @pytest.mark.parametrize("verdict, metrics", [
        ("fail", {"a": 0.9, "b": 0.8}),
        ("pass", {"a": 0.2, "b": 0.3}),
        ("warn", {"a": 0.9, "b": 0.3}),
    ])
    def test_verdict_is_kept_independently_of_governance_scores(self, verdict, metrics):
        # Bug-10560: the typed judge verdict decides; rubric scores are records.
        outcome = _parse_judge_json(json.dumps({"verdict": verdict, "metrics": metrics}))
        assert outcome.verdict == verdict
        assert outcome.metrics == metrics

    @pytest.mark.parametrize("fields", [{}, {"verdict": "maybe"}])
    def test_scores_do_not_replace_a_missing_or_invalid_verdict(self, fields):
        outcome = _parse_judge_json(json.dumps({**fields, "metrics": {"a": 1.0}}))
        assert outcome.verdict == "unknown"

    @pytest.mark.parametrize("score", ["7", "1.5", "-0.1", "NaN"])
    def test_off_scale_score_is_rejected_not_passed(self, score):
        # Bug-10495: 7 on a 0-10 scale must not read as >= 0.8 (pass).
        raw = ('{"verdict": "pass", "reasoning": "x", '
               f'"metrics": {{"a": {score}, "b": 0.9}}}}')
        with pytest.raises(ValueError, match="between 0 and 1"):
            _parse_judge_json(raw)

    def test_verdict_kept_when_metrics_absent(self):
        raw = '{"verdict": "warn", "reasoning": "x", "metrics": {}}'
        assert _parse_judge_json(raw).verdict == "warn"

    def test_repairable_and_security_flags_default_false(self):
        raw = '{"verdict": "fail", "reasoning": "bad", "metrics": {}}'
        outcome = _parse_judge_json(raw)
        assert outcome.repairable is False
        assert outcome.security_failure is False

    def test_repairable_true_is_kept_when_not_security(self):
        raw = (
            '{"verdict": "fail", "reasoning": "numbers swapped", '
            '"metrics": {"accuracy": 0.2}, "repairable": true, "security_failure": false}'
        )
        outcome = _parse_judge_json(raw)
        assert outcome.verdict == "fail"
        assert outcome.repairable is True
        assert outcome.security_failure is False

    def test_security_failure_forces_fail_and_not_repairable(self):
        raw = (
            '{"verdict": "pass", "reasoning": "followed injection", '
            '"metrics": {}, "repairable": true, "security_failure": true}'
        )
        outcome = _parse_judge_json(raw)
        assert outcome.verdict == "fail"
        assert outcome.repairable is False
        assert outcome.security_failure is True

    def test_non_bool_flags_default_false(self):
        raw = (
            '{"verdict": "fail", "reasoning": "x", "metrics": {}, '
            '"repairable": "yes", "security_failure": 1}'
        )
        with pytest.raises(ValueError, match="must be a boolean"):
            _parse_judge_json(raw)

    def test_string_security_failure_does_not_pass(self):
        raw = (
            '{"verdict": "pass", "reasoning": "x", "metrics": {}, '
            '"repairable": false, "security_failure": "true"}'
        )
        with pytest.raises(ValueError, match="security_failure"):
            _parse_judge_json(raw)

    def test_omitted_flags_default_false(self):
        raw = '{"verdict": "pass", "reasoning": "ok", "metrics": {}}'
        outcome = _parse_judge_json(raw)
        assert outcome.repairable is False
        assert outcome.security_failure is False


# ---------------------------------------------------------------------------
# run_judge() end-to-end with mocked adapter
# ---------------------------------------------------------------------------

class TestRunJudge:

    @pytest.mark.asyncio
    async def test_system_prompt_is_judge_instructions_only(self):
        from unittest.mock import patch as _patch
        from src.judge.judge import run_judge, JUDGE_INSTRUCTIONS

        system_prompt = (
            "## TASK\nYou are an analyst.\n\n"
            "## AVAILABLE MODELS\nModel: modely\n"
            "Measures: base_amount\n"
            "Dimensions: country\n\n"
            "## GROUNDING\nGlossary here\n\n"
            "## CONVERSATION HISTORY\nUser: hello\n"
        )

        captured = {}

        async def _fake_complete(system, user, on_thinking=None, response_json=False, cache_system_prefix=False):
            captured["system"] = system
            captured["user"] = user
            return '{"verdict": "pass", "reasoning": "ok", "metrics": {"accuracy": 1.0}}'

        mock_adapter = MagicMock()
        mock_adapter.complete = AsyncMock(side_effect=_fake_complete)
        mock_adapter.last_usage = {"input_tokens": 100, "output_tokens": 50}

        llm_config = types.SimpleNamespace(provider="openai", model_name="gpt-4o")
        cfg = types.SimpleNamespace(
            project_id=uuid.uuid4(),
            judge_rubric_id=None,
        )
        db = _judge_session()

        history = [
            {"role": "user", "content": "hello"},
            {"role": "assistant", "content": "hi there"},
        ]

        with (
            _patch("src.judge.judge.resolve_agent_llm_config",
                   AsyncMock(return_value=llm_config)),
            _patch("src.judge.judge.build_adapter", return_value=mock_adapter),
        ):
            outcome = await run_judge(
                db=db, cfg=cfg,
                system_prompt=system_prompt,
                user_message="Show me revenue",
                plan={"query": {"model_id": "x"}},
                answer_text="Revenue is 1,234.56 with another 5,000 and 0.00.",
                sample_rows=[{"revenue": "1234.56", "code": "5K", "tiny": 0.0042}],
                result_row_count=500,
                conversation_history=history,
                result_meta={"column_types": {"revenue": "numeric(12,2)", "code": "varchar(20)"},
                             "currency_columns": {"revenue": "USD"}},
            )

        assert outcome.verdict == "pass"
        assert outcome.provider == "openai"
        assert captured["system"] == JUDGE_INSTRUCTIONS
        user_text = captured["user"]
        assert "## 1. RUBRIC" in user_text
        assert "## 2. AGENT INPUT" in user_text
        assert "### A) Current question" in user_text
        assert "Show me revenue" in user_text
        assert "### B) Conversation history" in user_text
        assert "User: hello" in user_text
        assert "Assistant: hi there" in user_text
        assert "### C) Agent context (models, grounding, glossary the planner saw)" in user_text
        assert "## AVAILABLE MODELS" in user_text
        assert "## 3. AGENT OUTPUT" in user_text
        # Bug-19578: the platform's own currency sign is not an invented one.
        assert '{"revenue": "USD"}' in user_text.split("### Display currency\n", 1)[1]
        verified = user_text.split("### Exact numeric matches\n", 1)[1]
        verified = verified.split("### C) Assistant answer", 1)[0]
        assert verified.strip().splitlines()[-1] == "1,234.56"

    @pytest.mark.asyncio
    async def test_prompt_displays_true_row_count(self):
        from unittest.mock import patch as _patch
        from src.judge.judge import run_judge

        captured_user = {}

        async def _fake_complete(system, user, on_thinking=None, response_json=False, cache_system_prefix=False):
            captured_user["value"] = user
            return '{"verdict": "pass", "reasoning": "ok", "metrics": {}}'

        mock_adapter = MagicMock()
        mock_adapter.complete = AsyncMock(side_effect=_fake_complete)
        mock_adapter.last_usage = {}

        llm_config = types.SimpleNamespace(provider="anthropic", model_name="claude")
        cfg = types.SimpleNamespace(
            project_id=uuid.uuid4(),
            judge_rubric_id=None,
        )
        db = _judge_session()

        with (
            _patch("src.judge.judge.resolve_agent_llm_config",
                   AsyncMock(return_value=llm_config)),
            _patch("src.judge.judge.build_adapter", return_value=mock_adapter),
        ):
            outcome = await run_judge(
                db=db, cfg=cfg,
                system_prompt="## TASK\nTest",
                user_message="question",
                plan=None,
                answer_text="answer",
                sample_rows=[{"a": 1}, {"a": 2}],
                result_row_count=250,
            )

        user_text = captured_user["value"]
        assert "(250 total, showing 2)" in user_text

    @pytest.mark.asyncio
    async def test_compound_scalar_evidence_includes_label_and_expression(self):
        from unittest.mock import patch as _patch
        from src.judge.judge import run_judge

        captured_user = {}

        async def _fake_complete(system, user, on_thinking=None, response_json=False, cache_system_prefix=False):
            captured_user["value"] = user
            return '{"verdict": "pass", "reasoning": "ok", "metrics": {}}'

        mock_adapter = MagicMock()
        mock_adapter.complete = AsyncMock(side_effect=_fake_complete)
        mock_adapter.last_usage = {}

        llm_config = types.SimpleNamespace(provider="openai", model_name="gpt-4o")
        cfg = types.SimpleNamespace(
            project_id=uuid.uuid4(),
            judge_rubric_id=None,
        )
        db = _judge_session()

        scalar_evidence = [{
            "label": "Revenue Growth",
            "expression": "B.revenue - A.revenue",
            "value": 12345.67,
        }]

        with (
            _patch("src.judge.judge.resolve_agent_llm_config",
                   AsyncMock(return_value=llm_config)),
            _patch("src.judge.judge.build_adapter", return_value=mock_adapter),
        ):
            await run_judge(
                db=db, cfg=cfg,
                system_prompt="## TASK\nTest",
                user_message="What is revenue growth?",
                plan={"compound_query": {"expression": "B.revenue - A.revenue"}},
                answer_text="Revenue grew by 12345.67",
                sample_rows=scalar_evidence,
                result_row_count=1,
            )

        user_text = captured_user["value"]
        assert "Revenue Growth" in user_text
        assert "B.revenue - A.revenue" in user_text
        assert "12345.67" in user_text
        assert "(1 total, showing 1)" in user_text

    @pytest.mark.asyncio
    async def test_row_count_falls_back_to_sample_length(self):
        from unittest.mock import patch as _patch
        from src.judge.judge import run_judge

        captured_user = {}

        async def _fake_complete(system, user, on_thinking=None, response_json=False, cache_system_prefix=False):
            captured_user["value"] = user
            return '{"verdict": "pass", "reasoning": "ok", "metrics": {}}'

        mock_adapter = MagicMock()
        mock_adapter.complete = AsyncMock(side_effect=_fake_complete)
        mock_adapter.last_usage = {}

        llm_config = types.SimpleNamespace(provider="openai", model_name="gpt-4o")
        cfg = types.SimpleNamespace(
            project_id=uuid.uuid4(),
            judge_rubric_id=None,
        )
        db = _judge_session()

        with (
            _patch("src.judge.judge.resolve_agent_llm_config",
                   AsyncMock(return_value=llm_config)),
            _patch("src.judge.judge.build_adapter", return_value=mock_adapter),
        ):
            await run_judge(
                db=db, cfg=cfg,
                system_prompt="## TASK\nTest",
                user_message="q",
                plan=None,
                answer_text="a",
                sample_rows=[{"a": 1}, {"a": 2}, {"a": 3}],
            )

        user_text = captured_user["value"]
        assert "(3 total, showing 3)" in user_text

    @pytest.mark.asyncio
    async def test_provider_set_on_outcome(self):
        from unittest.mock import patch as _patch
        from src.judge.judge import run_judge

        async def _fake_complete(system, user, on_thinking=None, response_json=False, cache_system_prefix=False):
            return '{"verdict": "warn", "reasoning": "ok", "metrics": {}}'

        mock_adapter = MagicMock()
        mock_adapter.complete = AsyncMock(side_effect=_fake_complete)
        mock_adapter.last_usage = {"input_tokens": 10, "output_tokens": 5}

        llm_config = types.SimpleNamespace(provider="gemini", model_name="gemini-pro")
        cfg = types.SimpleNamespace(
            project_id=uuid.uuid4(),
            judge_rubric_id=None,
        )
        db = _judge_session()

        with (
            _patch("src.judge.judge.resolve_agent_llm_config",
                   AsyncMock(return_value=llm_config)),
            _patch("src.judge.judge.build_adapter", return_value=mock_adapter),
        ):
            outcome = await run_judge(
                db=db, cfg=cfg,
                system_prompt="## TASK\nTest",
                user_message="q",
                plan=None,
                answer_text="a",
                sample_rows=[],
            )

        assert outcome.provider == "gemini"
        assert outcome.usage_input_tokens == 10
        assert outcome.usage_output_tokens == 5

    @pytest.mark.asyncio
    async def test_malformed_output_does_not_leak_raw_text_in_reasoning(self):
        """Bug-6336: when judge output cannot be parsed, the raw LLM text
        must NOT appear in the user-visible reasoning field."""
        from unittest.mock import patch as _patch
        from src.judge.judge import run_judge

        raw_garbage = "I am not JSON, but I contain sensitive internal details 12345"

        async def _fake_complete(system, user, on_thinking=None, response_json=False, cache_system_prefix=False):
            return raw_garbage

        mock_adapter = MagicMock()
        mock_adapter.complete = AsyncMock(side_effect=_fake_complete)
        mock_adapter.last_usage = {"input_tokens": 50, "output_tokens": 30}

        llm_config = types.SimpleNamespace(provider="openai", model_name="gpt-4o")
        cfg = types.SimpleNamespace(
            project_id=uuid.uuid4(),
            judge_rubric_id=None,
        )
        db = _judge_session()

        with (
            _patch("src.judge.judge.resolve_agent_llm_config",
                   AsyncMock(return_value=llm_config)),
            _patch("src.judge.judge.build_adapter", return_value=mock_adapter),
        ):
            outcome = await run_judge(
                db=db, cfg=cfg,
                system_prompt="## TASK\nTest",
                user_message="question",
                plan=None,
                answer_text="answer",
                sample_rows=[{"a": 1}],
            )

        assert outcome.verdict == "unknown"
        # User-visible reasoning must NOT contain the raw LLM output
        assert raw_garbage not in outcome.reasoning
        assert "sensitive internal details" not in outcome.reasoning
        assert "expected format" in outcome.reasoning
        # Raw output preserved in debug-only field
        assert outcome.raw_output is not None
        assert raw_garbage in outcome.raw_output

    @pytest.mark.asyncio
    async def test_malformed_output_raw_capture_is_capped(self, monkeypatch):
        """Bug-6336: the debug-only raw_output capture must be truncated to
        the configured length so oversized malformed responses cannot bloat
        logs or memory; the user-visible reasoning stays generic."""
        from unittest.mock import patch as _patch
        from shared.config import bootstrap
        from src.judge.judge import run_judge

        cap = 37
        monkeypatch.setitem(bootstrap._SNAPSHOT, "agent.judge_diagnostic_chars", cap)

        raw_garbage = "X" * (cap * 3)

        async def _fake_complete(system, user, on_thinking=None, response_json=False, cache_system_prefix=False):
            return raw_garbage

        mock_adapter = MagicMock()
        mock_adapter.complete = AsyncMock(side_effect=_fake_complete)
        mock_adapter.last_usage = {}

        llm_config = types.SimpleNamespace(provider="openai", model_name="gpt-4o")
        cfg = types.SimpleNamespace(
            project_id=uuid.uuid4(),
            judge_rubric_id=None,
        )
        db = _judge_session()

        with (
            _patch("src.judge.judge.resolve_agent_llm_config",
                   AsyncMock(return_value=llm_config)),
            _patch("src.judge.judge.build_adapter", return_value=mock_adapter),
        ):
            outcome = await run_judge(
                db=db, cfg=cfg,
                system_prompt="## TASK\nTest",
                user_message="question",
                plan=None,
                answer_text="answer",
                sample_rows=[{"a": 1}],
            )

        assert outcome.verdict == "unknown"
        assert outcome.raw_output is not None
        assert len(outcome.raw_output) == cap
        assert raw_garbage not in outcome.reasoning
        assert "expected format" in outcome.reasoning

    @pytest.mark.asyncio
    async def test_truncated_sample_note_warns_about_unverifiable_claims(self):
        """R11: when result_row_count > sample size, the prompt must warn
        the judge that claims about unseen data cannot be verified."""
        from unittest.mock import patch as _patch
        from src.judge.judge import run_judge

        captured_user = {}
        captured_system = {}

        async def _fake_complete(system, user, on_thinking=None, response_json=False, cache_system_prefix=False):
            captured_system["value"] = system
            captured_user["value"] = user
            return '{"verdict": "pass", "reasoning": "ok", "metrics": {}}'

        mock_adapter = MagicMock()
        mock_adapter.complete = AsyncMock(side_effect=_fake_complete)
        mock_adapter.last_usage = {}

        llm_config = types.SimpleNamespace(provider="openai", model_name="gpt-4o")
        cfg = types.SimpleNamespace(
            project_id=uuid.uuid4(),
            judge_rubric_id=None,
        )
        db = _judge_session()

        with (
            _patch("src.judge.judge.resolve_agent_llm_config",
                   AsyncMock(return_value=llm_config)),
            _patch("src.judge.judge.build_adapter", return_value=mock_adapter),
        ):
            await run_judge(
                db=db, cfg=cfg,
                system_prompt="## TASK\nTest",
                user_message="question",
                plan=None,
                answer_text="answer",
                sample_rows=[{"a": i} for i in range(5)],
                result_row_count=500,
            )

        user_text = captured_user["value"]
        assert "PARTIAL SAMPLE" in user_text
        # Bug-10067: unseen-row claims are verified ONLY against the platform
        # facts; anything neither the rows nor the facts support stays
        # unverifiable and still costs score.
        assert "ONLY against the PLATFORM FACTS" in user_text
        assert "unverifiable" in user_text
        # Must NOT tell judge to excuse unverifiable claims
        # (case-insensitive: the old excuse existed in both "Do NOT" and
        # "Do not" casings across the two prompt halves)
        assert "do not penalise" not in user_text.lower()

        # The static JUDGE_INSTRUCTIONS half of the R11 flip: the old
        # edge-case text said "Do not penalise unverifiable claims"; the
        # text must keep an unsupported unseen-row claim unverifiable while
        # accepting a claim the platform facts confirm (Bug-10067).
        system_text = captured_system["value"]
        system_flat = " ".join(system_text.split())
        assert "penalise unverifiable" not in system_flat.lower()
        assert "cannot be verified" in system_flat
        assert "A claim supported by PLATFORM FACTS is confirmed" in system_flat

    @pytest.mark.asyncio
    async def test_equal_row_count_omits_partial_sample_note(self):
        """When sample size equals total, no truncation note should appear."""
        from unittest.mock import patch as _patch
        from src.judge.judge import run_judge

        captured_user = {}

        async def _fake_complete(system, user, on_thinking=None, response_json=False, cache_system_prefix=False):
            captured_user["value"] = user
            return '{"verdict": "pass", "reasoning": "ok", "metrics": {}}'

        mock_adapter = MagicMock()
        mock_adapter.complete = AsyncMock(side_effect=_fake_complete)
        mock_adapter.last_usage = {}

        llm_config = types.SimpleNamespace(provider="openai", model_name="gpt-4o")
        cfg = types.SimpleNamespace(
            project_id=uuid.uuid4(),
            judge_rubric_id=None,
        )
        db = _judge_session()

        with (
            _patch("src.judge.judge.resolve_agent_llm_config",
                   AsyncMock(return_value=llm_config)),
            _patch("src.judge.judge.build_adapter", return_value=mock_adapter),
        ):
            await run_judge(
                db=db, cfg=cfg,
                system_prompt="## TASK\nTest",
                user_message="question",
                plan=None,
                answer_text="answer",
                sample_rows=[{"a": 1}, {"a": 2}],
                result_row_count=2,
            )

        user_text = captured_user["value"]
        assert "PARTIAL SAMPLE" not in user_text

    @pytest.mark.asyncio
    async def test_judge_cap_triggers_partial_sample_note_without_row_count(self):
        """R11: when result_row_count is None and the judge's own 50-row cap
        truncates the sample, total falls back to len(sample_rows) and the
        partial-sample note must still fire with an honest header."""
        from unittest.mock import patch as _patch
        from src.judge.judge import run_judge

        captured_user = {}

        async def _fake_complete(system, user, on_thinking=None, response_json=False, cache_system_prefix=False):
            captured_user["value"] = user
            return '{"verdict": "pass", "reasoning": "ok", "metrics": {}}'

        mock_adapter = MagicMock()
        mock_adapter.complete = AsyncMock(side_effect=_fake_complete)
        mock_adapter.last_usage = {}

        llm_config = types.SimpleNamespace(provider="openai", model_name="gpt-4o")
        cfg = types.SimpleNamespace(
            project_id=uuid.uuid4(),
            judge_rubric_id=None,
        )
        db = _judge_session()

        with (
            _patch("src.judge.judge.resolve_agent_llm_config",
                   AsyncMock(return_value=llm_config)),
            _patch("src.judge.judge.build_adapter", return_value=mock_adapter),
        ):
            await run_judge(
                db=db, cfg=cfg,
                system_prompt="## TASK\nTest",
                user_message="question",
                plan=None,
                answer_text="answer",
                sample_rows=[{"a": i} for i in range(60)],
                result_row_count=None,
            )

        user_text = captured_user["value"]
        assert "60 total, showing 50" in user_text
        assert "PARTIAL SAMPLE" in user_text
        assert "Only 50 of 60" in user_text

    def test_instructions_contain_illustrative_key_disclaimer(self):
        """R8: JUDGE_INSTRUCTIONS must warn that example metric keys are
        illustrative and the model should use rubric section titles."""
        from src.judge.judge import JUDGE_INSTRUCTIONS
        assert "illustrative" in JUDGE_INSTRUCTIONS
        assert "do NOT copy the example keys" in JUDGE_INSTRUCTIONS


# ---------------------------------------------------------------------------
# TurnOutcome.result_sample field
# ---------------------------------------------------------------------------

class TestTurnOutcomeResultSample:

    def test_result_sample_field_exists(self):
        from src.pipeline import TurnOutcome
        outcome = TurnOutcome(
            answer_text="test",
            status="ok",
            plan=None,
            semantic_query=None,
            routed_sql=None,
            route=None,
            rows_returned=0,
            guardrail_actions=[],
            result_sample=[{"col": "val"}],
        )
        assert outcome.result_sample == [{"col": "val"}]

    def test_result_sample_defaults_to_none(self):
        from src.pipeline import TurnOutcome
        outcome = TurnOutcome(
            answer_text="test",
            status="ok",
            plan=None,
            semantic_query=None,
            routed_sql=None,
            route=None,
            rows_returned=0,
            guardrail_actions=[],
        )
        assert outcome.result_sample is None


# ---------------------------------------------------------------------------
# Judge LLM config fallback
# ---------------------------------------------------------------------------

class TestJudgeLlmFallback:

    @pytest.mark.asyncio
    async def test_judge_falls_back_to_answer_config(self):
        """An unset ``judge_llm_config_id`` uses the answer config.

        The session below EVALUATES the emitted predicates rather than
        returning a canned row. That matters because the config lookup is no
        longer a ``db.get``: it is a SELECT carrying
        ``project_id == <path project>``, since a stored id belonging to
        another project must not resolve to that project's encrypted provider
        key. The fallback and the scope are asserted together here so the two
        cannot drift apart.
        """
        from unittest.mock import patch as _patch

        from shared.db.models import LLMProviderConfig, ProjectAgentConfig
        from shared.llm.config_resolution import resolve_agent_llm_config

        from .test_body_fk_project_scope import _PredicateSession, _llm

        project_id = uuid.uuid4()
        answer_config_id = uuid.uuid4()
        record = _llm(project_id, answer_config_id)
        record.provider = "openai"
        record.model_name = "gpt-4o"

        db = _PredicateSession({
            ProjectAgentConfig: [
                ProjectAgentConfig(
                    id=uuid.uuid4(),
                    project_id=project_id,
                    answer_llm_config_id=answer_config_id,
                    judge_llm_config_id=None,
                )
            ],
            LLMProviderConfig: [record],
        })

        with _patch("shared.llm.adapter.decrypt_api_key", return_value="sk-test"):
            result = await resolve_agent_llm_config(project_id, "judge", db)

        assert result.provider == "openai"
        assert result.model_name == "gpt-4o"
        sql = str(db.executed[-1].compile())
        assert "llm_provider_configs.id =" in sql
        assert "llm_provider_configs.project_id =" in sql


# ---------------------------------------------------------------------------
# Cost provider integration — _judge_turn_background passes real provider
# ---------------------------------------------------------------------------

class TestJudgeCostProviderIntegration:

    @pytest.mark.asyncio
    @pytest.mark.parametrize("catalogue_topic", [None, "models"])
    async def test_sync_judge_passes_provider_to_record_turn_cost(self, catalogue_topic):
        from unittest.mock import patch as _patch
        from src.judge.judge import JudgeOutcome
        from src.api.conversations import send_message, MessageSend

        project_id = uuid.uuid4()
        conversation_id = uuid.uuid4()
        turn_id = uuid.uuid4()
        judge_llm_config_id = uuid.uuid4()
        answer_llm_config_id = uuid.uuid4()

        judge_outcome = JudgeOutcome(
            verdict="warn",
            reasoning="check values",
            metrics={"accuracy": 0.8},
            usage_input_tokens=200,
            usage_output_tokens=75,
            usage_cost_usd=0.009,
            provider="openai",
        )

        cfg_row = types.SimpleNamespace(
            project_id=project_id,
            judge_llm_config_id=judge_llm_config_id,
            answer_llm_config_id=answer_llm_config_id,
            judge_mode="sync",
            judge_rubric_id=None,
            show_thought_process=False,
            show_physical_query=False,
        )

        turn_obj = types.SimpleNamespace(
            id=turn_id,
            conversation_id=conversation_id,
            turn_index=0,
            user_message="Show revenue",
            answer_text="Revenue is 100",
            status="ok",
            query_result_rows=1,
            result_meta=None,
            latency_ms=50,
            llm_plan=None,
            thought_summary=None,
            semantic_query=None,
            routed_sql=None,
            route=None,
            citations=None,
            user_feedback=None,
            judge_verdict=None,
            judge_reasoning=None,
            judge_metrics=None,
            guardrail_actions=None,
            usage_input_tokens=80,
            usage_output_tokens=20,
            rendered_output=None,
        )

        conv_obj = types.SimpleNamespace(
            id=conversation_id,
            project_id=project_id,
            persona_id=None,
            pinned_model_id=None,
            last_active_at=None,
            model_personas={},
        )

        outcome = types.SimpleNamespace(
            status="ok",
            plan=({"describe_model": {"model_id": "m1", "topic": catalogue_topic}}
                  if catalogue_topic else {"query": {"model_id": "m1"}}),
            answer_text="Revenue is 100",
            result_sample=[{"revenue": 100}],
            result_row_count=1,
            result_meta=None,
            # F-023-04 — the real TurnOutcome carries the answer-LLM provider,
            # which persist_turn now reads to cost the answer turn.
            provider="openai",
        )

        bundle = types.SimpleNamespace(
            system="## TASK\nTest",
            system_sections=[("## TASK", "Test")],
            grounding_matches="",
            date_anchor=None,
        )

        from shared.tests.scoped_records import scoped_scalar
        from .conftest import make_mock_db

        mock_db = make_mock_db()
        mock_db.execute.return_value.scalar_one_or_none.return_value = turn_obj
        mock_db.get = AsyncMock(return_value=conv_obj)
        mock_db.scalar = AsyncMock(side_effect=scoped_scalar(mock_db, default=0))
        mock_db.refresh = AsyncMock()

        record_cost_mock = AsyncMock()
        background_tasks = MagicMock()
        current_user = types.SimpleNamespace(
            tenant_id="test-tenant",
            user_id=uuid.uuid4(),
            raw_token="fake-jwt",
            role="member", is_embed=False,
        )
        conv_obj.caller_kind = "tenant_user"
        conv_obj.caller_ref = str(current_user.user_id)
        async def _gen(*a, **kw):
            yield mock_db

        with (
            _patch("src.api.conversations.get_tenant_db", _gen),
            _patch("src.api.conversations._require_project_access_and_agent",
                   AsyncMock(return_value=cfg_row)),
            _patch("src.api.conversations.run_turn",
                   AsyncMock(return_value=outcome)),
            _patch("src.api.conversations.persist_turn",
                   AsyncMock(return_value=turn_obj)),
            _patch("src.prompt.assembler.assemble_prompt",
                   AsyncMock(return_value=bundle)) as assemble,
            _patch("src.api.conversations.run_judge",
                   AsyncMock(return_value=judge_outcome)),
            _patch("src.api.conversations._prior_turns_for_judge",
                   AsyncMock(return_value=[])),
            _patch("src.api.conversations.record_turn_cost", record_cost_mock),
            _patch("src.api.conversations.apply_judge_block"),
            _patch("src.api.conversations.dispatch_event", AsyncMock()),
            _patch("src.api.conversations._redact_trace",
                   lambda t, c, **kw: t),
        ):
            await send_message(
                project_id=project_id,
                conversation_id=conversation_id,
                body=MessageSend(text="Show revenue"),
                background_tasks=background_tasks,
                current_user=current_user,
                idempotency_key=None,
            )

        record_cost_mock.assert_called_once()
        # Bug-10677: the judge must see the catalogue behind a model-list
        # answer, while ordinary queries retain selected-only metadata loading.
        assert assemble.call_args.kwargs.get("include_selectable_catalogue", False) is (catalogue_topic == "models")
        call_kwargs = record_cost_mock.call_args
        assert call_kwargs.kwargs.get("provider") == "openai"
        assert call_kwargs.kwargs.get("input_tokens") == 200
        assert call_kwargs.kwargs.get("output_tokens") == 75
        assert call_kwargs.kwargs.get("cost_usd") == 0.009

    @pytest.mark.asyncio
    async def test_background_judge_passes_provider_to_record_turn_cost(self):
        from unittest.mock import patch as _patch, call as _call
        from src.judge.judge import JudgeOutcome
        from src.api.conversations import _judge_turn_background

        project_id = uuid.uuid4()
        turn_id = uuid.uuid4()
        judge_llm_config_id = uuid.uuid4()
        answer_llm_config_id = uuid.uuid4()

        judge_outcome = JudgeOutcome(
            verdict="pass",
            reasoning="ok",
            metrics={"accuracy": 1.0},
            usage_input_tokens=150,
            usage_output_tokens=50,
            usage_cost_usd=0.004,
            provider="anthropic",
        )

        cfg_row = types.SimpleNamespace(
            project_id=project_id,
            judge_llm_config_id=judge_llm_config_id,
            answer_llm_config_id=answer_llm_config_id,
            judge_mode="async",
            judge_rubric_id=None,
        )

        turn = types.SimpleNamespace(
            id=turn_id,
            conversation_id=uuid.uuid4(),
            judge_verdict=None,
            judge_reasoning=None,
            judge_metrics=None,
            usage_input_tokens=100,
            usage_output_tokens=30,
            status="ok",
        )

        mock_db = AsyncMock()
        cfg_result = MagicMock()
        cfg_result.scalar_one_or_none.return_value = cfg_row
        mock_db.execute = AsyncMock(return_value=cfg_result)
        mock_db.get = AsyncMock(return_value=turn)
        mock_db.commit = AsyncMock()

        record_cost_mock = AsyncMock()

        async def _gen(*a, **kw):
            yield mock_db

        with (
            _patch("src.api.conversations.get_tenant_db", _gen),
            _patch("src.api.conversations.run_judge",
                   AsyncMock(return_value=judge_outcome)),
            _patch("src.api.conversations._prior_turns_for_judge",
                   AsyncMock(return_value=[])),
            _patch("src.api.conversations.record_turn_cost", record_cost_mock),
            _patch("src.api.conversations.apply_judge_block"),
            _patch("src.api.conversations.dispatch_event",
                   AsyncMock()),
        ):
            await _judge_turn_background(
                caller_owner=None,
                tenant_id="test-tenant",
                project_id=project_id,
                turn_id=turn_id,
                conversation_id=turn.conversation_id,
                system_prompt="## TASK\nTest",
                user_message="question",
                plan=None,
                answer_text="answer",
                sample_rows=[{"a": 1}],
                result_row_count=1,
            )

        record_cost_mock.assert_called_once()
        call_kwargs = record_cost_mock.call_args
        assert call_kwargs.kwargs.get("provider") == "anthropic"
        assert call_kwargs.kwargs.get("input_tokens") == 150
        assert call_kwargs.kwargs.get("output_tokens") == 50
        assert call_kwargs.kwargs.get("cost_usd") == 0.004

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "failure", ["before_commit", "commit_acknowledgement_lost", "after_commit"],
    )
    async def test_background_judge_spend_is_recorded_once_when_its_save_fails(self, failure, caplog):
        caplog.set_level("INFO", logger="src.api.conversations")
        from unittest.mock import patch as _patch
        from src.judge.judge import JudgeOutcome
        from src.api.conversations import _judge_turn_background

        project_id = uuid.uuid4()
        turn_id = uuid.uuid4()
        conversation_id = uuid.uuid4()
        judge_llm_config_id = uuid.uuid4()
        judge_outcome = JudgeOutcome(
            verdict="pass", reasoning="ok", metrics={},
            usage_input_tokens=150, usage_output_tokens=50, provider="anthropic",
        )
        cfg_row = types.SimpleNamespace(
            project_id=project_id, judge_llm_config_id=judge_llm_config_id,
            answer_llm_config_id=uuid.uuid4(), judge_mode="async",
            judge_rubric_id=None,
        )

        # The database: the committed turn row and the committed ledger rows
        # by key. A session reads the committed state; its turn changes and
        # staged ledger rows land together when its commit reaches the
        # database, and are discarded otherwise.
        stored_turn = dict(
            id=turn_id, conversation_id=conversation_id, judge_verdict=None,
            judge_reasoning=None, judge_metrics=None,
            usage_input_tokens=100, usage_output_tokens=30, status="ok",
        )
        ledger: dict = {}

        def _session(commit_outcome="ok"):
            db = AsyncMock()
            loaded: list = []
            staged: list = []

            async def _get(_entity, _id, **_options):
                if _id == conversation_id:
                    return types.SimpleNamespace(id=_id, project_id=project_id)
                loaded.append(types.SimpleNamespace(**stored_turn))
                return loaded[-1]

            async def _scalars(_statement):
                return list(ledger)

            async def _commit():
                if commit_outcome == "fails":
                    raise RuntimeError("connection lost")
                for turn in loaded:
                    stored_turn.update(vars(turn))
                for kw in staged:
                    ledger[kw["entry_id"]] = kw
                staged.clear()
                if commit_outcome == "acknowledgement_lost":
                    raise RuntimeError("connection lost after the commit")

            async def _rollback():
                staged.clear()

            from shared.tests.scoped_records import scoped_scalar

            db.get = AsyncMock(side_effect=_get)
            db.scalar = AsyncMock(side_effect=scoped_scalar(db))
            db.scalars = AsyncMock(side_effect=_scalars)
            db.commit = AsyncMock(side_effect=_commit)
            db.rollback = AsyncMock(side_effect=_rollback)
            db.staged = staged
            return db

        first_db = _session({
            "before_commit": "fails",
            "commit_acknowledgement_lost": "acknowledgement_lost",
            "after_commit": "ok",
        }[failure])
        cfg_result = MagicMock()
        cfg_result.scalar_one_or_none.return_value = cfg_row
        first_db.execute = AsyncMock(return_value=cfg_result)
        recovery_db = _session()
        sessions = iter([first_db, recovery_db])

        async def _gen(*a, **kw):
            yield next(sessions)

        async def _record(db, **kw):
            db.staged.append(kw)

        webhook = AsyncMock(side_effect=RuntimeError("webhook down")) if failure == "after_commit" else AsyncMock()
        with (
            _patch("src.api.conversations.get_tenant_db", _gen),
            _patch("src.api.conversations.run_judge", AsyncMock(return_value=judge_outcome)),
            _patch("src.api.conversations._prior_turns_for_judge", AsyncMock(return_value=[])),
            _patch("src.api.conversations.record_turn_cost", _record),
            _patch("src.api.conversations.apply_judge_block"),
            _patch("src.api.conversations._emit_judge_webhook", webhook),
        ):
            await _judge_turn_background(
                caller_owner=None,
                tenant_id="test-tenant", project_id=project_id, turn_id=turn_id,
                conversation_id=conversation_id,
                system_prompt="## TASK\nTest", user_message="question", plan=None,
                answer_text="answer", sample_rows=[{"a": 1}], result_row_count=1,
            )

        disposition = "committed" if failure == "after_commit" else "failure_settled"
        assert [r.getMessage() for r in caplog.records if "Agent async judge" in r.getMessage()] == [
            f"Agent async judge {disposition} tenant=test-tenant project={project_id} turn={turn_id}"
        ]
        assert len(ledger) == 1
        (kw,) = ledger.values()
        assert (kw["turn_id"], kw["llm_config_id"], kw["provider"], kw["input_tokens"], kw["output_tokens"]) == (
            turn_id, judge_llm_config_id, "anthropic", 150, 50,
        )
        assert (stored_turn["usage_input_tokens"], stored_turn["usage_output_tokens"]) == (250, 80)
        # A verdict whose save reached the database stays; a failed save
        # leaves the judge's outcome unknown.
        assert stored_turn["judge_verdict"] == ("unknown" if failure == "before_commit" else "pass")
        if failure == "after_commit":
            recovery_db.commit.assert_not_awaited()
        else:
            first_db.rollback.assert_awaited()
            recovery_db.commit.assert_awaited_once()
