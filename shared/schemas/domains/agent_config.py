"""The project agent configuration a settings write may store.

Two writers store ``ProjectAgentConfig`` rows: the agent settings API
(agent-service ``api/agent_config.py``) and project import
(``shared/model_snapshot/project_rehydrator.py``). Both validate the submitted
values against this one model, so an imported bundle cannot store a value the
settings screen would refuse.
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal
import json
from pathlib import Path
from typing import Literal, Optional
from uuid import UUID

from pydantic import BaseModel, Field, field_validator

from shared.webhooks.agent_event_types import DEFAULT_AGENT_EVENT_FILTERS

__all__ = ["AgentConfigFields", "JudgeMode", "AgentConfigUpsert", "validate_agent_enablement"]


JudgeMode = Literal["sync", "async", "off"]
HISTORY_TURNS = json.loads(
    (Path(__file__).with_name("agent_config.json")).read_text(encoding="utf-8")
)["history_turns"]
# PostgreSQL integer columns and the settings editor's history range.
_MAX_INTEGER = 2**31 - 1


class AgentConfigFields(BaseModel):
    enabled: bool = False
    display_name: Optional[str] = Field(default=None, max_length=255)
    project_brief: Optional[str] = None
    agent_role: str = "data analyst"
    tone_preset: str = Field(default="professional", pattern="^(professional|friendly)$")
    tone_overrides: Optional[str] = None
    brand_guidelines: Optional[str] = None
    safety_policy: Optional[str] = None
    content_rules: Optional[str] = None
    planner_guidance: Optional[str] = None
    default_locale: Optional[str] = Field(default=None, max_length=16)
    disclosure_text: Optional[str] = None
    webhook_url: Optional[str] = None
    # Bug-8411 — which agent events the webhook receiver is subscribed to.
    webhook_event_filters: Optional[list[str]] = Field(
        default_factory=lambda: list(DEFAULT_AGENT_EVENT_FILTERS)
    )
    # Query shape editor: full registry document or None for built-in.
    query_shapes: Optional[dict] = None
    primary_model_id: Optional[UUID] = None
    answer_llm_config_id: Optional[UUID] = None
    judge_llm_config_id: Optional[UUID] = None
    aggregate_llm_config_id: Optional[UUID] = None
    glossary_llm_config_id: Optional[UUID] = None
    # F-023-29 / Bug-8148 — default is validated-first ("sync"): the answer is
    # validated before it is shown. "async" stays an explicit override.
    judge_mode: JudgeMode = "sync"
    judge_rubric_id: Optional[UUID] = None
    judge_block_visibility: str = Field(
        default="transparent", pattern="^(transparent|opaque)$"
    )
    show_thought_process: bool = True
    show_semantic_query: bool = True
    show_physical_query: bool = True
    feedback_enabled: bool = True
    conversation_retention_days: int = 30
    enable_agent_log_screen: bool = False
    session_history_depth: int = 20
    daily_token_budget: int = 0
    daily_cost_budget_usd: float = 0.0
    max_query_complexity: int = 0
    agent_output_format: str = Field(
        default="json", pattern="^(json|plain|markup|html|rich_html)$"
    )
    chart_type_selector: str = Field(
        default="auto", pattern="^(none|llm|auto)$"
    )
    chart_renderer: str = Field(default="echarts", pattern="^(echarts|html)$")
    chart_max_rows: int = Field(default=500, ge=1, le=_MAX_INTEGER)
    chart_color_palette: str = Field(
        default="default",
        pattern="^(default|tessallite|muted|high_contrast|colorblind_safe)$",
    )
    chart_size: str = Field(default="md", pattern="^(sm|md|lg)$")
    include_data_table: bool = True


class AgentConfigUpsert(AgentConfigFields):
    # Existing out-of-range settings remain readable so an administrator can
    # correct them. New writes have to fit both the editor and the database.
    conversation_retention_days: int = Field(default=30, ge=1)
    session_history_depth: int = Field(default=20, ge=1, le=HISTORY_TURNS)
    daily_token_budget: int = Field(default=0, ge=0, le=_MAX_INTEGER)
    daily_cost_budget_usd: float = Field(default=0.0, ge=0, lt=100_000_000, allow_inf_nan=False)
    max_query_complexity: int = Field(default=0, ge=0, le=_MAX_INTEGER)

    @field_validator("conversation_retention_days")
    @classmethod
    def valid_cutoff(cls, days: int) -> int:
        if days >= date.today().toordinal():
            raise ValueError("Retention exceeds the supported date range")
        return days

    @field_validator("daily_cost_budget_usd")
    @classmethod
    def whole_cents(cls, amount: float) -> float:
        if Decimal(str(amount)) % Decimal("0.01"):
            raise ValueError("Enter a budget in whole cents")
        return amount


def validate_agent_enablement(
    enabled: bool, answer_llm_config_id: UUID | None, allow_list_count: int,
) -> None:
    """Check the effective configuration after project references are resolved."""
    if not enabled:
        return
    missing = []
    if answer_llm_config_id is None:
        missing.append("answer_llm_config_id")
    if allow_list_count < 1:
        missing.append("model_ids")
    if missing:
        raise ValueError(f"Cannot enable agent: missing fields {missing}")
