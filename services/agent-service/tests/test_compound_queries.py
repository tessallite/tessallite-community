"""The retired compound tool must not be offered or executed (Bug-10363)."""
import json
from src.tools.spec import RefuseToolCall, make_tool_spec, parse_tool_call


def test_planner_tool_spec_omits_compound_query():
    """Replaces tests for the removed calculator: the planner has no compound tool."""
    assert '"compound_query"' not in make_tool_spec()


def test_legacy_compound_plan_refuses_calculation():
    """Replaces parsing/evaluation tests: a stale plan refuses before execution."""
    call = parse_tool_call(json.dumps({"compound_query": {"steps": []}}))
    assert isinstance(call, RefuseToolCall)
    assert call.reason == "cross_query_calculation_unsupported"
    assert "each figure separately" in call.message
