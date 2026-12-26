"""Bug-10554: the router reads SQL only; DAX has one translator, in the gateway.

The router used to accept protocol ``dax`` and parse DAX with a second
translator of its own (``parsing/dax_normalizer.py``), a copy of the gateway's
function (pinned rule 3). A DAX request is now refused at the HTTP boundary
with a pointer to the XMLA endpoint, whose translator plans DAX into SQL over
the model and sends that.

Guard: this module. Tier: T1.
"""
from __future__ import annotations

import pytest
from pydantic import ValidationError

from src.api.routes import ExecuteRequest

pytestmark = pytest.mark.unit


def test_a_dax_request_is_refused_with_the_xmla_pointer():
    with pytest.raises(ValidationError, match="send DAX to the XMLA endpoint"):
        ExecuteRequest(model_id="m", raw_query="EVALUATE ROW(\"x\", 1)", protocol="dax")


@pytest.mark.parametrize("protocol", ["jdbc", "mcp"])
def test_sql_protocols_are_accepted(protocol):
    assert ExecuteRequest(model_id="m", raw_query="SELECT 1 FROM m", protocol=protocol).protocol == protocol


def test_the_request_has_no_pre_parsed_dax_field():
    assert "parsed_dax" not in ExecuteRequest.model_json_schema()["properties"]
