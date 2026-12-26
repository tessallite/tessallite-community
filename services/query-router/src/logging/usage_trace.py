"""Immutable bound usage carried only between an internal child and its parent."""
from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
import json
from typing import Any
from uuid import UUID


def workload_binding_identity(bound, *, projection_passthrough_proven: bool = False) -> str | None:
    """Compare complete binder-owned usage, never reconstruct names from SQL.

    Complex/passthrough statements have no complete usage carrier yet. Unknown
    evidence cannot retain historical demand across a namespace change.
    This is accounting evidence only, never query admission or visibility.
    """
    from src.logging.query_logger import _usage_refs

    if (bound.deployed_shape is None or getattr(bound.logical_query, "has_complex_sql", False)
            or (bound.has_passthrough_expressions and not projection_passthrough_proven)):
        return None
    refs, objects = _usage_refs(bound)
    fields = [*bound.resolved_dimensions, *bound.resolved_measures,
              *bound.resolved_filter_dimensions_by_name.values()]
    if any(not getattr(field, "id", None) and getattr(field, "name", None) != "__row_count" for field in fields):
        return None
    columns = sorted({(ref["column_id"], ref["semantic_type"], ref["semantic_id"], ref["role"]) for ref in refs})
    semantic = sorted({(ref["object_type"], ref["object_id"], ref["role"]) for ref in objects})
    identity = (str(bound.model.id), getattr(bound.logical_query, "composed_fact_group_id", None), columns, semantic)
    return sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()


def _identity(model: Any, tenant_id: str) -> tuple[str, str, str, str, int]:
    epoch = model.deploy_epoch
    if isinstance(epoch, bool) or not isinstance(epoch, int) or epoch < 0:
        raise ValueError("The child deploy epoch is unknown")
    return (str(tenant_id), str(UUID(str(model.project_id))), str(UUID(str(model.id))),
            str(UUID(str(model.deployed_version_id))), epoch)


@dataclass(frozen=True)
class BoundUsageTrace:
    identity: tuple[str, str, str, str, int]
    columns: tuple[tuple[tuple[str, str], ...], ...]
    objects: tuple[tuple[tuple[str, str], ...], ...]

    @classmethod
    def from_bound(cls, bound, decision, tenant_id, refs, objects):
        """Freeze binder-owned references; unknown proof stays unknown."""
        from src.semantic.fact_group_selection import row_security_binding_scope

        shape = bound.deployed_shape
        if shape is None:
            return None
        columns = list(refs)
        compiled = getattr(decision, "security_compiled", None)
        secured = getattr(compiled, "security_dimension_bindings", ()) or ()
        if secured:
            scope = row_security_binding_scope(
                bound, group_id=getattr(bound.logical_query, "composed_fact_group_id", None),
                model_label=str(bound.model.id),
            )
            if scope is None:
                return None
            for semantic, physical, owner in secured:
                field = scope["dimensions"].get(semantic)
                if (field is None or field["column_name"] != physical
                        or (physical, owner) not in field["owners"]):
                    return None
                columns.append({
                    "column_id": field["column_id"], "semantic_type": "dimension",
                    "semantic_id": field["dimension_id"], "semantic_name": semantic,
                    "role": "security",
                })
        # Membership is checked against this child's pinned snapshot, never a
        # fresh metadata lookup or a parent SQL/name reconstruction.
        if any(ref["column_id"] not in shape.columns_by_id for ref in columns):
            return None
        def freeze(values):
            return tuple(dict.fromkeys(tuple(sorted(value.items())) for value in values))
        return cls(_identity(bound.model, tenant_id), freeze(columns), freeze(objects))


def merge_child_usage(traces, *, model, tenant_id):
    """Validate local provenance and preserve reference roles across parts."""
    expected = _identity(model, tenant_id)
    if not traces or any(not isinstance(t, BoundUsageTrace) or t.identity != expected for t in traces):
        return None, None
    return tuple([
        dict(ref) for ref in dict.fromkeys(ref for trace in traces for ref in getattr(trace, field))
    ] for field in ("columns", "objects"))
