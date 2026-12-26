"""Bug-7623 (per-version fidelity — "correct restore from now on") — the
serialiser must now INCLUDE each model version's own ``snapshot_json`` in the
export, so a NEW-format (PROJECT_BUNDLE_VERSION 2+) bundle can restore version N
to version N's real shape.

This reverses the earlier trim, which excluded ``snapshot_json`` from exported
versions on the grounds that the importer discarded it anyway. The importer now
rebinds the portable fields and persists the real per-version snapshot, so the
payload IS usable and correctness for a restore feature outweighs the size cost.

This is a source-level contract test: the ``include_versions`` branch of
``snapshot_model`` builds the rows with ``_version_rows``, which must carry
every column of a version, ``snapshot_json`` included. ``_version_rows`` reads
the snapshots as text and decodes them off the event loop (Bug-11097); that
the exported rows equal the full rows is asserted against real PostgreSQL in
model-service ``tests/integration/test_bug11090_version_list_reads_no_snapshot_db.py``.
"""
from __future__ import annotations

import ast
import inspect


def _calls_in_include_versions_branch() -> set[str]:
    """Names of the functions called inside the ``if include_versions:``
    branch of ``snapshot_model``."""
    src = inspect.getsource(__import__(
        "shared.model_snapshot.serialiser", fromlist=["snapshot_model"]
    ).snapshot_model)
    names: set[str] = set()
    for node in ast.walk(ast.parse(src)):
        if (
            isinstance(node, ast.If)
            and isinstance(node.test, ast.Name)
            and node.test.id == "include_versions"
        ):
            for sub in ast.walk(node):
                if isinstance(sub, ast.Call):
                    func = sub.func
                    name = (
                        func.id if isinstance(func, ast.Name)
                        else func.attr if isinstance(func, ast.Attribute)
                        else None
                    )
                    if name:
                        names.add(name)
    return names


def test_serialiser_includes_snapshot_json_in_model_versions_bug7623():
    """The exported versions must carry ``snapshot_json`` — the real
    per-version shape has to travel so a restore can reproduce it."""
    from shared.model_snapshot import serialiser

    assert "_version_rows" in _calls_in_include_versions_branch(), (
        "expected the include_versions branch of snapshot_model to build the "
        "version rows with _version_rows"
    )
    src = inspect.getsource(serialiser._version_rows)
    assert "exclude" not in src, (
        "snapshot_model must NOT exclude any column, in particular "
        "'snapshot_json', from exported model versions (Bug-7623): a "
        "NEW-format bundle carries each version's own snapshot so a restore "
        "can reproduce version N's real shape."
    )
    assert '"snapshot_json"' in src and "json.loads" in src
