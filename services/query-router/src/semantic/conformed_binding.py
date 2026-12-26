"""Conformed-dimension binding across models: which dimension of each model a shared dimension maps to, and the hierarchy roll-up proof (Bug-10470: split out of ``snapshot_resolver``).

The structural rule lives in ``shared.semantic.conformed_binding`` so the model
service refuses at save, import and publication exactly what serving refuses.
"""
from __future__ import annotations

from typing import Any, TYPE_CHECKING

from shared.semantic import conformed_binding as _shared
from shared.semantic.conformed_binding import ResolvedConformedBinding as ResolvedConformedBinding
from src.semantic import fact_group_membership as _fact_group_membership

if TYPE_CHECKING:
    from src.semantic import snapshot_resolver


def resolve_conformed_binding(
    *,
    shape: snapshot_resolver.DeployedShape,
    model_id: str,
    fact_group_id: str,
    conformed_dimension_id: Any,
    binding_id: Any,
    grain_rank: Any,
    model_label: Any,
) -> ResolvedConformedBinding:
    """Resolve one conformed binding from the deployed shape or refuse the program."""
    try:
        return _shared.resolve_conformed_binding(
            shape=shape,
            model_id=model_id,
            fact_group_id=fact_group_id,
            conformed_dimension_id=conformed_dimension_id,
            binding_id=binding_id,
            grain_rank=grain_rank,
        )
    except _shared.ConformedBindingError as exc:
        raise _fact_group_membership._composed_refusal(model_label, exc.detail) from exc
