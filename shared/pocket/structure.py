"""Shared pocket model-subset structural grammar (F-005-03).

A pocket caches rows of one model: ``SELECT * FROM <model>
[WHERE <simple predicates>]``. The query-router's pocket matcher trusts that
every persisted pocket holds exactly such a slice — it routes a query onto a
pocket by fingerprint + predicate-subset containment, never re-checking the
pocket's own SQL shape. If a writer persists a pocket whose defining SQL is an
aggregate (``GROUP BY``), a projection (not ``SELECT *``), a multi-table join,
or complex SQL, the cached table holds rows of a different shape than the
matcher assumes and re-issued queries are rewritten onto columns that do not
exist (502s) or served shape-wrong rows.

The structural grammar was historically enforced in ONE consumer — the
model-service create/validate API (``_check_pocket_structure``). The optimizer
auto-create path and the scheduled-refresh path went through
``shared.pocket.refresh`` which checked only ``ok`` / ``has_unresolvable_where``
/ ``has_complex_sql``, not the full subset grammar. This module is the single
source of truth for the grammar so EVERY writer enforces the same invariant at
the shared chokepoint (``refresh_pocket_definition``) and the model-service API
delegates here instead of carrying a parallel copy.

The check is field-level only — it reads flags the query-router ``/validate``
endpoint already computed (``select_star``, ``from_tables``, ``grain``, ``filters``,
``has_complex_sql``, ``has_unresolvable_where``, ``limit``, ``offset``,
``has_distinct``). No SQL parsing happens here and
no database-type branching is performed; this module never re-implements the
parser.
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class PocketStructureViolation:
    """One structural-grammar violation, with a stable machine code."""

    code: str
    message: str
    suggestion: str


def collect_pocket_structure_violations(
    validation: dict,
    model_slug: str = "",
) -> list[PocketStructureViolation]:
    """Return the model-subset grammar violations for a ``/validate`` response.

    ``validation`` is the query-router ``/validate`` response dict. An empty
    list means the SQL is a valid pocket subset. ``model_slug`` (optional)
    tightens the FROM check to the model's published slug / technical view.
    """
    violations: list[PocketStructureViolation] = []
    slug = (model_slug or "").lower()
    allowed_slugs = {slug, f"{slug}_technical"} if slug else set()

    if not validation.get("select_star"):
        violations.append(PocketStructureViolation(
            code="SELECT_MUST_BE_STAR",
            message="Pocket SELECT must be `*` (v1 limitation).",
            suggestion=(
                f"Replace the projection with `SELECT * FROM {slug or 'model'} …`."
            ),
        ))

    from_tables = validation.get("from_tables") or []
    if len(from_tables) != 1:
        violations.append(PocketStructureViolation(
            code="MULTIPLE_FROM_TABLES",
            message="Pocket SQL must reference exactly one table in FROM.",
            suggestion=(
                f"Use a single `FROM {slug or 'model'}`; joins live in the model."
            ),
        ))
    elif allowed_slugs and from_tables[0].lower() not in allowed_slugs:
        violations.append(PocketStructureViolation(
            code="FROM_NOT_MODEL",
            message=f"Pocket FROM `{from_tables[0]}` is not the model.",
            suggestion=f"Replace `{from_tables[0]}` with `{slug}`.",
        ))

    if validation.get("has_complex_sql"):
        violations.append(PocketStructureViolation(
            code="COMPLEX_SQL_NOT_ALLOWED",
            message="CTEs, subqueries, and window functions are not allowed.",
            suggestion=(
                f"Express the slice as `SELECT * FROM {slug or 'model'} WHERE …`."
            ),
        ))

    # F-005-01 (fail closed): predicate extraction could not fully describe the
    # WHERE clause, so the persisted PocketPredicate rows would under-describe
    # the cached slice and the matcher would serve incomplete results.
    if validation.get("has_unresolvable_where"):
        violations.append(PocketStructureViolation(
            code="UNRESOLVABLE_WHERE",
            message=(
                "The WHERE clause contains predicates the engine cannot fully "
                "extract, so the cached rows cannot be described exactly. A "
                "pocket like this would serve incomplete results."
            ),
            suggestion=(
                "Rewrite the WHERE clause using simple column comparisons "
                "(=, IN, NOT IN, <, >, BETWEEN) on model columns; remove "
                "expressions, functions, or subquery IN lists the engine "
                "cannot resolve."
            ),
        ))

    if validation.get("grain"):
        violations.append(PocketStructureViolation(
            code="GROUP_BY_NOT_ALLOWED",
            message="GROUP BY is not allowed.",
            suggestion="Aggregations belong to AggregateTables, not pockets.",
        ))

    # Bug-6995/Bug-11675: the parser's LIMIT clause value, never words in the
    # SQL text. A row-limited pocket would cache an incomplete subset that the
    # matcher treats as complete, so every writer refuses it here.
    if validation.get("limit") is not None:
        violations.append(PocketStructureViolation(
            code="LIMIT_NOT_ALLOWED",
            message=(
                "Pocket SQL must not contain a LIMIT clause. A pocket "
                "materialises a full subset; LIMIT would produce an "
                "incomplete cache that the matcher incorrectly treats "
                "as complete."
            ),
            suggestion="Remove the LIMIT clause; narrow the slice with WHERE.",
        ))

    # Bug-11749: OFFSET skips rows and DISTINCT drops genuinely repeated rows,
    # so either would cache a population the matcher serves as the complete
    # subset (constitution 1.18: a pocket never changes the answer).
    if validation.get("offset") is not None:
        violations.append(PocketStructureViolation(
            code="OFFSET_NOT_ALLOWED",
            message=(
                "Pocket SQL must not contain an OFFSET clause. A pocket "
                "materialises a full subset; OFFSET would skip rows the "
                "matcher assumes are cached."
            ),
            suggestion="Remove the OFFSET clause; narrow the slice with WHERE.",
        ))

    if validation.get("has_distinct"):
        violations.append(PocketStructureViolation(
            code="DISTINCT_NOT_ALLOWED",
            message=(
                "Pocket SQL must not use SELECT DISTINCT. A pocket caches "
                "every model row in the slice; DISTINCT would drop repeated "
                "rows and change counts and totals served from it."
            ),
            suggestion=f"Use `SELECT * FROM {slug or 'model'} WHERE …`.",
        ))

    return violations


# Materialization target/transfer support; independent of lifecycle state.
POCKET_TARGET_CONNECTORS = frozenset({"postgresql", "redshift", "bigquery"})
_POCKET_CROSS_DB_CONNECTORS = frozenset({"postgresql", "redshift"})


def unsupported_pocket_combo_reason(
    source_connector: str,
    target_connector: str,
    cross_db: bool,
) -> str | None:
    """Return a human-readable reason when this source/target connector pair
    cannot be materialised, or ``None`` when it is supported.

    Bug-5475: fail fast (so the caller marks the run ``failed`` with a surfaced
    message) instead of attempting a path that hangs indefinitely.

    Supported:
      - same-connection (``cross_db`` False): postgresql, redshift, bigquery.
      - cross-database: PostgreSQL/Redshift family transfers, plus BigQuery
        sources streamed into a PostgreSQL target. Other combinations refuse.
    """
    if target_connector not in POCKET_TARGET_CONNECTORS:
        return (
            f"Pocket tables require a PostgreSQL, Redshift, or BigQuery target "
            f"for materialisation; the selected target uses "
            f"{target_connector!r}, which is not supported."
        )
    if not cross_db:
        if source_connector == target_connector:
            return None
        return (
            f"Same-database materialisation requires matching source and target connectors "
            f"(source={source_connector!r}, target={target_connector!r})."
        )
    supported_transfer = (
        source_connector in _POCKET_CROSS_DB_CONNECTORS
        and target_connector in _POCKET_CROSS_DB_CONNECTORS
    ) or (source_connector == "bigquery" and target_connector == "postgresql")
    if not supported_transfer:
        return (
            f"Cross-connector pocket materialisation is not supported "
            f"(source={source_connector!r}, target={target_connector!r}). "
            f"Materialise the pocket to a target on the same source engine — "
            f"for a BigQuery source, use its BigQuery connection or a PostgreSQL target."
        )
    return None
