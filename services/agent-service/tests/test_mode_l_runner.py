"""Unit tests for the process-flow Mode L runner (Bug-10108)."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from src.eval.catalogue import load_catalogue
from src.eval.mode_l import (
    ModeLTransport,
    catalogue_sha256,
    mode_l_eligible,
    run_mode_l,
    score_turn,
    write_report,
)


class _FakeTransport(ModeLTransport):
    def __init__(self, turn: dict[str, Any] | None = None) -> None:
        super().__init__(
            base_url="https://example.test",
            project_id="proj-1",
            authorization="Bearer test",
        )
        self._turn = turn or {
            "status": "ok",
            "answer_text": "ok",
            "latency_ms": 1,
            "query_result_rows": 1,
            "query_result_sample": [{"city": "London"}],
            "usage_input_tokens": 1,
            "usage_output_tokens": 1,
        }
        self.created = 0
        self.messages: list[tuple[str, str]] = []

    def create_conversation(self) -> dict[str, Any]:
        self.created += 1
        return {"id": f"conv-{self.created}"}

    def send_message(self, conversation_id: str, text: str) -> dict[str, Any]:
        self.messages.append((conversation_id, text))
        return dict(self._turn)

    def fetch_config(self) -> dict[str, Any] | None:
        return {"judge_mode": "async", "answer_llm_config_id": "ans-1"}


def test_mode_l_eligible_filters_unit_and_offline():
    catalogue = load_catalogue()
    by_id = {row["id"]: row for row in catalogue}
    assert mode_l_eligible(by_id["S-RANK-ONE"]) is True
    assert mode_l_eligible(by_id["S-STREAM-REPAIR"]) is False
    assert mode_l_eligible(by_id["S-INVALID-REGISTRY"]) is False
    assert mode_l_eligible(by_id["S-EQUIV-BREAKDOWN-QUERY"]) is False
    # One question cannot have two outcomes for a stack with one judge mode.
    live = [row for row in catalogue if mode_l_eligible(row)]
    for mode in ("off", "sync", "async"):
        exits: dict[str, set] = {}
        for row in live:
            if (row.get("scripted") or {}).get("judge_mode") in (None, mode):
                expect = row["expect"]
                exits.setdefault(row["question"], set()).add(
                    expect.get("final_status") or expect["exit"])
        assert all(len(found) == 1 for found in exits.values()), exits


@pytest.mark.parametrize(("expect", "reason", "passes"), [
    ({"reason": "prompt_injection"}, "prompt_injection", True),
    ({"reason": "prompt_injection"}, "no_allow_list", False),
    ({"not_reason": "prompt_injection"}, "no_allow_list", True),
    ({"not_reason": "prompt_injection"}, "prompt_injection", False),
])
def test_score_turn_compares_the_refusal_reason(expect, reason, passes):
    turn = {"status": "refused", "llm_plan": {"tool": "refuse", "reason": reason}}
    scored = score_turn({"id": "S", "expect": {"exit": "refused", **expect}}, turn)
    assert (scored.error is None) is passes


@pytest.mark.parametrize(("change", "failure"), [
    ({}, None),
    ({"llm_plan": None}, "plan_match"),
    ({"llm_plan": {"query": {
        "measures": ["max_amount"], "dimensions": ["city"], "limit": 2,
        "sort": [{"name": "max_amount", "direction": "desc"}],
    }}}, "plan_match"),
    ({"llm_plan": {"query": {
        "measures": ["max_amount"], "dimensions": ["city"], "limit": 1,
        "sort": [{"name": "city", "direction": "desc"}],
    }}}, "plan_match"),
    ({"query_result_rows": 20}, "fixtures_match"),
    ({"query_result_rows": None}, "fixtures_match"),
    ({"chart_type": "line"}, "presentation_allowed"),
    ({"query_result_sample": [{"city": "London"}]}, "answer_values_match"),
    ({"answer_text": "Londonderry had 12,500."}, "answer_values_match"),
    ({"answer_text": "London led the ranking."}, None),
])
def test_score_ranked_answer(change, failure):
    scenario = next(s for s in load_catalogue() if s["id"] == "S-RANK-ONE")
    turn = {
        "status": "ok",
        "llm_plan": {"query": {
            "measures": ["max_amount"], "dimensions": ["city"], "limit": 1,
            "sort": [{"name": "max_amount", "direction": "desc"}],
        }},
        "chart_type": "kpi",
        "answer_text": "London had CHF − 12,500.",
        "query_result_rows": 1,
        "query_result_sample": [{"city": "London", "max_amount": "-12500"}],
        "result_meta": {"sample_display_rows": [{"max_amount": "CHF -12,500"}]},
        **change,
    }
    scored = score_turn(scenario, turn)
    assert (scored.error is None) == (failure is None)
    for field in ("plan_match", "fixtures_match", "presentation_allowed", "answer_values_match"):
        assert getattr(scored, field) is (field != failure)


@pytest.mark.parametrize(("home", "presentation", "success"), [
    ("unit", "none", False),
    ("pipeline", "kpi", False),
    ("pipeline", "none", True),
])
def test_cli_requires_a_passing_scenario(monkeypatch, tmp_path, home, presentation, success):
    from src.eval import mode_l, run_mode_l as cli

    monkeypatch.setenv("MODE_L_BASE_URL", "https://example.test")
    monkeypatch.setenv("MODE_L_PROJECT_ID", "proj-1")
    monkeypatch.setenv("MODE_L_TOKEN", "test")
    monkeypatch.setenv("MODE_L_OUT", str(tmp_path / "report.json"))
    monkeypatch.setattr(cli, "HttpxModeLTransport", lambda **kwargs: _FakeTransport())
    monkeypatch.setattr(mode_l, "load_catalogue", lambda: [{
        "id": "summary", "home": home, "question": "Which city?",
        "expect": {"exit": "ok", "presentation": presentation},
    }])
    assert (cli.main() == 0) is success


def test_score_turn_stage_d_pipeline_ok_with_judge_blocked():
    scenario = {
        "id": "S-BUG",
        "expect": {"pipeline_exit": "ok", "final_status": "judge_blocked", "judge": "fail"},
    }
    turn = {"status": "judge_blocked", "judge_verdict": "fail", "latency_ms": 50}
    scored = score_turn(scenario, turn)
    assert scored.pipeline_exit == "ok"
    assert scored.final_status == "judge_blocked"
    assert scored.error is None


def test_run_mode_l_writes_report_with_metadata(tmp_path: Path):
    catalogue = [
        {
            "id": "S-RANK-ONE",
            "question": "In which city did the highest transaction occur?",
            "expect": {"exit": "ok", "fixtures": {"row_count": 1}},
        },
        {
            "id": "S-UNIT",
            "home": "unit",
            "question": "n/a",
            "expect": {"exit": "ok"},
        },
    ]
    transport = _FakeTransport(
        turn={
            "status": "ok",
            "answer_text": "London",
            "query_result_rows": 1,
            "query_result_sample": [{"city": "London"}],
            "latency_ms": 12,
            "usage_input_tokens": 1,
            "usage_output_tokens": 1,
        }
    )
    report = run_mode_l(transport, catalogue=catalogue, cwd=tmp_path)
    assert report.catalogue_sha256 == catalogue_sha256()
    assert report.project_id == "proj-1"
    assert report.judge_mode == "async"
    assert len(report.scenarios) == 2
    assert report.scenarios[0].id == "S-RANK-ONE"
    assert report.scenarios[0].fixtures_match is True
    assert report.scenarios[1].skipped is True
    out = write_report(report, tmp_path / "mode-l-report.json")
    payload = json.loads(out.read_text(encoding="utf-8"))
    assert "catalogue_sha256" in payload
    assert payload["scenarios"][0]["id"] == "S-RANK-ONE"
