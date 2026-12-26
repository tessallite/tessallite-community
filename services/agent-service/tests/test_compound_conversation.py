"""Legacy compound conversation plans now refuse (Bug-10363)."""
import json
from src.tools.spec import RefuseToolCall, parse_tool_call


def test_follow_up_compound_plan_refuses():
    """Replaces old alignment conversations: follow-up arithmetic is unsupported."""
    call = parse_tool_call(json.dumps({"compound_query": {"steps": [{"name": "a"}]}}))
    assert isinstance(call, RefuseToolCall)
    assert call.reason == "cross_query_calculation_unsupported"
