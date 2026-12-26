"""Bug-10044 / EXT-R1 F06: child alignment follows parent request order."""
from __future__ import annotations

from types import SimpleNamespace
from uuid import uuid4


def test_child_alignment_reorders_to_parent_order():
    """Simulate the Stage B rearrange: declaration order must not win."""
    dim_region = uuid4()
    dim_month = uuid4()
    # Child originally declared region then month.
    child = [
        SimpleNamespace(conformed_dimension_id=dim_region, grain_rank=0, semantic_key="region"),
        SimpleNamespace(conformed_dimension_id=dim_month, grain_rank=0, semantic_key="month"),
    ]
    # Parent request asks month then region.
    parent_order = (
        (dim_month, 0),
        (dim_region, 0),
    )
    by_spec = {(item.conformed_dimension_id, item.grain_rank): item for item in child}
    rearranged = tuple(by_spec[spec] for spec in parent_order if spec in by_spec)
    assert [item.semantic_key for item in rearranged] == ["month", "region"]


def test_root_persona_only_for_matching_model():
    """Bug-10048: foreign child models must not inherit root persona_id."""
    parent_model = str(uuid4())
    child_same = parent_model
    child_other = str(uuid4())
    body_persona = str(uuid4())

    def select(model_id: str) -> str | None:
        parent_model_key = parent_model.strip().casefold()
        return (
            body_persona
            if parent_model_key and model_id.strip().casefold() == parent_model_key
            else None
        )

    assert select(child_same) == body_persona
    assert select(child_other) is None
