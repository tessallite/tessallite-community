"""Bug-10067 — the judge blocked correct answers as "fabricated".

Live turns 8d86465c / 0236118d / e95401b0 (trend broken by account type) and
2b8711df (pie of account types), 2026-09-16. The narrator writes from
deterministic facts the platform computes over the FULL result (per-series
extrema, composition shares, date range), while the judge was shown only a
50-row sample of the raw rows. Every value drawn from an unseen row and every
platform-computed share therefore read as a fabrication or a forbidden
derived value, and the answer was withheld.

The judge now receives the same platform facts as verified evidence.
"""
from __future__ import annotations

import json

from src.judge.judge import (
    JUDGE_INSTRUCTIONS,
    _build_judge_user_prompt,
    judge_facts_from_shape_trace,
)

SHAPE_TRACE = {
    "shape": "multi_series_time",
    "chart_type": "multi_line",
    "output_mode": "chart_table",
    "columns": ["business_date_month", "account_type", "base_amount"],
    "row_sample": [["2025-09", "CREDIT", "1170292.76"]],
    "notes": ["registry_entry=time_series_by_category"],
    "narration_facts": {
        "row_count": 60,
        "extrema": {
            "base_amount": {
                "max": 1256217.86,
                "min": 802323,
                "min_row": {"account_type": "SAVINGS", "business_date_month": "2026-08"},
            }
        },
        "series_coverage": {"SAVINGS": {"min_value": 802323, "min_period": "2026-08"}},
        "unsupported_notes": ["registry_entry=time_series_by_category"],
        "chart_notes": [],
        "gaps": [],
        "table": None,
    },
}


def test_judge_facts_keep_output_decision_and_facts_but_drop_rows_and_notes():
    facts = judge_facts_from_shape_trace(SHAPE_TRACE)
    assert facts["chart_type"] == "multi_line"
    assert facts["output_mode"] == "chart_table"
    assert facts["narration_facts"]["extrema"]["base_amount"]["min"] == 802323
    assert "row_sample" not in facts
    assert "notes" not in facts
    assert "unsupported_notes" not in facts["narration_facts"]
    assert "gaps" not in facts["narration_facts"]  # empty values dropped
    assert judge_facts_from_shape_trace(None) is None
    assert judge_facts_from_shape_trace({"notes": []}) is None


def test_judge_facts_carry_result_fixtures():
    """Bug-10112 (F02): fixtures must reach the judge evidence payload."""
    trace = {
        **SHAPE_TRACE,
        "fixtures": {
            "row_count": 100,
            "measures": {"base_amount": {"total": 1000, "min": 1, "max": 50}},
            "eligible_shapes": [{"shape_id": "x"}],
            "chart_setting": "auto",
        },
    }
    facts = judge_facts_from_shape_trace(trace)
    assert facts["fixtures"]["row_count"] == 100
    assert facts["fixtures"]["measures"]["base_amount"]["total"] == 1000
    assert "eligible_shapes" not in facts["fixtures"]
    assert "chart_setting" not in facts["fixtures"]


def test_judge_prompt_carries_platform_facts_for_a_partial_sample():
    facts = judge_facts_from_shape_trace(SHAPE_TRACE)
    prompt = _build_judge_user_prompt(
        rubric=None,
        user_message="trend of base amount in the last 12 months by account type",
        conversation_history=None,
        evidence="(evidence)",
        plan={"measures": ["base_amount"]},
        sample_rows=[{"business_date_month": "2025-09", "account_type": "CREDIT", "base_amount": "1170292.76"}],
        total_rows=60,
        answer_text="The lowest value is 802,323.00 for SAVINGS in 2026-08.",
        shape_facts=facts,
    )
    # The facts section is present, placed after the data sample, and carries
    # the value the sample does not contain.
    assert "### B2) Platform facts" in prompt
    assert prompt.index("### B) Data returned") < prompt.index("### B2) Platform facts") < prompt.index("### C) Assistant answer")
    assert json.dumps(facts, default=str) in prompt
    # The partial-sample note now points the judge at the facts instead of
    # instructing it to treat unseen-row claims as unverifiable.
    assert "PARTIAL SAMPLE" in prompt
    assert "ONLY against the PLATFORM FACTS" in prompt
    assert "Do NOT treat such claims as confirmed" not in prompt


def test_judge_prompt_without_facts_is_unchanged_in_shape():
    prompt = _build_judge_user_prompt(
        rubric=None,
        user_message="q",
        conversation_history=None,
        evidence="(evidence)",
        plan={},
        sample_rows=[{"a": 1}],
        total_rows=1,
        answer_text="a is 1",
    )
    assert "### B2) Platform facts" not in prompt
    assert "PARTIAL SAMPLE" not in prompt


def test_judge_instructions_declare_platform_facts_as_evidence():
    assert "B2) PLATFORM FACTS" in JUDGE_INSTRUCTIONS
    assert "citing them is NOT a" in JUDGE_INSTRUCTIONS
    assert "the answer may correctly say a chart was produced" in JUDGE_INSTRUCTIONS
