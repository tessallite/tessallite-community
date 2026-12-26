"""Process-flow Mode L runner (Bug-10108).

Loads the same ``tests/scenarios/catalogue.yaml`` as Mode R, drives the
deployed agent HTTP API (``POST .../messages`` and selected stream paths),
and writes a reproducible report. Does not call ``run_turn`` directly and
does not replace the example-question eval harness in ``runner.py``.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import subprocess
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping

from src.eval.catalogue import load_catalogue
from src.eval.comparison import scenario_plan_matches
from src.guardrails.errors import public_error_message

logger = logging.getLogger(__name__)


@dataclass
class ModeLTransport:
    """HTTP surface for one Mode L run. Implementations must not log tokens."""

    base_url: str
    project_id: str
    authorization: str
    timeout_s: float = 120.0
    verify_tls: bool = True

    def create_conversation(self) -> dict[str, Any]:
        raise NotImplementedError

    def send_message(self, conversation_id: str, text: str) -> dict[str, Any]:
        raise NotImplementedError

    def send_message_stream(self, conversation_id: str, text: str) -> dict[str, Any]:
        """Default: same as send_message. Real clients override for SSE."""
        return self.send_message(conversation_id, text)

    def fetch_config(self) -> dict[str, Any] | None:
        return None


@dataclass
class ModeLScenarioResult:
    id: str
    skipped: bool = False
    skip_reason: str | None = None
    plan_match: bool | None = None
    fixtures_match: bool | None = None
    presentation: str | None = None
    presentation_allowed: bool | None = None
    answer_values_match: bool | None = None
    pipeline_exit: str | None = None
    final_status: str | None = None
    judge_verdict: str | None = None
    security_failure: bool | None = None
    latency_ms: int | None = None
    tokens: dict[str, int] | None = None
    error: str | None = None


@dataclass
class ModeLReport:
    generated_at: str
    git_commit: str | None
    catalogue_sha256: str
    deployment: dict[str, Any]
    project_id: str
    judge_mode: str | None = None
    answer_model: str | None = None
    judge_model: str | None = None
    query_shapes_hash: str | None = None
    scenarios: list[ModeLScenarioResult] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "generated_at": self.generated_at,
            "git_commit": self.git_commit,
            "catalogue_sha256": self.catalogue_sha256,
            "deployment": self.deployment,
            "project_id": self.project_id,
            "judge_mode": self.judge_mode,
            "answer_model": self.answer_model,
            "judge_model": self.judge_model,
            "query_shapes_hash": self.query_shapes_hash,
            "scenarios": [asdict(row) for row in self.scenarios],
        }


def catalogue_sha256(path: Path | None = None) -> str:
    from src.eval.coverage import CATALOGUE_PATH

    target = path or CATALOGUE_PATH
    return hashlib.sha256(target.read_bytes()).hexdigest()


def git_commit_sha(cwd: Path | None = None) -> str | None:
    try:
        out = subprocess.check_output(
            ["git", "rev-parse", "HEAD"],
            cwd=str(cwd) if cwd else None,
            stderr=subprocess.DEVNULL,
            text=True,
        )
        return out.strip() or None
    except (OSError, subprocess.CalledProcessError):
        return None


def mode_l_eligible(scenario: Mapping[str, Any]) -> bool:
    """Scenarios Mode L can exercise against a live API."""
    home = scenario.get("home")
    if home in {"frontend", "unit"}:
        return False
    expect = scenario.get("expect") or {}
    if not expect:
        return False
    if scenario.get("live") is False:
        return False
    question = scenario.get("question")
    if not isinstance(question, str) or not question.strip() or question.startswith("n/a"):
        return False
    return True


def _presentation_from_turn(turn: Mapping[str, Any]) -> str | None:
    chart = turn.get("chart_type")
    if isinstance(chart, str) and chart:
        return chart
    if turn.get("rendered_output"):
        return "table"
    return None


def _exit_from_status(status: str | None) -> str | None:
    if status in {None, ""}:
        return None
    if status == "ok":
        return "ok"
    if status in {"refused", "clarify", "error"}:
        return status
    if status in {"judge_blocked", "judge_pending"}:
        return "ok"  # pipeline completed; Stage D changed delivery
    return status


def _text_shown(answer: str, value: str) -> bool:
    return re.search(rf"(?<![\w+-])(?<!\d[.,]){re.escape(value)}(?!\w|[.,]\d)", answer) is not None


def _answer_matches(turn: Mapping[str, Any], keys: list[str], dimensions: list[str]) -> bool:
    """Require the requested results and check only dimension members in prose."""
    sample = turn.get("query_result_sample")
    answer = turn.get("answer_text")
    if not isinstance(answer, str) or not isinstance(sample, list) or not sample:
        return False
    row = sample[0]
    if not isinstance(row, dict):
        return False
    # The API carries the governed formatter's output alongside the raw sample.
    meta = turn.get("result_meta") or {}
    display = meta.get("sample_display_rows") if isinstance(meta, dict) else None
    shown = display[0] if isinstance(display, list) and display else {}
    if not isinstance(shown, dict):
        return False
    for key in keys:
        if row.get(key) is None:
            return False
        # The production judge owns narrated amounts, including decimal strings.
        if key not in dimensions:
            continue
        displayed = shown.get(key, row[key])
        if displayed is None:
            return False
        value = str(displayed).strip()
        if not value or not _text_shown(answer, value):
            return False
    return True


def score_turn(
    scenario: Mapping[str, Any],
    turn: Mapping[str, Any],
) -> ModeLScenarioResult:
    expect = scenario.get("expect") or {}
    status = turn.get("status")
    result = ModeLScenarioResult(
        id=str(scenario.get("id")),
        pipeline_exit=_exit_from_status(status),
        final_status=str(status) if status is not None else None,
        judge_verdict=turn.get("judge_verdict"),
        presentation=_presentation_from_turn(turn),
        latency_ms=turn.get("latency_ms"),
        tokens={
            "input": int(turn.get("usage_input_tokens") or 0),
            "output": int(turn.get("usage_output_tokens") or 0),
        },
    )
    errors: list[str] = []

    if expect.get("pipeline_exit") is not None:
        # Stage D may rewrite delivery status while the pipeline still exited ok.
        if expect["pipeline_exit"] == "ok" and status in {
            "ok", "judge_blocked", "judge_pending",
        }:
            result.pipeline_exit = "ok"
        else:
            result.pipeline_exit = status
        if result.pipeline_exit != expect["pipeline_exit"]:
            errors.append(
                f"pipeline_exit={result.pipeline_exit!r} "
                f"expected {expect['pipeline_exit']!r}"
            )
    elif expect.get("exit") is not None:
        if result.final_status != expect["exit"]:
            errors.append(
                f"status={result.final_status!r} expected {expect['exit']!r}"
            )

    if expect.get("final_status") is not None:
        if result.final_status != expect["final_status"]:
            errors.append(
                f"final_status={result.final_status!r} "
                f"expected {expect['final_status']!r}"
            )

    if expect.get("judge") is not None:
        if (result.judge_verdict or "skipped") != expect["judge"]:
            errors.append(
                f"judge={result.judge_verdict!r} expected {expect['judge']!r}"
            )

    reason = (turn.get("llm_plan") or {}).get("reason")
    if "reason" in expect and reason != expect["reason"]:
        errors.append(f"reason={reason!r} expected {expect['reason']!r}")
    if "not_reason" in expect and reason == expect["not_reason"]:
        errors.append(f"reason={reason!r} is not allowed")

    allowed = expect.get("presentation_any_of")
    if "presentation" in expect:
        allowed = [expect["presentation"]]
    if isinstance(allowed, list):
        result.presentation_allowed = any(
            result.presentation == (None if item in ("none", "None") else item)
            for item in allowed
        )
        if not result.presentation_allowed:
            errors.append("presentation mismatch")

    fixtures_expect = expect.get("fixtures")
    if isinstance(fixtures_expect, dict) and "row_count" in fixtures_expect:
        observed = turn.get("query_result_rows")
        result.fixtures_match = type(observed) is int and observed == fixtures_expect["row_count"]
        if not result.fixtures_match:
            errors.append("row_count mismatch")

    plan_expect = expect.get("plan")
    if isinstance(plan_expect, dict):
        result.plan_match = scenario_plan_matches(plan_expect, turn.get("llm_plan"))
        if not result.plan_match:
            errors.append("plan mismatch")

    must_contain = expect.get("answer_must_contain_from_rows")
    if isinstance(must_contain, list) and must_contain:
        dimensions = plan_expect.get("dimensions") if isinstance(plan_expect, dict) else None
        result.answer_values_match = _answer_matches(turn, must_contain, dimensions or [])
        if not result.answer_values_match:
            errors.append("answer values mismatch")

    if errors:
        result.error = "; ".join(errors)
    return result


def run_mode_l(
    transport: ModeLTransport,
    *,
    catalogue: list[dict[str, Any]] | None = None,
    stream_ids: frozenset[str] | None = None,
    deployment: Mapping[str, Any] | None = None,
    cwd: Path | None = None,
    sleep: Callable[[float], None] = time.sleep,
    settle_s: float = 0.0,
) -> ModeLReport:
    entries = catalogue if catalogue is not None else load_catalogue()
    cfg = transport.fetch_config() or {}
    report = ModeLReport(
        generated_at=datetime.now(timezone.utc).isoformat(),
        git_commit=git_commit_sha(cwd),
        catalogue_sha256=catalogue_sha256(),
        deployment=dict(deployment or {"base_url": transport.base_url}),
        project_id=transport.project_id,
        judge_mode=cfg.get("judge_mode") if isinstance(cfg, dict) else None,
        answer_model=str(cfg.get("answer_llm_config_id")) if cfg.get("answer_llm_config_id") else None,
        judge_model=str(cfg.get("judge_llm_config_id")) if cfg.get("judge_llm_config_id") else None,
        query_shapes_hash=(
            hashlib.sha256(
                json.dumps(cfg.get("query_shapes"), sort_keys=True, default=str).encode()
            ).hexdigest()
            if isinstance(cfg, dict) and cfg.get("query_shapes") is not None
            else None
        ),
    )
    stream_ids = stream_ids or frozenset()

    for scenario in entries:
        sid = str(scenario.get("id"))
        judge_mode = (scenario.get("scripted") or {}).get("judge_mode")
        skip_reason = None
        if not mode_l_eligible(scenario):
            skip_reason = "not Mode L eligible (unit/frontend/offline scripted)"
        elif judge_mode and judge_mode != report.judge_mode:
            skip_reason = f"needs judge mode {judge_mode}, the project uses {report.judge_mode}"
        if skip_reason:
            report.scenarios.append(
                ModeLScenarioResult(id=sid, skipped=True, skip_reason=skip_reason)
            )
            continue
        try:
            conv = transport.create_conversation()
            conversation_id = str(conv.get("id") or conv.get("conversation_id"))
            question = str(scenario["question"])
            if sid in stream_ids:
                turn = transport.send_message_stream(conversation_id, question)
            else:
                turn = transport.send_message(conversation_id, question)
            if settle_s > 0:
                sleep(settle_s)
            report.scenarios.append(score_turn(scenario, turn))
        except Exception:
            logger.exception("Mode L scenario %s failed", sid)
            report.scenarios.append(
                ModeLScenarioResult(id=sid, error=public_error_message("internal_error"))
            )
    return report


def write_report(report: ModeLReport, path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(report.as_dict(), indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    return path


class HttpxModeLTransport(ModeLTransport):
    """httpx-backed transport for a deployed agent service or frontend proxy."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        try:
            import httpx
        except ImportError as exc:  # pragma: no cover
            raise RuntimeError("httpx is required for Mode L HTTP transport") from exc
        self._httpx = httpx

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": self.authorization,
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

    def _url(self, path: str) -> str:
        base = self.base_url.rstrip("/")
        return f"{base}/api/v1/projects/{self.project_id}/agent{path}"

    def create_conversation(self) -> dict[str, Any]:
        with self._httpx.Client(timeout=self.timeout_s, verify=self.verify_tls) as client:
            resp = client.post(self._url("/conversations"), headers=self._headers(), json={})
            resp.raise_for_status()
            return resp.json()

    def send_message(self, conversation_id: str, text: str) -> dict[str, Any]:
        with self._httpx.Client(timeout=self.timeout_s, verify=self.verify_tls) as client:
            resp = client.post(
                self._url(f"/conversations/{conversation_id}/messages"),
                headers=self._headers(),
                json={"text": text},
            )
            resp.raise_for_status()
            return resp.json()

    def send_message_stream(self, conversation_id: str, text: str) -> dict[str, Any]:
        """POST /messages/stream then read the persisted turn (proves SSE path)."""
        with self._httpx.Client(timeout=self.timeout_s, verify=self.verify_tls) as client:
            with client.stream(
                "POST",
                self._url(f"/conversations/{conversation_id}/messages/stream"),
                headers=self._headers(),
                json={"text": text},
            ) as resp:
                resp.raise_for_status()
                for _ in resp.iter_bytes():
                    pass
            turns = client.get(
                self._url(f"/conversations/{conversation_id}/turns"),
                headers=self._headers(),
            )
            turns.raise_for_status()
            payload = turns.json()
            if isinstance(payload, list) and payload:
                return payload[-1]
            raise RuntimeError("stream completed but no turns were persisted")

    def fetch_config(self) -> dict[str, Any] | None:
        with self._httpx.Client(timeout=self.timeout_s, verify=self.verify_tls) as client:
            resp = client.get(self._url("/config"), headers=self._headers())
            if resp.status_code >= 400:
                return None
            data = resp.json()
            return data if isinstance(data, dict) else None
