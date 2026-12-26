"""Bug-10410: governed bound IDs decide whether result values may reach AI."""
import json
import types
import uuid
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch

from shared.tests.scoped_records import scoped_scalar
import pytest

from tests.prompt_data import prompt_data

from shared.db.models import Model, ModelVersion
from shared.result_members import wire_column_members
from shared.semantic.ai_disclosure import result_values_may_reach_ai
from shared.semantic.kpi_formatter import measure_spreadsheet_override
from src.exec.query import QueryExecution
from src.narrate.narrate import narrate_answer
from src.pipeline import (
    SENSITIVE_RESULT_NOTICE, _run_evaluate_kpi_branch,
    _run_preview_named_set_branch, judge_dispatch_mode, run_turn,
)
from src.prompt.assembler import _format_history
from src.api.conversations import _prior_turns_for_judge
from src.tools.spec import EvaluateKpiToolCall, PreviewNamedSetToolCall
from .conftest import make_judge_history_db
from .test_read_tool_project_path import _cfg, _mock_client


@pytest.mark.asyncio
@pytest.mark.parametrize("kind, label, value, measure_formats, display", [
    ("dimension", "customer", "John Doe", {}, "John Doe"),
    ("measure", "salary", 12345.67, {"salary": "currency"}, "€12,345.67"),
    ("unformatted measure", "ratio", 0.00001, {}, "1e-05"),
    ("calculated alias", "private_total", 24691.34, {}, "24691.34"),
    ("computed share", "share_percent", 20.274909320988487, {}, "20.27"),
    ("untagged", "salary", 5, {}, "5"),
    ("redeployed", "ratio", 0.875, {"ratio": "percent_2dp"}, "87.50%"),
    ("redeployed chart", "ratio", 0.452, {"ratio": "percent_2dp"}, "45.20%"),
    ("redeployed chart without table", "ratio", 0.452, {"ratio": "percent_2dp"}, "45.20%"),
    ("redeployed table", "ratio", 0.452, {"ratio": "percent_2dp"}, "45.20%"),
    ("redeployed member chart", "ratio", 0.452, {"ratio": "percent_2dp"}, "45.20%"),
    ("redeployed member sample", "ratio", 0.452, {"ratio": "percent_2dp"}, "45.20%"),
    ("redeployed kpi without table", "ratio", 0.452, {"ratio": "percent_2dp"}, "45.20%"),
    ("redeployed withheld", "ratio", 0.875, {"ratio": "percent_2dp"}, "87.50%"),
    ("metadata missing", "ratio", 0.875, {}, "0.875"),
    ("metadata missing withheld", "ratio", 0.875, {}, "0.875"),
    ("boolean", "active", True, {}, "True"),
    ("redeployed scaled text withheld", "total", "9007199254740993", {"total": '#,##0,,"M"'}, "9007199254740993"),
    ("redeployed decimal scaling", "total", "9007199254740993", {"total": '#,##0,,"M"'}, "9,007,199,255M"),
    ("redeployed decimal scaling withheld", "total", "9007199254740993",
     {"total": '#,##0,,.000000"M"'}, "9,007,199,254.740993M"),
    ("unsupported scientific withheld", "total", 1250, {"total": "0.00E+00"}, "1250"),
    ("redeployed negative section", "total", -1250, {"total": "#,##0;(#,##0)"}, "(1,250)"),
    ("redeployed negative section withheld", "total", -1250, {"total": "#,##0;(#,##0)"}, "(1,250)"),
    ("unsupported per mille", "ratio", 0.125, {"ratio": "0.0‰"}, "0.125"),
    ("unsupported zero padding", "total", 42, {"total": "0000"}, "42"),
    ("unsupported optional decimals", "total", 1.2, {"total": "0.00##"}, "1.2"),
    ("redeployed percent pattern", "ratio", 0.125, {"ratio": "0.000%"}, "12.500%"),
    ("redeployed ungrouped percent pattern", "ratio", 12.345, {"ratio": "0.00%"}, "1234.50%"),
    ("redeployed fixed currency pattern", "total", 1234.565, {"total": "#,##0.00 £"}, "1,234.57 £"),
    ("redeployed without format", "ratio", 0.875, {"ratio": None}, "0.875"),
])
async def test_tagged_result_formats_client_table_without_sending_values_to_ai(
    kind, label, value, measure_formats, display,
):
    model_id, tagged_id = uuid.uuid4(), uuid.uuid4()
    uses_router = kind.startswith(("redeployed", "metadata missing", "unsupported"))
    withheld = kind != "untagged" and (not uses_router or kind.endswith("withheld"))
    member_chart = kind == "redeployed member chart"
    member_sample = kind == "redeployed member sample"
    typed_members = member_chart or member_sample
    chart = kind.startswith("redeployed chart") or member_chart
    kpi = kind == "redeployed kpi without table"
    table_only = kind == "redeployed table" or member_sample
    sample_limit = 30 if table_only or typed_members else 1
    use_html = (chart and not member_chart) or kpi or table_only
    hide_table = kind.endswith("without table")
    dimensions = ["region"] if chart or table_only else []
    row = {"region": "North", label: value} if dimensions else {label: value}
    rows = [row, {"region": "South", label: 0.904}] if dimensions else [row]
    if table_only:
        rows += [{"region": f"Region {index}", label: 0.352} for index in range(48)]
        rows.append({"region": "Outside sample", label: 0.123})
    if typed_members:
        rows = [
            {"region": "NULL", label: value},
            {"region": Decimal("12.50"), label: 0.18},
            {"region": "12.50", label: 0.904},
            {"region": "", label: 0.1},
            {"region": "—", label: 0.2},
            *({"region": f"Region {index}", label: 0.352} for index in range(47 if member_sample else 0)),
            {"region": None, label: 0.123},
        ]
    column_members = wire_column_members(["region"], rows) if typed_members else {}
    if typed_members:
        rows = json.loads(json.dumps(rows, default=str))
    columns = list(rows[0])
    execution = QueryExecution(
        sql="SELECT governed", columns=[label], rows=[row], governed_rows=[row],
        bound_field_ids=[str(tagged_id)], rows_returned=1, route_type="source",
        bound_source_columns=[{"model_id": str(model_id), "column_id": str(tagged_id)}],
        routed_sql="SELECT governed", aggregate_id=None, pocket_id=None, execution_ms=1,
        measure_formats=measure_formats,
    )
    adapter = MagicMock()
    measure = "amount" if kind == "computed share" else label
    projections = [{"alias": label, "expr": {"arith": "mul", "left": {"literal": 100}, "right": {
        "fn": "ratio_to_total", "args": [{"fn": "sum", "args": [{"field": measure}]}],
    }}}] if kind == "computed share" else []
    plan = json.dumps({
        "query": {"model_id": str(model_id), "measures": [measure], "dimensions": dimensions,
                  "projections": projections},
    })
    adapter.complete = AsyncMock(side_effect=[plan, f"The result is {display}."])
    adapter.last_usage = {"input_tokens": 1, "output_tokens": 1}
    cfg = types.SimpleNamespace(project_id=uuid.uuid4(), judge_mode="sync",
                                max_query_complexity=0, safety_policy="",
                                chart_type_selector="bar" if chart else "auto" if kpi else "none",
                                include_data_table=not hide_table,
                                chart_renderer="html" if use_html else "echarts")
    conv = types.SimpleNamespace(id=uuid.uuid4(), persona_id=None, pinned_model_id=None)
    bundle = types.SimpleNamespace(
        system="system", user="question", narration_system="narrator",
        allow_list_model_ids={model_id}, prior_questions=[], persona_scopes=None,
    )
    db = AsyncMock()
    cited = {"kind": "measure", "id": str(tagged_id), "name": label, "value": None}
    known = MagicMock()
    known.all.return_value = [(model_id, tagged_id)]
    db.execute.return_value = known
    prior_version_id, executed_version_id = uuid.uuid4(), uuid.uuid4()
    planned_model = types.SimpleNamespace(
        id=model_id, slug="sales", display_name="Sales", deployed_version_id=prior_version_id,
        deploy_epoch=7, project_id=cfg.project_id,
    )
    planned_version = types.SimpleNamespace(
        id=prior_version_id, model_id=model_id,
        snapshot_json={
            "measures": [{"name": measure, "default_agg": "sum", "format": "currency"}],
            "dimensions": [{"name": "region", "data_type": "text"}] if dimensions else [],
        },
    )
    db.get.side_effect = lambda cls, _id: {Model: planned_model, ModelVersion: planned_version}.get(cls)
    db.scalar = scoped_scalar(db)
    router_response = {
        "columns": columns, "rows": rows, "route_type": "source",
        "executed_deployed_version_id": str(executed_version_id), "executed_deploy_epoch": 8,
        "bound_source_columns": execution.bound_source_columns,
        **({"column_roles": {"region": "dimension", label: "measure"}} if member_sample else {}),
        **({"result_members": column_members} if typed_members else {}),
    }
    if kind.startswith("redeployed decimal"):
        router_response["decimal_columns"] = [label]
    if measure_formats:
        router_response["output_measures"] = {
            label: {"measure_id": str(tagged_id), "measure_name": label, "format": measure_formats[label]},
        }
    execution_patch = (
        patch("src.exec.query.httpx.AsyncClient", _mock_client({}, router_response)) if uses_router
        else patch("src.pipeline.execute_query", AsyncMock(return_value=execution))
    )
    narrator_patch = (
        patch("src.pipeline.narrate_answer", wraps=narrate_answer) if uses_router
        else patch("src.pipeline.narrate_answer", AsyncMock(return_value="The result is 5."))
    )
    with (
        patch("src.pipeline.scan_input_message", return_value=types.SimpleNamespace(ok=True)),
        patch("src.pipeline.assemble_prompt", AsyncMock(return_value=bundle)),
        patch("src.pipeline.resolve_agent_llm_failover_configs", AsyncMock(return_value=[
            types.SimpleNamespace(provider="test", model_name="test", timeout_seconds=30),
        ])),
        patch("src.pipeline.check_budget", AsyncMock(return_value=None)),
        patch("src.pipeline.build_adapter", return_value=adapter),
        patch("src.pipeline.RetryingAdapter", side_effect=lambda a: a),
        execution_patch,
        patch("src.pipeline.get_setting", AsyncMock(return_value="EUR")),
        patch("shared.semantic.ai_disclosure.tagged_column_ids", AsyncMock(return_value={tagged_id} if withheld else set())),
        patch("src.pipeline._MAX_NARRATE_ROWS", sample_limit),
        narrator_patch as narrator,
        patch("src.pipeline.narrate_answer_stream", AsyncMock()) as stream_narrator,
        patch("src.pipeline.apply_output_guardrails", side_effect=lambda _cfg, text: types.SimpleNamespace(text=text, actions=[])),
        patch("src.pipeline.build_citations", AsyncMock(return_value=[cited])) as cite,
    ):
        outcome = await run_turn(
            db=db, cfg=cfg, conversation=conv,
            user_message="show result", jwt_token="token",
        )
    # Bug-19617: every answer names its measures; a withheld one cites no value.
    assert outcome.citations == [cited]
    if withheld:
        assert cite.await_args.args[4] == []
    # Bug-19578: the review is told which figures carry the model's currency.
    assert outcome.result_meta.get("currency_columns", {}) == {
        name: "EUR" for name, fmt in (measure_formats or {}).items() if fmt == "currency"
    }
    # Bug-19599: worksheets take the measure formats from the answer.
    annotated = outcome.result_meta.get("annotation", {"measures": {}})["measures"]
    for name, fmt in (measure_formats or {}).items():
        code = measure_spreadsheet_override(fmt) if fmt else None
        assert annotated[name] == {"format": fmt, **({"worksheet_format": code} if code is not None else {})}
    if not uses_router and not withheld:
        assert outcome.answer_text == "The result is 5."
        narrator.assert_awaited_once()
        return
    if typed_members:
        assert outcome.result_sample == rows[:50]
        if member_sample:
            assert outcome.result_meta["sample_members"][:3] == column_members["region"][:3]
            assert outcome.result_meta["sample_members"][0]["label"] == '"NULL"'
        else:
            assert "sample_members" not in outcome.result_meta
        assert outcome.result_meta["sample_member_labels"][:5] == [
            {"region": '"NULL"'}, {}, {"region": '"12.50"'}, {"region": '""'}, {},
        ]
        table = json.loads(outcome.rendered_output) if member_chart else outcome.result_meta["table"]
        assert table["table_rows"] == rows
        assert table["table_member_labels"][:len(outcome.result_sample)] == outcome.result_meta["sample_member_labels"]
        assert table["table_member_labels"][-1] == {"region": "NULL"}
        if member_chart:
            assert outcome.result_meta["sample_member_labels"][-1] == {"region": "NULL"}
            assert outcome.chart_type == "bar"
            assert table["chart_members"]["region"] == column_members["region"]
            assert [(row["region"], row[label]) for row in table["rows"][1:3]] == [
                ("12.50", 0.18), ("12.50", 0.904),
            ]
        else:
            assert outcome.chart_type is None
            assert outcome.result_sample[-1]["region"] is not None
            assert table["table_rows"][-1]["region"] is None
            assert ">NULL</td>" in outcome.rendered_output
            assert ">&quot;&quot;</td>" in outcome.rendered_output
            assert ">—</td>" in outcome.rendered_output
        prompt = adapter.complete.await_args.args[1]
        shown = prompt_data(prompt)[-1]["sample_rows"]
        assert [(row["region"], row[label]) for row in shown[:3]] == [
            ('"NULL"', "45.20%"), ("12.50", "18.00%"), ('"12.50"', "90.40%"),
        ]
        return
    if use_html:
        assert outcome.chart_type == ("bar" if chart else "kpi" if kpi else None)
        assert display in outcome.rendered_output
        if chart:
            assert f'>{display}</span>' in outcome.rendered_output
            assert "--size: 0.5" in outcome.rendered_output
        table = outcome.result_meta["table"]
    else:
        table = json.loads(outcome.rendered_output)
        assert table["chart_type"] is None
        assert table["include_table"]
    display_rows = (
        [{"region": "North", label: display}, {"region": "South", label: "90.40%"}]
        if dimensions else [{label: display}]
    )
    if isinstance(value, bool):
        display_rows = [{}]
    if table_only:
        display_rows += [{"region": f"Region {index}", label: "35.20%"} for index in range(48)]
        display_rows.append({"region": "Outside sample", label: "12.30%"})
    if hide_table:
        assert table is None
    else:
        assert table["table_columns"] == columns
        assert table["table_rows"] == rows
        assert table["table_display_rows"] == display_rows
    assert outcome.result_meta["sample_display_rows"] == display_rows[:50]
    assert outcome.result_sample == rows[:50]
    if uses_router:
        assert outcome.result_meta.get("number_formats_unavailable", False) == (
            not measure_formats or kind.startswith("unsupported")
        )
    if not withheld:
        narrator.assert_awaited_once()
        prompt = adapter.complete.await_args.args[1]
        shown = prompt_data(prompt)[-1]["sample_rows"]
        assert shown == (display_rows if measure_formats else rows)[:sample_limit]
        assert narrator.await_args.kwargs["fixtures"]["rows_sent_to_narrator"] == len(shown)
        return
    assert outcome.answer_text == SENSITIVE_RESULT_NOTICE
    assert outcome.diagnostics["ai_disclosure"] == "result_values_withheld"
    assert judge_dispatch_mode(cfg, outcome.status, outcome.diagnostics) is None
    adapter.complete.assert_awaited_once()
    narrator.assert_not_awaited()
    stream_narrator.assert_not_awaited()


@pytest.mark.asyncio
async def test_only_bound_ids_govern_disclosure_even_when_label_changes():
    model_id, tagged_id, plain_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    db = AsyncMock()
    result = MagicMock()
    result.all.return_value = [(model_id, tagged_id), (model_id, plain_id)]
    db.execute.return_value = result

    def lineage(column_id):
        return [{"model_id": str(model_id), "column_id": str(column_id)}]

    with patch("shared.semantic.ai_disclosure.tagged_column_ids", AsyncMock(return_value={tagged_id})):
        assert not await result_values_may_reach_ai(db, lineage(tagged_id))
        assert await result_values_may_reach_ai(db, lineage(plain_id))
        assert not await result_values_may_reach_ai(db, None)
        assert not await result_values_may_reach_ai(db, [{"model_id": str(model_id), "column_id": "unprovable"}])
        assert not await result_values_may_reach_ai(db, lineage(uuid.uuid4()))


def test_untagged_result_keeps_configured_judge():
    cfg = types.SimpleNamespace(judge_mode="sync")
    assert judge_dispatch_mode(cfg, "ok", None) == "sync"


@pytest.mark.asyncio
async def test_later_provider_history_keeps_result_values_out():
    turn = types.SimpleNamespace(
        id=uuid.uuid4(), turn_index=0, user_message="show customers",
        answer_text=SENSITIVE_RESULT_NOTICE, llm_plan=None,
        rendered_output="<pre>John Doe</pre>", query_result_sample=[{"customer": "John Doe"}],
    )
    assert "John Doe" not in _format_history([turn])
    conversation_id = uuid.uuid4()
    db = make_judge_history_db(conversation_id, [turn])
    history = await _prior_turns_for_judge(db, conversation_id)
    assert "John Doe" not in json.dumps(history)


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["kpi", "named_set"])
@pytest.mark.parametrize("tagged", [True, False])
async def test_special_result_disclosure_controls_judge_and_later_history(tool, tagged):
    model_id, field_id = uuid.uuid4(), uuid.uuid4()
    sentinel = "TAGGED_CUSTOMER_SENTINEL"
    payload = (
        {"formatted_value": sentinel, "bound_source_columns": [{"model_id": str(model_id), "column_id": str(field_id)}]}
        if tool == "kpi" else
        {"items": [{"caption": sentinel}], "total_count": 1,
         "bound_source_columns": [{"model_id": str(model_id), "column_id": str(field_id)}]}
    )
    db = AsyncMock()
    known = MagicMock()
    known.all.return_value = [(model_id, field_id)]
    db.execute.return_value = known
    captured = {}
    with (
        patch("src.pipeline.httpx.AsyncClient", _mock_client(captured, payload)),
        patch("src.pipeline.apply_output_guardrails",
              side_effect=lambda cfg, text: types.SimpleNamespace(text=text, actions=[])),
        patch("src.pipeline._narration_publisher", return_value=None),
        patch("shared.semantic.ai_disclosure.tagged_column_ids",
              AsyncMock(return_value={field_id} if tagged else set())),
    ):
        if tool == "kpi":
            outcome = await _run_evaluate_kpi_branch(
                _cfg(), EvaluateKpiToolCall(model_id=str(model_id), kpi_id=str(uuid.uuid4())),
                "jwt", None, db=db,
            )
        else:
            outcome = await _run_preview_named_set_branch(
                _cfg(), PreviewNamedSetToolCall(model_id=str(model_id), named_set_id=str(uuid.uuid4())),
                "jwt", None, db=db,
            )
    assert sentinel in outcome.answer_text
    assert sentinel in json.dumps(outcome.result_sample)
    for mode in ("sync", "async"):
        dispatch = judge_dispatch_mode(
            types.SimpleNamespace(judge_mode=mode), outcome.status, outcome.diagnostics,
        )
        assert dispatch is (None if tagged else mode)
    if tagged:
        assert SENSITIVE_RESULT_NOTICE in outcome.answer_text
        assert sentinel not in json.dumps(outcome.semantic_query)
        turn = types.SimpleNamespace(
            id=uuid.uuid4(), turn_index=0, user_message="show the value",
            answer_text=outcome.answer_text, llm_plan={"diagnostics": outcome.diagnostics},
            semantic_query=outcome.semantic_query,
        )
        assert sentinel not in _format_history([turn])
        conversation_id = uuid.uuid4()
        history_db = make_judge_history_db(conversation_id, [turn])
        history = await _prior_turns_for_judge(history_db, conversation_id)
        assert sentinel not in json.dumps(history)
