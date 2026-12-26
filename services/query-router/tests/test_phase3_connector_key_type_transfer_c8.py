"""P3-C8 — composition preparation accepts connector key spellings via type_kind."""
from __future__ import annotations

import pytest

from shared.db.runtime_workarea_contracts import type_kind


@pytest.mark.parametrize(
    ("raw", "canonical"),
    [
        ("NUMERIC(20,0)", "NUMERIC"),
        ("INT64", "BIGINT"),
        ("STRING", "TEXT"),
        ("VARCHAR(32)", "TEXT"),
    ],
)
def test_composition_type_kind_accepts_connector_key_spellings(raw, canonical):
    # snapshot_resolver / row_aligned_contract call type_kind on column metadata.
    _kind, mapped = type_kind(raw)
    assert mapped == canonical


def test_composition_type_kind_stores_float64_as_numeric():
    """Owner decision 2026-10-14 (Bug-11343): floating point is stored as NUMERIC."""
    assert type_kind("FLOAT64") == ("numeric", "NUMERIC")
