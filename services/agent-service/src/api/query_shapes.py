"""Query shape editor endpoints: built-in defaults and validation review."""
from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any, Literal, Optional
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select

from shared.db.models import ProjectAgentConfig
from shared.db.session import get_tenant_db
from shared.llm.adapter import build_retrying_adapter as build_adapter
from shared.llm.config_resolution import resolve_agent_llm_config
from src.api.agent_config import _require_project_modeller, _require_project_viewer
from src.auth.middleware import CurrentUser, forbid_embed_user
from src.guardrails.budget import check_budget, record_turn_cost
from src.guardrails.llm_pricing import take_call_usage
from src.planning.matcher import load_default_registry_document, parse_shape_registry
from src.planning.shape_registry_schema import MAX_DOCUMENT_BYTES, RegistryValidationError

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/projects/{project_id}/agent/shapes", tags=["agent-shapes"])

_PROMPT_PATH = Path(__file__).resolve().parents[2] / "config" / "shape_validation_prompt.txt"


class ShapeValidationRequest(BaseModel):
    registry: dict

    @field_validator("registry")
    @classmethod
    def bound_document_size(cls, value: dict) -> dict:
        raw = json.dumps(value, separators=(",", ":")).encode("utf-8")
        if len(raw) > MAX_DOCUMENT_BYTES:
            raise ValueError(f"registry exceeds {MAX_DOCUMENT_BYTES} bytes")
        return value


class ShapeValidationFinding(BaseModel):
    entry_id: Optional[str] = None
    severity: str = Field(pattern="^(error|warning)$")
    message: str


class ShapeValidationResponse(BaseModel):
    ok: bool
    structural_errors: list[str] = Field(default_factory=list)
    findings: list[ShapeValidationFinding] = Field(default_factory=list)
    review_status: Literal["completed", "unavailable", "skipped"] = "skipped"


@router.get("/defaults")
async def get_default_shapes(
    project_id: UUID,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> dict[str, Any]:
    await _require_project_viewer(project_id, current_user)
    return load_default_registry_document()


@router.post("/validate", response_model=ShapeValidationResponse)
async def validate_shapes(
    project_id: UUID,
    body: ShapeValidationRequest,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> ShapeValidationResponse:
    await _require_project_modeller(project_id, current_user)
    try:
        parse_shape_registry(body.registry, builtin=load_default_registry_document())
    except RegistryValidationError as exc:
        return ShapeValidationResponse(
            ok=False,
            structural_errors=exc.problems,
            review_status="skipped",
        )
    except ValueError as exc:
        return ShapeValidationResponse(
            ok=False,
            structural_errors=[str(exc)],
            review_status="skipped",
        )

    async for db in get_tenant_db(current_user.tenant_id):
        result = await db.execute(
            select(ProjectAgentConfig).where(ProjectAgentConfig.project_id == project_id)
        )
        cfg = result.scalar_one_or_none()
        if cfg is None:
            raise HTTPException(status_code=404, detail="Agent not configured")
        budget_reason = await check_budget(db, cfg)
        if budget_reason:
            return _review_unavailable("budget_exhausted")
        llm_config = await resolve_agent_llm_config(project_id, "answer", db)
        adapter = build_adapter(llm_config)
        system = _PROMPT_PATH.read_text(encoding="utf-8")
        raw: str | None = None
        try:
            raw = await adapter.complete(
                system,
                json.dumps(body.registry, indent=2),
                response_json=True,
            )
        except Exception:
            logger.warning("shape validation model call failed", exc_info=True)
        # Recorded however the call ended: a failed call the provider billed
        # is still spend.
        usage = take_call_usage(adapter)
        if raw is not None or usage.input_tokens or usage.output_tokens:
            await record_turn_cost(
                db=db,
                project_id=project_id,
                turn_id=None,
                llm_config_id=cfg.answer_llm_config_id,
                provider=getattr(llm_config, "provider", "") or "",
                input_tokens=usage.input_tokens,
                output_tokens=usage.output_tokens,
                cost_usd=usage.cost_usd,
                shares=usage.shares,
            )
            try:
                await db.commit()
            except Exception:
                logger.exception("Failed to commit shape-validation cost ledger entry")
        if raw is None:
            return _review_unavailable("provider_error")
        return _parse_review(raw)
    raise HTTPException(status_code=500, detail="DB session exhausted")


def _parse_review(raw: str) -> ShapeValidationResponse:
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return _review_unavailable("unreadable_response")
    if not isinstance(data, dict) or not isinstance(data.get("findings"), list):
        return _review_unavailable("unexpected_response_shape")
    findings: list[ShapeValidationFinding] = []
    for item in data["findings"]:
        if not isinstance(item, dict):
            continue
        severity = item.get("severity")
        message = item.get("message")
        if severity not in ("error", "warning") or not isinstance(message, str) or not message.strip():
            continue
        entry_id = item.get("entry_id")
        findings.append(ShapeValidationFinding(
            entry_id=entry_id if isinstance(entry_id, str) else None,
            severity=severity,
            message=message.strip()[:500],
        ))
    ok = data.get("ok") is True and not any(f.severity == "error" for f in findings)
    return ShapeValidationResponse(ok=ok, findings=findings, review_status="completed")


def _review_unavailable(reason: str) -> ShapeValidationResponse:
    logger.warning("shape validation review unavailable: %s", reason)
    return ShapeValidationResponse(ok=False, findings=[], review_status="unavailable")
