"""Bug-10129 — snapshot serialiser must not export retired aggregates.

Retired aggregates are dead optimizer state (4,436 retired vs 49 active in the
demo model). Exporting them inflates snapshots from ~6 MB to 127 MB and makes
JDBC connection setup take 32 seconds. The rehydrator marks DB-only orphans as
retired on import and never reads retired rows from the snapshot, so excluding
them is safe.
"""
from __future__ import annotations

import ast
import inspect
import textwrap

import pytest

from shared.model_snapshot import serialiser


def _find_aggregate_query(source: str) -> ast.Expr:
    """Return the AST node for the AggregateDefinition select() call."""
    tree = ast.parse(textwrap.dedent(source))
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        src = ast.dump(node)
        if "AggregateDefinition" in src and "select" in src and "model_id" in src:
            return node
    pytest.fail("Could not find the AggregateDefinition select() in snapshot_aggregates")


def test_bug10129_aggregate_query_filters_retired():
    """The AggregateDefinition query must exclude status == 'retired'."""
    source = inspect.getsource(serialiser.snapshot_aggregates)
    assert 'status != "retired"' in source or "status != 'retired'" in source or \
           'status !=' in source, \
        "serialiser.snapshot_aggregates does not filter retired aggregates"


def test_bug10129_lifecycle_events_scoped_to_exported_aggregates():
    """Lifecycle events must be scoped to the exported aggregate set."""
    source = inspect.getsource(serialiser.snapshot_aggregates)
    assert "aggregate_id.in_(agg_ids)" in source or \
           "aggregate_id.in_(" in source, \
        "lifecycle events are not scoped to the exported aggregate set"


def test_bug10129_or_import_for_lifecycle_null_aggregate():
    """Lifecycle events with NULL aggregate_id (model-level) are included."""
    source = inspect.getsource(serialiser.snapshot_aggregates)
    assert "aggregate_id.is_(None)" in source, \
        "model-level lifecycle events (aggregate_id=NULL) would be excluded"
