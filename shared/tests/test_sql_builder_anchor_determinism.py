"""Canonical graph ordering and anchor behavior (Bug-8605/Bug-8601).

The shared graph-order behavior guards remain, alongside the bounded inventory
of active order-sensitive metadata readers. Creation/refresh obtain source SQL
from the governed model compiler; retired physical FROM renderer checks were
removed with that implementation. The owning graph-order suite covers ordering
and anchor choice independently of SQL rendering.
"""
from __future__ import annotations

import io
import uuid
from datetime import datetime, timezone

import pytest


# FIXED ids, because canonical order IS id order -- random uuid4 values would
# make which table anchors vary between test runs.
MODEL_ID = uuid.UUID(int=0xDE1)
T_A = uuid.UUID(int=0xA1)   # dim_customer -- canonically first
T_B = uuid.UUID(int=0xB2)   # dim_region
C_A = uuid.UUID(int=0xC1)
C_B = uuid.UUID(int=0xC2)
J_1 = uuid.UUID(int=0x11)


def test_a_model_with_a_fact_table_is_already_deterministic():
    """The reachable case is ZERO-fact, not multi-fact.

    Pinned so the fix stays scoped correctly: the one-fact-per-model partial
    unique index (migration 0136 and ``ModelTable.__table_args__``) caps fact
    tables at one, so where a fact table exists the anchor choice was stable
    whatever order the rows arrived in — and must remain so.
    """
    from shared.db.models import ModelTable
    from shared.semantic.graph_order import pick_anchor_table

    fact = ModelTable(id=T_B, model_id=MODEL_ID, source_id=uuid.uuid4(),
                      table_type="fact", physical_name="fact_sales",
                      created_at=datetime(2026, 6, 1, tzinfo=timezone.utc))
    dim = ModelTable(id=T_A, model_id=MODEL_ID, source_id=uuid.uuid4(),
                     table_type="dim_detail", physical_name="dim_region",
                     created_at=datetime(2026, 1, 1, tzinfo=timezone.utc))

    # The dim sorts FIRST by id and is also older, so a rule that dropped the
    # fact preference in favour of the ordering alone would pick dim_region.
    assert pick_anchor_table([fact, dim]).physical_name == "fact_sales"
    assert pick_anchor_table([dim, fact]).physical_name == "fact_sales"


def test_zero_fact_models_are_legal():
    """The precondition the fix addresses: a model may have no fact table.

    Phase 3 replaced the retired ``_assert_at_most_one_fact`` DB helper with
    FactGroup ownership. Authoring must still allow zero fact tables; a new
    MINIMUM fact-table rule would make the zero-fact anchor convention
    unreachable and turn the the shared anchor convention into dead
    code — this test fails so that is noticed rather than left forever.
    """
    import os

    # Read the rule as SOURCE rather than importing it: this is the shared tier,
    # which must not depend on a service package.
    repo = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
    path = os.path.join(
        repo, "tessallite/services/model-service/src/api/tables.py"
    )
    source = io.open(path, encoding="utf-8").read()
    assert "_assert_at_most_one_fact" not in source, (
        "the retired one-fact helper returned; FactGroup ownership is the "
        "current contract and authoring must still allow zero fact tables"
    )
    assert "_assert_at_least_one_fact" not in source, (
        "a MINIMUM fact-table rule appeared. If a model can no longer have zero "
        "fact tables, the zero-fact anchor convention is unreachable and the "
        "shared anchor convention should be re-scoped."
    )


#: Every module that reads a model's ``ModelTable``/``Join`` rows on a path
#: where the ORDER is load-bearing — the FROM anchor, the JOIN expansion, the
#: base table a query projects against, or the watermark column an incremental
#: load reads. Enumerated by grepping for the primitive, per the
#: shared-primitive rule; the registry entry named only the first two.
ORDER_SENSITIVE_GRAPH_READERS = [
    "tessallite/services/optimizer/src/lifecycle/creator.py",
    "tessallite/services/query-router/src/rewrite/table_resolution.py",
    "tessallite/services/query-router/src/rewrite/snapshot_graph_resolvers.py",
    "tessallite/services/scheduler/src/jobs/full_refresh.py",
    "tessallite/services/scheduler/src/jobs/incremental_refresh.py",
    # Round-1 review finding 2: the SEVENTH site, and the only one whose
    # verdict is persisted (is_invalid on dimensions/measures).
    "tessallite/shared/semantic/model_validator.py",
]


@pytest.mark.parametrize("rel", ORDER_SENSITIVE_GRAPH_READERS)
def test_no_unordered_model_graph_reads_remain(rel):
    """Every live ModelTable/Join read on an anchor path is canonically ordered.

    Narrow on purpose. This asserts a textual property of six NAMED files the
    fix actually changed — it is a regression guard against re-adding the exact
    pattern that was removed, NOT a coverage tool making a global claim. A
    grep-shaped rule cannot prove ordering for a dynamically built statement,
    and it is blind to any file not on the list above, so extending the list is
    part of touching a new builder. The behavioural guards in this file, in the
    optimizer suite and in the query-router suite are the real evidence; this
    only stops a silent regression.
    """
    import os
    import re

    repo = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
    source = io.open(os.path.join(repo, rel), encoding="utf-8").read()
    # Whole-file, whitespace-tolerant: the pattern is frequently written across
    # several lines, which a line-by-line scan would miss entirely.
    # Round-2 review finding 2 widened this: the eighth site was a
    # ``select(ModelColumn).where(model_table_id.in_(...))`` in a file ALREADY
    # on the list, which the ModelTable/Join-only pattern could not see.
    bad = re.compile(
        r"(?:sa_)?select\(\s*(?:ModelTable|Join)\s*\)\s*\.\s*where\(\s*"
        r"(?:ModelTable|Join)\.model_id"
        r"|(?:sa_)?select\(\s*ModelColumn\s*\)\s*\.\s*where\(\s*"
        r"ModelColumn\.model_table_id",
        re.MULTILINE,
    )
    # A raw ``select(...)`` is fine when it is wrapped in one of the ordering
    # helpers — ``_order_model_tables(select(ModelTable).where(...))`` — which
    # is how a read that also needs ``.execution_options`` is written.
    # Known remaining blind spots, stated rather than implied: a locally
    # aliased ``select``, ``.filter(...)``, ``and_(...)``, relationship loading
    # (``Model.tables``), and any file not on the list above. Round-1 review
    # found a seventh site the file list missed and round-2 found an eighth the
    # entity list missed; treat the list itself as the thing to extend.
    wrappers = ("order_model_tables(", "order_model_joins(",
                "order_model_columns(")
    hits = [
        m.group(0).replace("\n", " ")
        for m in bad.finditer(source)
        if not any(w in source[max(0, m.start() - 80):m.start()] for w in wrappers)
    ]
    assert not hits, (
        f"{rel} reads the model graph without the canonical ordering helper "
        f"(use select_model_tables / select_model_joins, or wrap the statement "
        f"in order_model_tables / order_model_joins): {hits}"
    )


@pytest.mark.parametrize("rel", ORDER_SENSITIVE_GRAPH_READERS)
def test_order_sensitive_readers_exist(rel):
    """A rename must fail loudly instead of silently shrinking the guard."""
    import os

    repo = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
    assert os.path.exists(os.path.join(repo, rel)), (
        f"{rel} is listed as an order-sensitive model-graph reader but does not "
        "exist; the guard above is scanning nothing for it"
    )
