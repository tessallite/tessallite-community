"""P3-C6a storage boundary for model fact tables.

FactGroup declarations, rather than a model-wide partial index, identify the
safe population boundary for composed execution. Model-table aliases remain
the storage-level identity constraint.
"""
from __future__ import annotations

import pytest

from shared.db.models import ModelTable

pytestmark = pytest.mark.unit


def test_model_table_retains_alias_constraint_without_fact_index():
    table = ModelTable.__table__
    index_names = {index.name for index in table.indexes}
    constraint_names = {
        constraint.name
        for constraint in table.constraints
        if getattr(constraint, "name", None)
    }
    assert "uq_model_tables_one_fact_per_model" not in index_names
    assert "uq_model_tables_model_id_alias" in constraint_names
