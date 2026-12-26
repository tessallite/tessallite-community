"""Bug-9023: the model data-freshness date is served as the Info measure
"Data Refreshed" from model-service ``trust_meta.data_refreshed_at``."""
from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from src.dax import xmla_server
from src.dax.xmla_server import _build_trust_info_measures, _referenced_info_measures


def test_data_refreshed_is_advertised_in_the_info_folder():
    by_name = {m["name"]: m for m in _build_trust_info_measures()}
    m = by_name["_info_data_refreshed"]
    assert m["display_name"] == "Data Refreshed"
    assert m["xmla_data_type"] == "string"
    assert m["is_hidden"] is False


def test_display_and_internal_names_resolve_to_the_measure():
    assert _referenced_info_measures(
        "SELECT {[Measures].[Data Refreshed]} ON COLUMNS FROM [m]"
    ) == ["_info_data_refreshed"]
    assert _referenced_info_measures(
        "SELECT {[Measures].[_info_data_refreshed]} ON COLUMNS FROM [m]"
    ) == ["_info_data_refreshed"]


@pytest.mark.asyncio
async def test_value_comes_from_trust_meta_and_blank_when_never_refreshed():
    models = [
        {"id": "m1", "trust_meta": {"data_refreshed_at": "2026-09-22T20:00:00+00:00"}},
        {"id": "m2", "trust_meta": {"data_refreshed_at": None}},
    ]
    with patch.object(
        xmla_server, "list_all_models_for_tenant", AsyncMock(return_value=models),
    ):
        v1 = await xmla_server._fetch_trust_values("m1", "t", "jwt")
        v2 = await xmla_server._fetch_trust_values("m2", "t", "jwt")
    assert v1["_info_data_refreshed"] == "2026-09-22T20:00:00+00:00"
    assert v2["_info_data_refreshed"] == ""
