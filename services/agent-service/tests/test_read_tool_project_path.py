"""F-023-09 — evaluate_kpi / preview_named_set must call model-service with
the real project id in the URL path.

The branches previously built ``/api/v1/projects/_/models/...``; model-service
validates the ``project_id`` path segment as a UUID, so the literal ``_``
returned HTTP 422 before any handler ran and both advertised tools were dead on
arrival. These tests assert the real project id is threaded into the URL and a
2xx response from model-service is narrated as a successful turn.
"""
from __future__ import annotations

import types
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from src.pipeline import (
    _run_evaluate_kpi_branch,
    _run_preview_named_set_branch,
    _run_suggest_aggregate_branch,
)
from src.tools.spec import EvaluateKpiToolCall, PreviewNamedSetToolCall, SuggestAggregateToolCall


PROJECT_ID = uuid.uuid4()
MODEL_ID = str(uuid.uuid4())
KPI_ID = str(uuid.uuid4())
NAMED_SET_ID = str(uuid.uuid4())


def _cfg():
    return types.SimpleNamespace(
        project_id=PROJECT_ID,
        agent_output_format="plain",
        disclosure_text=None,
        brand_guidelines=None,
    )


def _mock_client(captured: dict, payload: dict, status_code: int = 200):
    """Build a mock httpx.AsyncClient context manager capturing the POST URL."""
    resp = MagicMock()
    resp.status_code = status_code
    resp.json = MagicMock(return_value=payload)
    resp.text = ""

    async def _post(url, *args, **kwargs):
        captured["url"] = url
        captured["json"] = kwargs.get("json")
        captured["params"] = kwargs.get("params")
        return resp

    client = MagicMock()
    client.post = AsyncMock(side_effect=_post)
    ctx = MagicMock()
    ctx.__aenter__ = AsyncMock(return_value=client)
    ctx.__aexit__ = AsyncMock(return_value=False)
    return MagicMock(return_value=ctx)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status_code,payload,expected_status,expected_text",
    [
        (200, {"status": "recorded", "weight": 3}, "ok", "Weight: 3. Optimizer validation: accepted"),
        (422, {"detail": "Measures are not in the deployed model: missing"},
         "refused", "Measures are not in the deployed model: missing"),
    ],
)
async def test_chat_suggestion_relays_optimizer_outcome_without_creating(
    status_code, payload, expected_status, expected_text,
):
    """The optimizer-owned suggestion replaces immediate creation, including its old reply wording."""
    captured = {}
    call = SuggestAggregateToolCall(
        model_id=MODEL_ID, measures=["revenue"], dimensions=["country"],
        description="speed up this query",
    )
    with (
        patch("src.pipeline.httpx.AsyncClient", _mock_client(captured, payload, status_code)),
        patch("src.pipeline.apply_output_guardrails",
              lambda cfg, text: types.SimpleNamespace(text=text, actions=[])),
        patch("src.pipeline._narration_publisher", lambda cfg, pub: None),
    ):
        outcome = await _run_suggest_aggregate_branch(
            _cfg(), call, "jwt", None, {"input": 0, "output": 0},
        )
    assert captured["url"].endswith("/api/v1/optimize/suggest")
    assert captured["json"] == {
        "model_id": MODEL_ID, "requested_grain": ["country"],
        "requested_measures": ["revenue"],
    }
    assert outcome.status == expected_status
    assert expected_text in outcome.answer_text
    assert outcome.answer_text.startswith("Request submitted to the optimizer for evaluation")
    assert "Measures: revenue; grain: country" in outcome.answer_text
    # Bug-10498: the model's internal id never reaches the user.
    assert MODEL_ID not in outcome.answer_text
    assert "created" not in outcome.answer_text.lower()


@pytest.mark.asyncio
async def test_evaluate_kpi_url_uses_real_project_id():
    captured: dict = {}
    payload = {
        "formatted_value": "USD 1,000.00",
        "formatted_goal": "USD 1,200.00",
        "status_label": "On track",
        "trend_label": "Up",
    }
    with (
        patch("src.pipeline.httpx.AsyncClient", _mock_client(captured, payload)),
        patch("src.pipeline.apply_output_guardrails",
              lambda cfg, text: types.SimpleNamespace(text=text, actions=[])),
        patch("src.pipeline._narration_publisher", lambda cfg, pub: None),
    ):
        outcome = await _run_evaluate_kpi_branch(
            _cfg(),
            EvaluateKpiToolCall(model_id=MODEL_ID, kpi_id=KPI_ID),
            "jwt", None, project_id=PROJECT_ID,
        )

    assert "/projects/_/" not in captured["url"]
    assert f"/projects/{PROJECT_ID}/models/{MODEL_ID}/kpis/{KPI_ID}/evaluate" in captured["url"]
    assert outcome.status == "ok"
    assert "USD 1,000.00" in outcome.answer_text


@pytest.mark.asyncio
async def test_preview_named_set_url_uses_real_project_id():
    captured: dict = {}
    payload = {
        "items": [{"caption": "North"}, {"caption": "South"}],
        "total_count": 2,
        "truncated": False,
    }
    with (
        patch("src.pipeline.httpx.AsyncClient", _mock_client(captured, payload)),
        patch("src.pipeline.apply_output_guardrails",
              lambda cfg, text: types.SimpleNamespace(text=text, actions=[])),
        patch("src.pipeline._narration_publisher", lambda cfg, pub: None),
    ):
        outcome = await _run_preview_named_set_branch(
            _cfg(),
            PreviewNamedSetToolCall(model_id=MODEL_ID, named_set_id=NAMED_SET_ID),
            "jwt", None, project_id=PROJECT_ID,
        )

    assert "/projects/_/" not in captured["url"]
    assert (
        f"/projects/{PROJECT_ID}/models/{MODEL_ID}/named-sets/{NAMED_SET_ID}/preview"
        in captured["url"]
    )
    assert outcome.status == "ok"
    assert "2 members" in outcome.answer_text


@pytest.mark.asyncio
async def test_evaluate_kpi_falls_back_to_cfg_project_id():
    """When the caller omits project_id, the branch uses cfg.project_id."""
    captured: dict = {}
    payload = {"formatted_value": "10"}
    with (
        patch("src.pipeline.httpx.AsyncClient", _mock_client(captured, payload)),
        patch("src.pipeline.apply_output_guardrails",
              lambda cfg, text: types.SimpleNamespace(text=text, actions=[])),
        patch("src.pipeline._narration_publisher", lambda cfg, pub: None),
    ):
        await _run_evaluate_kpi_branch(
            _cfg(),
            EvaluateKpiToolCall(model_id=MODEL_ID, kpi_id=KPI_ID),
            "jwt", None,
        )
    assert f"/projects/{PROJECT_ID}/" in captured["url"]


@pytest.mark.asyncio
@pytest.mark.parametrize("tool,status,detail", [
    ("kpi", 403, "KPI is not available to this persona"),
    ("named_set", 404, "Named set is not available to this persona"),
])
async def test_read_tool_relays_owner_refusal(tool, status, detail):
    """Bug-10390: after removing local name checks, relay the owner's refusal."""
    captured = {}
    branch, call = (
        (_run_evaluate_kpi_branch, EvaluateKpiToolCall(model_id=MODEL_ID, kpi_id=KPI_ID))
        if tool == "kpi" else
        (_run_preview_named_set_branch, PreviewNamedSetToolCall(model_id=MODEL_ID, named_set_id=NAMED_SET_ID))
    )
    with patch("src.pipeline.httpx.AsyncClient", _mock_client(
        captured, {"detail": detail}, status_code=status,
    )):
        outcome = await branch(_cfg(), call, "jwt", None, project_id=PROJECT_ID)
    assert outcome.status == "refused"
    assert outcome.answer_text == detail
    assert outcome.guardrail_actions[0]["reason"] == "owner_refused"


@pytest.mark.asyncio
@pytest.mark.parametrize("branch", ["kpi", "named_set", "suggest"])
async def test_unreadable_success_body_is_an_error_turn(branch):
    """Bug-10497/10498: a 200 whose body is not JSON must not crash the turn."""
    captured: dict = {}
    client = _mock_client(captured, {}, 200)
    client.return_value.__aenter__.return_value.post.side_effect = None
    resp = MagicMock(status_code=200, text="<html>proxy error</html>")
    resp.json = MagicMock(side_effect=ValueError("not json"))
    client.return_value.__aenter__.return_value.post.return_value = resp
    with (
        patch("src.pipeline.httpx.AsyncClient", client),
        patch("src.pipeline.apply_output_guardrails",
              lambda cfg, text: types.SimpleNamespace(text=text, actions=[])),
        patch("src.pipeline._narration_publisher", lambda cfg, pub: None),
    ):
        if branch == "kpi":
            outcome = await _run_evaluate_kpi_branch(
                _cfg(), EvaluateKpiToolCall(model_id=MODEL_ID, kpi_id=KPI_ID),
                "jwt", None, project_id=PROJECT_ID,
            )
        elif branch == "named_set":
            outcome = await _run_preview_named_set_branch(
                _cfg(), PreviewNamedSetToolCall(model_id=MODEL_ID, named_set_id=NAMED_SET_ID),
                "jwt", None, project_id=PROJECT_ID,
            )
        else:
            outcome = await _run_suggest_aggregate_branch(
                _cfg(), SuggestAggregateToolCall(
                    model_id=MODEL_ID, measures=["revenue"], dimensions=["country"],
                    description="speed up"),
                "jwt", None, {"input": 0, "output": 0},
            )
    assert outcome.status in ("error", "refused")
    assert "proxy error" not in outcome.answer_text

@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["kpi", "named_set", "definition"])
@pytest.mark.parametrize("owner_status", [200, 422])
async def test_read_tools_forward_full_current_scope_and_do_not_retry_automatically(tool, owner_status):
    import httpx
    from src.pipeline import _run_describe_model_branch
    from src.tools.spec import DescribeModelToolCall
    foreign, persona, foreign_persona, home_group, foreign_group = [str(uuid.uuid4()) for _ in range(5)]
    bodies = {
        "kpi": {"formatted_value": "42"},
        "named_set": {"items": [{"caption": "North"}], "total_count": 1, "truncated": False},
        "definition": {"decision": "execute", "definition_id": KPI_ID, "definition_kind": "measure",
            "definition_name": "revenue", "definition_text": "Governed revenue."},
    }
    seen = []
    def owner(request):
        seen.append(request)
        return httpx.Response(owner_status, json=bodies[tool] if owner_status == 200 else {"detail": "Requested group is unavailable"})
    real_client = httpx.AsyncClient
    def client(*args, **kwargs):
        return real_client(*args, **kwargs, transport=httpx.MockTransport(owner))
    choices = {MODEL_ID: persona, foreign: foreign_persona}
    groups = {MODEL_ID: home_group, foreign: foreign_group}
    with patch("src.pipeline.httpx.AsyncClient", client):
        if tool == "definition":
            call = DescribeModelToolCall(model_id=MODEL_ID, answer="", question_pattern={"id": "definition_metadata", "recipe_kind": "definition", "slots": {"definition_id": "revenue", "model_scope": "sales"}})
            outcome = await _run_describe_model_branch(
                _cfg(), call, "caller", None, prompt_messages=None, llm_raw_response=None,
                model_persona_id=persona, model_personas=choices, model_fact_groups=groups,
            )
        else:
            branch, call = (
                (_run_evaluate_kpi_branch, EvaluateKpiToolCall(model_id=MODEL_ID, kpi_id=KPI_ID))
                if tool == "kpi" else
                (_run_preview_named_set_branch, PreviewNamedSetToolCall(model_id=MODEL_ID, named_set_id=NAMED_SET_ID))
            )
            outcome = await branch(_cfg(), call, "caller", None, project_id=PROJECT_ID,
                model_persona_id=persona, model_personas=choices, model_fact_groups=groups)
    assert len(seen) == 1
    request = seen[0]
    assert request.headers["authorization"] == "Bearer caller"
    if tool == "definition":
        import json
        body = json.loads(request.content)
        assert body["fact_group_id"] == home_group
        assert body["persona_id"] == persona
        assert body["model_personas"] == choices
        assert body["model_fact_groups"] == groups
    else:
        assert request.url.params["deployed_only"] == "true"
        assert request.url.params["fact_group_id"] == home_group
        assert request.url.params["persona_id"] == persona
        assert request.url.params.get_list("model_persona") == [f"{foreign}:{foreign_persona}"]
        assert request.url.params.get_list("model_fact_group") == [f"{foreign}:{foreign_group}"]
    assert outcome.status == ("ok" if owner_status == 200 else "refused")
    if owner_status != 200:
        assert outcome.answer_text == "Requested group is unavailable"


@pytest.mark.asyncio
@pytest.mark.parametrize("url, error, expected", [
    ("optimizer:8000", None, "not configured"),          # no scheme: configuration
    ("http://optimizer:8000", httpx.ConnectError("down"), "temporarily unavailable"),
])
async def test_bug_7352_suggestion_tells_a_misconfigured_optimizer_from_an_outage(url, error, expected):
    call = SuggestAggregateToolCall(
        model_id=MODEL_ID, measures=["revenue"], dimensions=["country"], description="x",
    )
    real_client = httpx.AsyncClient

    def _client(*args, **kwargs):
        if error is None:
            return real_client(*args, **kwargs)
        def _raise(request):
            raise error
        return real_client(transport=httpx.MockTransport(_raise), **kwargs)

    with (
        patch("src.pipeline.get_settings", lambda: types.SimpleNamespace(OPTIMIZER_URL=url)),
        patch("src.pipeline.httpx.AsyncClient", _client),
        patch("src.pipeline.apply_output_guardrails",
              lambda cfg, text: types.SimpleNamespace(text=text, actions=[])),
        patch("src.pipeline._narration_publisher", lambda cfg, pub: None),
    ):
        outcome = await _run_suggest_aggregate_branch(
            _cfg(), call, "jwt", None, {"input": 0, "output": 0},
        )
    assert outcome.status == "error"
    assert expected in outcome.answer_text
