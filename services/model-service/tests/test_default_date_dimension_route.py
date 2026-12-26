"""The default date pick list is reachable (Bug-10929).

``/measures/default-date-dimensions`` shares its prefix with
``/measures/{measure_id}``. Declared after it, the literal path would be read
as a measure id and answered 422, so the pick list would never load.
"""
from __future__ import annotations

import pytest

from src.api.measures import router

pytestmark = pytest.mark.unit


def test_pick_list_route_is_matched_before_the_measure_id_route():
    paths = [
        route.path for route in router.routes
        if "GET" in getattr(route, "methods", ())
    ]
    prefix = "/projects/{project_id}/models/{model_id}/measures"
    assert paths.index(f"{prefix}/default-date-dimensions") < paths.index(
        f"{prefix}/{{measure_id}}"
    )
