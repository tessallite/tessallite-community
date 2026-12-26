"""Judge-block rendering — Phase D1.

When the judge blocks an answer and judge_mode is ``sync``, the user must not
see the original answer. We mutate the turn to replace ``answer_text`` with a
block message, stash the original under ``llm_plan["original_answer_blocked"]``
for admin trace, and set ``status='judge_blocked'``.

Block decision (Bug-6332 — fail CLOSED):
  - An explicit ``fail`` verdict is always blocked (sync and async).
  - In ``sync`` mode ANY non-releasable verdict is blocked — including
    ``unknown``, which is what the judge returns when it could not run or
    returned malformed output. Sync mode's whole purpose is "no unvetted answer
    reaches the user", so a judge that could not vet the answer must withhold
    it, not release it. Only ``pass``/``warn`` (the judge ran and cleared the
    answer) are released. Async mode delivers before vetting by design, so it
    keeps blocking on ``fail`` only and does not retroactively withhold an
    already-shown answer on a transient judge outage.

Two visibility flavours per ProjectAgentConfig.judge_block_visibility:
  - transparent (default): show the verdict / reason + suggested rewording.
  - opaque: generic "Answer withheld for review" + suggested rewording.
"""
from __future__ import annotations

from typing import Any, get_args

from shared.schemas.domains.agent_config import JudgeMode

from shared.db.models import AgentTurn, ProjectAgentConfig
from src.judge.judge import JudgeOutcome


_OPAQUE_TEXT = (
    "Answer withheld for review. "
    "I cannot share it as written. Try rephrasing the question, naming a "
    "specific metric and a time window, or ask a project admin to review "
    "the rubric."
)

# Verdicts that mean the judge ran and cleared the answer for release. Anything
# else — an explicit ``fail``, or a non-vetted ``unknown``/malformed/unexpected
# value — is withheld in sync mode (Bug-6332, fail CLOSED).
_RELEASABLE_VERDICTS = frozenset({"pass", "warn"})


def effective_judge_mode(cfg: Any) -> JudgeMode:
    """Missing configuration uses validated-first. Never reinterpret a stored mode."""
    mode = getattr(cfg, "judge_mode", "sync")
    if mode not in get_args(JudgeMode):
        raise ValueError("Invalid agent judge mode")
    return mode


def _should_block(
    cfg: ProjectAgentConfig, judge: JudgeOutcome, held: bool = False,
) -> bool:
    """True when the answer must be withheld from the user (Bug-6332).

    ``held`` is a turn persisted ``judge_pending``: it was answered under
    validated-first delivery, so an unvetted verdict withholds it even when
    the project's judge mode has changed since the turn started."""
    mode = effective_judge_mode(cfg)
    verdict = (judge.verdict or "").lower()
    return verdict == "fail" or ((held or mode == "sync") and verdict not in _RELEASABLE_VERDICTS)


def render_block_message(
    cfg: ProjectAgentConfig,
    judge: JudgeOutcome,
) -> str:
    if cfg.judge_block_visibility == "opaque":
        return _OPAQUE_TEXT
    verdict = (judge.verdict or "").lower()
    if verdict == "fail":
        base = f"Answer withheld. The reviewer flagged it as **{verdict}**."
    else:
        # Judge could not vet the answer (verdict unknown / evaluation error).
        base = (
            "Answer withheld. The reviewer could not verify this response, "
            "so it is held back for safety."
        )
    base += (
        "\n\nTry rephrasing — name a specific metric, model, and time window."
    )
    return base


def apply_judge_block(
    cfg: ProjectAgentConfig,
    turn: AgentTurn,
    judge: JudgeOutcome,
) -> str:
    """Mutate ``turn`` in-place when the verdict must be blocked. Returns the
    user-visible block message (also assigned to turn.answer_text) when blocked,
    else the unchanged answer text.

    Bug-8290 — sync-mode answer turns are persisted in the non-releasable
    ``judge_pending`` state before the judge runs (conversations.py), so no
    unvetted answer is user-reachable during the judge window. When the judge
    clears the answer (pass/warn -> ``_should_block`` False) this releases a
    still-pending row to ``ok``. The release is scoped to ``judge_pending`` so
    it never disturbs an async ``ok`` row, a ``refused``/``error`` row, or an
    already-``ok`` sync row (idempotent). A ``judge_pending`` row is never
    released on an unvetted verdict, whatever the current judge mode."""
    if not _should_block(cfg, judge, held=getattr(turn, "status", None) == "judge_pending"):
        # Release a pending sync turn the judge just cleared. Only a
        # judge_pending row is flipped — every other status is left as-is.
        if getattr(turn, "status", None) == "judge_pending":
            turn.status = "ok"
        return turn.answer_text or ""

    block_message = render_block_message(cfg, judge)
    plan: dict[str, Any] = dict(turn.llm_plan or {})
    if turn.answer_text:
        plan["original_answer_blocked"] = turn.answer_text
    turn.llm_plan = plan
    turn.answer_text = block_message
    turn.status = "judge_blocked"
    actions = list(turn.guardrail_actions or [])
    actions.append(
        {
            "layer": "judge",
            "action": "block",
            "verdict": judge.verdict,
            "visibility": cfg.judge_block_visibility,
        }
    )
    turn.guardrail_actions = actions
    return block_message
