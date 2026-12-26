"""Eval harness — Phase C3.

Iterates the union of every allow-listed model's ``example_questions``
for a project, runs each through the live ``run_turn`` pipeline, and
emits a structured report with per-question decomposition comparison.
Used by CI smoke-tests and the per-project "Run eval" admin button.
"""
from src.eval.catalogue import load_catalogue
from src.eval.comparison import (
    DecompositionComparison,
    FieldComparison,
    compare_decomposition,
)
from src.eval.coverage import uncovered_ids
from src.eval.runner import EvalReport, EvalRow, run_eval_for_project

__all__ = [
    "DecompositionComparison",
    "EvalReport",
    "EvalRow",
    "FieldComparison",
    "compare_decomposition",
    "load_catalogue",
    "run_eval_for_project",
    "uncovered_ids",
]
