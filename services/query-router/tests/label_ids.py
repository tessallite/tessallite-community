"""Deterministic UUIDs for fixture ids written as readable labels.

A published snapshot types every id by its declared UUID column and refuses a
value that does not fit (Bug-13111), so fixtures cannot use labels such as
``"t-fact"`` as ids. ``label_id("t-fact")`` is the same UUID every time, so
every cross-reference written with the same label still agrees.
"""
from __future__ import annotations

import uuid
from typing import Any


def label_id(label: Any) -> Any:
    """The UUID for ``label``; ``None`` and an existing UUID are returned as is."""
    if label is None or isinstance(label, uuid.UUID):
        return label
    return uuid.uuid5(uuid.NAMESPACE_OID, str(label))


def orm_row(model_cls: type, row: dict) -> Any:
    """An ORM row built from a snapshot dict, each value typed by its column."""
    from shared.deploy_resolver_core import coerce_snapshot_column

    columns = model_cls.__table__.columns
    return model_cls(**{
        key: coerce_snapshot_column(value, columns[key])
        for key, value in row.items() if key in columns
    })
