"""Bug-10379: a visible KPI grants access to its complete saved history."""
from types import SimpleNamespace
from uuid import uuid4

import pytest

from src.api.kpis import _has_cross_model_measure

pytestmark = pytest.mark.unit


def test_cross_model_reference_and_program_bypass_outer_cache():
    """Bug-10380's cache guard remains after the history policy changes."""
    assert _has_cross_model_measure([SimpleNamespace(cross_model_source_measure_id=uuid4())])
    assert _has_cross_model_measure([SimpleNamespace(semantic_program_id=uuid4())])
    assert not _has_cross_model_measure([SimpleNamespace(measure_type="standard")])
