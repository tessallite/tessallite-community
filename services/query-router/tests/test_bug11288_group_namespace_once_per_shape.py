"""Bug-11288: a catalogue build proves group membership once per deployed shape.

Every governed check of a field-list build that names a fact group prepares
that group's namespace (``fact_group_binding_surface``). A field's membership
depends only on the deployed shape, so repeating the check must not validate
the shape's fact groups again for every field.
"""
from __future__ import annotations

from types import SimpleNamespace

from src.ir.logical_query import BoundQuery, LogicalQuery
from src.semantic import fact_group_membership, fact_group_selection
from src.semantic.snapshot_resolver import DeployedShape

_FIELDS = 10
_CHECKS = 3


def _surface() -> BoundQuery:
    tables = {
        "fact-a": {"id": "fact-a", "table_type": "fact"},
        "fact-b": {"id": "fact-b", "table_type": "fact"},
        "dim": {"id": "dim", "table_type": "dim_detail"},
    }
    columns, measures = {}, []
    for table in ("fact-a", "fact-b"):
        for i in range(_FIELDS):
            column_id = f"{table}-c{i}"
            columns[column_id] = {"id": column_id, "model_table_id": table, "column_name": f"v{i}"}
            measures.append(SimpleNamespace(id=f"{table}-m{i}", name=f"{table}_m{i}",
                                            measure_type="standard", source_column_id=column_id))
    columns["dim-c"] = {"id": "dim-c", "model_table_id": "dim", "column_name": "region"}
    dimensions = [SimpleNamespace(id="d-region", name="region", source_column_id="dim-c")]
    shape = DeployedShape(
        measures=measures, dimensions=dimensions, hidden_column_ids=set(),
        physical_columns_all=set(), physical_columns_visible=set(),
        columns_by_id=columns, tables_by_id=tables,
        fact_groups=[
            {"id": "group-a", "table_bindings": [{"model_table_id": "fact-a"}, {"model_table_id": "dim"}]},
            {"id": "group-b", "table_bindings": [{"model_table_id": "fact-b"}, {"model_table_id": "dim"}]},
        ],
    )
    return BoundQuery(
        logical_query=LogicalQuery(
            model_id="model-1", protocol="jdbc", raw_query="", requested_measures=[],
            requested_dimensions=[], filters=[], grain=[], order_by=[], limit=None,
            offset=None, query_fingerprint="",
        ),
        model=SimpleNamespace(display_name="Sales"), deployed_shape=shape,
        resolved_measures=list(measures), resolved_dimensions=list(dimensions), resolved_filters=[],
    )


def test_repeated_group_namespaces_validate_the_groups_once(monkeypatch):
    surface = _surface()
    validations = []
    validate = fact_group_membership._validate_fact_group_membership
    monkeypatch.setattr(
        fact_group_membership, "_validate_fact_group_membership",
        lambda *a, **k: validations.append(1) or validate(*a, **k),
    )
    namespaces = [fact_group_selection.fact_group_binding_surface(surface, "group-a")
                  for _ in range(_CHECKS)]

    for namespace in namespaces:
        assert [m.id for m in namespace.resolved_measures] == [f"fact-a-m{i}" for i in range(_FIELDS)]
        assert [d.id for d in namespace.resolved_dimensions] == ["d-region"]
    # Before: each field of each check validated both groups again
    # (3 checks x 21 fields x 2 groups = 126). Now each group once.
    assert len(validations) == len(surface.deployed_shape.fact_groups)
