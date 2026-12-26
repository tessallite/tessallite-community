"""FC compound evaluation findings are superseded by tool removal (Bug-10363)."""
import json
from src.tools.spec import RefuseToolCall, parse_tool_call


def test_fc_compound_inputs_are_refused_before_validation():
    """Replaces calculator validation: any compound plan now refuses without alignment."""
    call = parse_tool_call(json.dumps({"compound_query": {"expression": {"const": 1}}}))
    assert isinstance(call, RefuseToolCall)
