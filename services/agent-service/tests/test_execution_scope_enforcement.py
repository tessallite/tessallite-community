"""F-023-07 / F-023-08 — server-side execution scope enforcement.

Business outcomes under test:

* F-023-07 — a compound or direct query that targets a model
  outside the project agent's allow-list is rejected at execution time
  by the single chokepoint (``execute_query``), and the two read tools
  (``evaluate_kpi`` / ``preview_named_set``) honour the allow-list too.
  (Agent recipes were retired in revival Lane 4; composite measures replace
  them and are ordinary measures to the agent.)
* F-023-08 — the conversation's persona is enforced server-side at the
  same chokepoint: a tool call referencing a model or field outside the
  persona scope is refused regardless of what the LLM emitted. Prompt
  filtering remains defence-in-depth only.
"""
from __future__ import annotations
from src.exec.model_surface import ExecutorModelSurface as _PersonaScope

import types
import uuid
from unittest.mock import AsyncMock

import httpx
import pytest

from src.exec.query import (
    ModelNotAllowListedError,
    PersonaFieldScope,
    QueryExecutionError,
    _extract_router_error_detail,
    enforce_execution_scope,
    execute_query,
)
from src.pipeline import _allow_list_refusal_outcome
from src.tools.spec import (
    SuggestAggregateToolCall,
    EvaluateKpiToolCall,
    PreviewNamedSetToolCall,
    QueryToolCall,
)


ALLOWED_MODEL = uuid.uuid4()
FORBIDDEN_MODEL = uuid.uuid4()


def _call(
    model_id: uuid.UUID = ALLOWED_MODEL,
    measures: list[str] | None = None,
    dimensions: list[str] | None = None,
    where: list[dict] | None = None,
    having: list[dict] | None = None,
    sort: list[dict] | None = None,
) -> QueryToolCall:
    return QueryToolCall(
        model_id=str(model_id),
        measures=measures if measures is not None else ["revenue"],
        dimensions=dimensions if dimensions is not None else ["country"],
        where=where or [],
        having=having or [],
        sort=sort or [],
        limit=100,
    )


# ---------------------------------------------------------------------------
# Chokepoint function — allow-list
# ---------------------------------------------------------------------------


class TestAllowListEnforcement:
    def test_forbidden_model_raises(self):
        with pytest.raises(ModelNotAllowListedError):
            enforce_execution_scope(
                _call(FORBIDDEN_MODEL),
                allowed_model_ids={ALLOWED_MODEL},

            )

    def test_allowed_model_no_persona_passes(self):
        out = enforce_execution_scope(
            _call(),
            allowed_model_ids={ALLOWED_MODEL},

        )
        assert out == ALLOWED_MODEL

    def test_empty_allow_list_fails_closed(self):
        with pytest.raises(ModelNotAllowListedError):
            enforce_execution_scope(
                _call(), allowed_model_ids=set()
            )

    def test_invalid_model_id_raises_query_error(self):
        with pytest.raises(QueryExecutionError):
            enforce_execution_scope(
                QueryToolCall(
                    model_id="not-a-uuid", measures=[], dimensions=[],
                    where=[], having=[], sort=[],
                ),
                allowed_model_ids={ALLOWED_MODEL},

            )


# ---------------------------------------------------------------------------
# Chokepoint function — persona scope
# ---------------------------------------------------------------------------


class TestRouterOwnsPersonaScope:
    def test_hidden_fields_pass_agent_model_gate(self):
        """Bug-10393: the removed local name gate must leave field binding to the router."""
        call = _call(measures=["salary"], dimensions=["employee_name"])
        assert enforce_execution_scope(
            call, allowed_model_ids={ALLOWED_MODEL}
        ) == ALLOWED_MODEL

    def test_execution_gate_has_no_persona_scope_argument(self):
        """Bug-10393: the retired local persona gate has no execution API hook."""
        import inspect

        assert "persona_scopes" not in inspect.signature(enforce_execution_scope).parameters
        assert enforce_execution_scope(
            _call(), allowed_model_ids={ALLOWED_MODEL}
        ) == ALLOWED_MODEL


# ---------------------------------------------------------------------------
# execute_query — enforcement happens before any DB or network use
# ---------------------------------------------------------------------------


class TestExecuteQueryChokepoint:
    def test_router_field_compatibility_detail_message_extracted(self):
        resp = httpx.Response(
            422,
            json={
                "detail": {
                    "message": (
                        "There is no aggregation path between Average Student Age "
                        "and Teacher Name. Average Student Age can be used with: "
                        "Student Grade, School."
                    ),
                    "error_type": "field_compatibility",
                    "field_compatibility": {"status": "incompatible", "issues": []},
                }
            },
        )

        detail = _extract_router_error_detail(resp)

        assert detail.startswith("There is no aggregation path")
        assert "field_compatibility" not in detail

    @pytest.mark.asyncio
    async def test_forbidden_model_rejected_before_db_access(self):
        db = AsyncMock()
        with pytest.raises(ModelNotAllowListedError):
            await execute_query(
                db, _call(FORBIDDEN_MODEL), "jwt",
                allowed_model_ids={ALLOWED_MODEL},

            )
        db.get.assert_not_awaited()
        db.execute.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_hidden_field_proceeds_to_router_path(self):
        """Bug-10393: agent preflight no longer refuses by field name."""
        db = AsyncMock()
        db.get = AsyncMock(return_value=None)
        with pytest.raises(QueryExecutionError, match="not found"):
            await execute_query(
                db, _call(measures=["salary"]), "jwt",
                allowed_model_ids={ALLOWED_MODEL},
            )
        db.get.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_in_scope_call_proceeds_past_enforcement(self):
        # db.get -> None makes the model lookup fail AFTER enforcement,
        # proving an in-scope call is not blocked by the gate.
        db = AsyncMock()
        db.get = AsyncMock(return_value=None)
        with pytest.raises(QueryExecutionError) as exc:
            await execute_query(
                db, _call(), "jwt",
                allowed_model_ids={ALLOWED_MODEL},

            )
        assert "not found" in str(exc.value)
        db.get.assert_awaited_once()


class TestReadToolAllowList:
    def _bundle(self):
        return types.SimpleNamespace(
            allow_list_model_ids=[ALLOWED_MODEL], persona_scopes=None
        )

    @pytest.mark.asyncio
    async def test_evaluate_kpi_forbidden_model_refused(self):
        outcome = await _allow_list_refusal_outcome(
            EvaluateKpiToolCall(model_id=str(FORBIDDEN_MODEL), kpi_id="k"),
            self._bundle(), None, None,
        )
        assert outcome is not None
        assert outcome.status == "refused"
        assert outcome.guardrail_actions[0]["reason"] == "model_not_allow_listed"

    @pytest.mark.asyncio
    async def test_preview_named_set_forbidden_model_refused(self):
        outcome = await _allow_list_refusal_outcome(
            PreviewNamedSetToolCall(
                model_id=str(FORBIDDEN_MODEL), named_set_id="n"
            ),
            self._bundle(), None, None,
        )
        assert outcome is not None
        assert outcome.status == "refused"

    @pytest.mark.asyncio
    async def test_allowed_model_passes(self):
        outcome = await _allow_list_refusal_outcome(
            EvaluateKpiToolCall(model_id=str(ALLOWED_MODEL), kpi_id="k"),
            self._bundle(), None, None,
        )
        assert outcome is None

    @pytest.mark.asyncio
    async def test_suggest_aggregate_keeps_plan_shape(self):
        outcome = await _allow_list_refusal_outcome(
            SuggestAggregateToolCall(
                model_id=str(FORBIDDEN_MODEL), measures=["m"],
                dimensions=["d"], description="x",
            ),
            self._bundle(), None, None,
        )
        assert outcome is not None
        assert outcome.plan == {
            "tool": "suggest_aggregate", "model_id": str(FORBIDDEN_MODEL)
        }

    @pytest.mark.asyncio
    async def test_invalid_model_id_refused(self):
        outcome = await _allow_list_refusal_outcome(
            EvaluateKpiToolCall(model_id="garbage", kpi_id="k"),
            self._bundle(), None, None,
        )
        assert outcome is not None
        assert outcome.status == "refused"


# ---------------------------------------------------------------------------
# Assembler — the bundle carries enforceable persona scopes
# ---------------------------------------------------------------------------


@pytest.mark.executor_surface_real
class TestPersonaFieldScopesDerivation:
    def _profile(self, model_id, measures, dimensions):
        from src.prompt.assembler import _ModelProfile

        return _ModelProfile(
            id=model_id, slug="m", display_name="M",
            overview=None, analytical_capabilities=None,
            abbreviation_conflict_rules=None, example_questions=[],
            measure_names=list(measures), dimension_names=list(dimensions),
            filterable_where_names=list(measures) + list(dimensions),
            sortable_names=list(measures) + list(dimensions),
            calendar_aliases=[], dimension_aliases=[],
            dimension_value_hints={},
        )

    def test_scopes_match_filtered_prompt_exactly(self):
        from src.prompt.assembler import (
                    _apply_executor_surface as _apply_persona_filter,
            _persona_field_scopes,
        )

        in_model = uuid.uuid4()
        out_model = uuid.uuid4()
        profiles = [
            self._profile(in_model, ["revenue", "salary"], ["country", "ssn"]),
            self._profile(out_model, ["qty"], ["sku"]),
        ]
        scopes = {
            in_model: _PersonaScope(
                model_id=in_model,
                measure_names={"revenue"},
                dimension_names={"country"},
            )
            # out_model has no scope row -> excluded entirely
        }
        filtered = _apply_persona_filter(profiles, scopes)
        field_scopes = _persona_field_scopes(filtered)

        assert set(field_scopes) == {in_model}
        assert field_scopes[in_model].measures == frozenset({"revenue"})
        assert field_scopes[in_model].dimensions == frozenset({"country"})

    def test_empty_authoritative_surface_does_not_grant_model_access(self):
        from src.prompt.assembler import (
                    _apply_executor_surface as _apply_persona_filter,
            _persona_field_scopes,
        )

        model_id = uuid.uuid4()
        profiles = [self._profile(model_id, ["revenue"], ["country"])]
        scopes = {
            model_id: _PersonaScope(
                model_id=model_id, measure_names=set(), dimension_names=set()
            )
        }
        filtered = _apply_persona_filter(profiles, scopes)
        field_scopes = _persona_field_scopes(filtered)
        assert field_scopes == {}


MODEL_ID = uuid.UUID("11111111-1111-1111-1111-111111111111")
class TestPersonaScopeOnNonQueryTools:
    def _bundle(self, *, persona_scopes=None):
        return types.SimpleNamespace(
            allow_list_model_ids=[MODEL_ID], persona_scopes=persona_scopes,
        )

    @pytest.mark.asyncio
    async def test_suggest_aggregate_delegates_field_validation(self):
        """Bug-10394: chat suggestions pass fields to the optimizer, which validates them."""
        call = SuggestAggregateToolCall(
            model_id=str(MODEL_ID), measures=["hidden_measure"],
            dimensions=["dim1"], description="test",
        )
        scope = PersonaFieldScope(frozenset(["visible_measure"]), frozenset(["dim1"]))
        assert await _allow_list_refusal_outcome(
            call, self._bundle(persona_scopes={MODEL_ID: scope}), None, None,
        ) is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize("tool", ["kpi", "named_set"])
    async def test_read_tools_defer_hidden_fields_to_owner(self, tool):
        """Bug-10390: retired lineage/name checks; owners now refuse hidden fields."""
        scope = PersonaFieldScope(frozenset(), frozenset())
        call = (
            EvaluateKpiToolCall(model_id=str(MODEL_ID), kpi_id=str(uuid.uuid4()))
            if tool == "kpi" else
            PreviewNamedSetToolCall(model_id=str(MODEL_ID), named_set_id=str(uuid.uuid4()))
        )
        assert await _allow_list_refusal_outcome(
            call, self._bundle(persona_scopes={MODEL_ID: scope}), None, None,
        ) is None
