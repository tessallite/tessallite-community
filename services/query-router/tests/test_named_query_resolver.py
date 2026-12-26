"""Unit tests for Named Query resolution (``src/routing/named_query_resolver.py``).

Covers, all deterministic and DB-free:
  - Reference-shape recognition: the exact ``SELECT * FROM @name`` shape is
    accepted; every decoration is not (invariant 5).
  - FROM-position detection for the specific unsupported-shape error.
  - Definition extraction from snapshots (case-insensitive keys, duplicate
    fail-closed, artifact pointer pass-through).
  - Projection security proof (pocket §5.1 consumed): row-preserving shape
    legs, manifest liveness binding, case-sensitive column coverage,
    user_mapping refusal, empty security columns refusal.
"""
from __future__ import annotations

import pytest

from src.ir.logical_query import DeployedSnapshotUnavailableError

from shared.security.predicate_compiler import CompiledPredicate

from src.routing.named_query_resolver import (
    NamedQueryDefinition,
    _extract_named_queries_from_snapshot,
    named_query_reference,
    projection_security_proof_holds,
    sql_references_named_query_position,
)


# ---------------------------------------------------------------------------
# Shape recognition
# ---------------------------------------------------------------------------

EXACT_SHAPES = [
    "SELECT * FROM @branch_3279863",
    "select * from @branch_3279863",
    "SELECT * FROM @branch_3279863;",
    "  SELECT * FROM @branch_3279863  ",
    "SELECT * FROM @x_1",
    "SELECT * FROM @camelCase",
]


@pytest.mark.parametrize(
    ("sql", "expected"),
    [
        ("SELECT * FROM @branch_3279863", "@branch_3279863"),
        ("select * from @branch_3279863", "@branch_3279863"),
        ("SELECT * FROM @branch_3279863;", "@branch_3279863"),
        ("  SELECT * FROM @branch_3279863  ", "@branch_3279863"),
        ("SELECT * FROM @x_1", "@x_1"),
        ("SELECT * FROM @camelCase", "@camelCase"),
    ],
)
def test_exact_reference_shape_recognised(sql: str, expected: str) -> None:
    ref = named_query_reference(sql)
    assert ref is not None and ref.name == expected
    assert ref.limit is None and ref.offset is None


@pytest.mark.parametrize(
    "sql",
    [
        # Projection subset
        "SELECT branch_id FROM @branch_3279863",
        "SELECT t.* FROM @branch_3279863 t",
        # WHERE against the reference
        "SELECT * FROM @branch_3279863 WHERE x = 1",
        # Joins / nested / set ops
        "SELECT * FROM @a JOIN model ON 1 = 1",
        "SELECT * FROM (SELECT * FROM @a) t",
        "SELECT * FROM @a, @b",
        "SELECT * FROM @a UNION SELECT * FROM @b",
        # Decoration of the projection
        "SELECT DISTINCT * FROM @a",
        # ORDER BY stays rejected even though LIMIT/OFFSET are now accepted
        # (Bug-9398): honouring it would require the materialised and live legs
        # to sort identically, and ignoring it would silently reorder the user's
        # result. An explicit refusal is the only non-lying option.
        "SELECT * FROM @a ORDER BY 1",
        "SELECT * FROM @a ORDER BY 1 LIMIT 2",
        # A real table / literal, not a reference at all
        "SELECT * FROM modely",
        "SELECT * FROM '@not_a_ref'",
        "SELECT * FROM modely WHERE x = '@a'",
        # Multi-statement
        "SELECT * FROM @a; SELECT 1",
        # Tail shapes this v1 cannot honour, so it refuses rather than
        # accepting-and-ignoring (which would return the wrong row count).
        "SELECT * FROM @a LIMIT ALL",
        "SELECT * FROM @a LIMIT 2, 3",          # MySQL two-argument form
        "SELECT * FROM @a LIMIT -1",
        "SELECT * FROM @a LIMIT 1e2",           # not an integer row count
        "SELECT * FROM @a LIMIT 2 LIMIT 3",     # repeated clause
        "SELECT * FROM @a FETCH FIRST 2 ROWS ONLY",
        "SELECT * FROM @a OFFSET 3 ROWS",
        "SELECT * FROM @a LIMIT",               # no count
    ],
)
def test_decorated_shapes_are_not_exact(sql: str) -> None:
    assert named_query_reference(sql) is None


# ---------------------------------------------------------------------------
# Bug-9398 — the shapes BI clients actually send
# ---------------------------------------------------------------------------
#
# A JDBC IDE (DBeaver, Excel "view data") appends a LIMIT to every browse and
# quotes identifiers by default. v1 accepted neither, so the first thing a user
# did with a working Named Query returned NQ_UNSUPPORTED_SHAPE and the object
# looked broken. Recognition is widened in exactly those two directions; every
# other decoration stays rejected (above).


@pytest.mark.parametrize(
    ("sql", "name", "limit", "offset"),
    [
        ("SELECT * FROM @nq LIMIT 2", "@nq", 2, None),
        ("select * from @nq limit 2", "@nq", 2, None),
        ("SELECT * FROM @nq LIMIT 2;", "@nq", 2, None),
        ("SELECT * FROM @nq OFFSET 3", "@nq", None, 3),
        ("SELECT * FROM @nq LIMIT 2 OFFSET 3", "@nq", 2, 3),
        # Either order — Postgres accepts both spellings.
        ("SELECT * FROM @nq OFFSET 3 LIMIT 2", "@nq", 2, 3),
        ("SELECT * FROM @nq LIMIT 0", "@nq", 0, None),
        # Quoted spellings.
        ('SELECT * FROM @"nq"', "@nq", None, None),
        ('SELECT * FROM "@nq"', "@nq", None, None),
        ('SELECT * FROM @"nq" LIMIT 2', "@nq", 2, None),
        ('SELECT * FROM "@nq" LIMIT 2 OFFSET 1', "@nq", 2, 1),
        # A quoted name keeps its authored case and inner spacing.
        ('SELECT * FROM "@Top 5 Branches"', "@Top 5 Branches", None, None),
    ],
)
def test_bug_9398_bi_client_shapes_are_accepted_with_their_window(
    sql: str, name: str, limit, offset,
) -> None:
    ref = named_query_reference(sql)
    assert ref is not None, f"BI-client shape rejected: {sql!r}"
    assert ref.name == name
    assert ref.limit == limit
    assert ref.offset == offset


def test_bug_9398_a_refused_tail_yields_no_window_rather_than_a_partial_one() -> None:
    """A tail this v1 cannot honour must produce None, never a reference with
    the window silently dropped — that would return every row for a query that
    asked for two."""
    assert named_query_reference("SELECT * FROM @nq LIMIT ALL") is None
    assert named_query_reference("SELECT * FROM @nq LIMIT 2, 3") is None
    assert named_query_reference("SELECT * FROM @nq ORDER BY 1 LIMIT 2") is None


def test_from_position_detection_for_unsupported_shapes() -> None:
    """Decorated references still yield the FROM-position name so the
    interceptor can raise NQ_UNSUPPORTED_SHAPE instead of a generic error."""
    assert sql_references_named_query_position("SELECT branch_id FROM @nq") == "@nq"
    assert sql_references_named_query_position("SELECT * FROM @nq WHERE x = 1") == "@nq"
    assert (
        sql_references_named_query_position("SELECT * FROM @a JOIN t2 ON 1=1") == "@a"
    )
    assert sql_references_named_query_position("SELECT * FROM modely") is None
    assert sql_references_named_query_position("SELECT * FROM '@not'") is None


def test_bug_9398_from_position_detection_covers_the_quoted_spellings() -> None:
    """A DECORATED reference that also quotes its name must still reach the
    Named Query error surface. Before Bug-9398 a quoted name produced no
    PARAMETER token at all, so the scan missed it entirely and the query died
    later with a generic bind error naming a table nobody created."""
    assert (
        sql_references_named_query_position('SELECT branch_id FROM @"nq"') == "@nq"
    )
    assert (
        sql_references_named_query_position('SELECT * FROM "@nq" WHERE x = 1')
        == "@nq"
    )
    assert (
        sql_references_named_query_position('SELECT * FROM @"nq" ORDER BY 1') == "@nq"
    )
    # A quoted identifier that is NOT @-prefixed is an ordinary table.
    assert sql_references_named_query_position('SELECT * FROM "modely"') is None
    # A bare "@" with nothing after it names nothing.
    assert sql_references_named_query_position('SELECT * FROM "@"') is None


@pytest.mark.parametrize("dialect", ["bigquery", "spark"])
def test_references_are_read_in_the_request_dialect(dialect: str) -> None:
    """Bug-14078, Bug-17681: the outer statement's own quoted-identifier spelling names the
    Named Query; a double-quoted ``"@nq"`` is a string literal there, not a
    reference."""
    exact = named_query_reference("SELECT * FROM @`nq` LIMIT 2", dialect)
    assert exact is not None and (exact.name, exact.limit) == ("@nq", 2)
    assert named_query_reference("SELECT * FROM `@nq`", dialect).name == "@nq"
    assert sql_references_named_query_position("SELECT branch_id FROM @`nq`", dialect) == "@nq"
    assert sql_references_named_query_position("SELECT * FROM `@nq` WHERE x = 1", dialect) == "@nq"
    assert sql_references_named_query_position('SELECT * FROM "@nq"', dialect) is None
    assert sql_references_named_query_position("SELECT * FROM `modely`", dialect) is None
    assert sql_references_named_query_position("SELECT * FROM modely WHERE note = '@nq'", dialect) is None


# ---------------------------------------------------------------------------
# Snapshot definition extraction
# ---------------------------------------------------------------------------

def _snapshot_row(name: str, **overrides) -> dict:
    row = {
        "id": "00000000-0000-0000-0000-000000000001",
        "name": name,
        "definition_sql": "SELECT * FROM modely WHERE branch_id = '1'",
        "output_columns": [{"name": "*", "type": "string"}],
        "shape": "projection",
        "row_cap": None,
        "column_cap": None,
        "artifact": None,
    }
    row.update(overrides)
    return row


def test_extract_definitions_case_insensitive_keys() -> None:
    definitions = _extract_named_queries_from_snapshot(
        {"named_queries": [_snapshot_row("TopCities")]}
    )
    assert "@topcities" in definitions
    assert definitions["@topcities"].name == "TopCities"
    assert definitions["@topcities"].shape == "projection"


def test_extract_duplicate_lowercase_keys_fails_closed() -> None:
    with pytest.raises(DeployedSnapshotUnavailableError) as excinfo:
        _extract_named_queries_from_snapshot(
            {"named_queries": [_snapshot_row("X"), _snapshot_row("x")]}
        )
    assert "duplicate" in str(excinfo.value)


# ---------------------------------------------------------------------------
# Projection security proof (pocket §5.1 consumed, never authored)
# ---------------------------------------------------------------------------

def _manifest(
    columns: list[dict] | None = None,
    *,
    build_refresh_run_id: str = "run-1",
    manifest_version: int = 2,
) -> dict:
    return {
        "columns": columns
        if columns is not None
        else [{"logical_name": "branch_id", "physical_column": "branch_id"}],
        "build_refresh_run_id": build_refresh_run_id,
        "manifest_version": manifest_version,
    }


def _projection_has_security_columns(manifest, security_columns, active_refresh_run_id):
    return projection_security_proof_holds(
        definition_sql="SELECT * FROM modely",
        manifest=manifest,
        active_refresh_run_id=active_refresh_run_id,
        compiled=CompiledPredicate(sql_expression="TRUE", active_rule_ids=("rule",), security_dimension_columns=tuple(security_columns)),
    )


def test_manifest_column_coverage_exact_case() -> None:
    manifest = _manifest(columns=[{"logical_name": "branch_id"}])
    assert _projection_has_security_columns(manifest, ["branch_id"], "run-1")
    # Case-sensitive: a case-only mismatch fails closed.
    assert not _projection_has_security_columns(manifest, ["Branch_ID"], "run-1")


def test_manifest_requires_liveness_binding() -> None:
    manifest = _manifest()
    # Pointer must be present AND match the manifest's own run id.
    assert not _projection_has_security_columns(manifest, ["branch_id"], None)
    assert not _projection_has_security_columns(manifest, ["branch_id"], "run-OTHER")
    assert _projection_has_security_columns(manifest, ["branch_id"], "run-1")


def test_manifest_missing_or_empty_fails_closed() -> None:
    assert not _projection_has_security_columns(None, ["branch_id"], "run-1")
    assert not _projection_has_security_columns({}, ["branch_id"], "run-1")
    assert not _projection_has_security_columns(
        _manifest(columns=[]), ["branch_id"], "run-1"
    )


@pytest.mark.parametrize("columns", [
    [{"logical_name": "alias", "physical_column": "branch_id"}],
    [{"logical_name": "branch_id"}, "malformed descriptor"],
])
def test_manifest_requires_the_actual_exposed_name_and_valid_descriptors(columns) -> None:
    assert not _projection_has_security_columns(_manifest(columns=columns), ["branch_id"], "run-1")


def test_projection_proof_holds_for_row_preserving_definition() -> None:
    assert projection_security_proof_holds(
        definition_sql="SELECT * FROM modely WHERE branch_id = 'x'",
        manifest=_manifest(),
        active_refresh_run_id="run-1",
        compiled=CompiledPredicate(sql_expression="TRUE", active_rule_ids=("rule",), security_dimension_columns=("branch_id",)),
    )


@pytest.mark.parametrize(
    "definition_sql",
    [
        "SELECT * FROM modely WHERE branch_id = 'x' LIMIT 10",  # limit breaks filter-then-limit parity
        "SELECT * FROM modely WHERE branch_id = 'x' OFFSET 5",
        "SELECT DISTINCT * FROM modely",
        "SELECT * FROM modely GROUP BY branch_id",
        "SELECT * FROM a JOIN b ON a.id = b.id",
        "SELECT * FROM (SELECT * FROM modely) t",
        "SELECT branch_id, name FROM modely",  # explicit list, not SELECT *
        "WITH c AS (SELECT * FROM modely) SELECT * FROM c",
        "SELECT * FROM modely AS m",
    ],
)
def test_projection_proof_requires_row_preserving_shape(definition_sql: str) -> None:
    assert not projection_security_proof_holds(
        definition_sql=definition_sql,
        manifest=_manifest(),
        active_refresh_run_id="run-1",
        compiled=CompiledPredicate(sql_expression="TRUE", active_rule_ids=("rule",), security_dimension_columns=("branch_id",)),
    )


def test_projection_proof_refuses_user_mapping() -> None:
    assert not projection_security_proof_holds(
        definition_sql="SELECT * FROM modely WHERE branch_id = 'x'",
        manifest=_manifest(),
        active_refresh_run_id="run-1",
        compiled=CompiledPredicate(
            sql_expression="TRUE", active_rule_ids=("rule",), security_dimension_columns=("branch_id",), mapping_source_ids=("source",),
        ),
    )


def test_projection_proof_refuses_empty_security_columns() -> None:
    assert not projection_security_proof_holds(
        definition_sql="SELECT * FROM modely WHERE branch_id = 'x'",
        manifest=_manifest(),
        active_refresh_run_id="run-1",
        compiled=CompiledPredicate(sql_expression="TRUE", active_rule_ids=()),
    )


@pytest.mark.parametrize(("output", "semantic"), [
    ("other_col", "branch_id"),
    ("branch_id", "branch_alias"),
])
def test_projection_proof_requires_a_proven_security_column_identity(output, semantic) -> None:
    assert not projection_security_proof_holds(
        definition_sql="SELECT * FROM modely WHERE branch_id = 'x'",
        manifest=_manifest(columns=[{"logical_name": output}]),
        active_refresh_run_id="run-1",
        compiled=CompiledPredicate(
            sql_expression='"leads"."branch_id" = \'x\'', active_rule_ids=("rule",),
            security_dimension_columns=("branch_id",),
            security_dimension_bindings=((semantic, "branch_id", "leads"),),
        ),
    )


def test_named_query_definition_frozen_dataclass() -> None:
    d = NamedQueryDefinition(
        id="1", name="n", definition_sql="SELECT 1",
        output_columns=[{"name": "a", "type": "number"}],
    )
    assert d.output_columns == ({"name": "a", "type": "number"},)


