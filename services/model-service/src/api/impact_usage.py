"""Semantic-to-physical resolution for Usage & Downstream Assets (Bug-8471/8483).

Pure functions only — no DB session, no request context — so the resolution
contract can be asserted against known answers instead of through a mocked
session. ``impact_scan.py`` owns the routes and the database reads; this module
owns the question "which PHYSICAL columns/tables does this query actually use".

Why this module exists (Bug-8471). The gateway query log stores two different
SQL texts and neither is authoritative on its own:

  ``raw_query``        the SEMANTIC SQL the BI client sent
                       ``SELECT SUM("Revenue") AS m0 FROM "modelx"``
  ``rewritten_query``  the PHYSICAL SQL actually executed
                       ``SELECT SUM("payment_transaction"."transaction_amount")
                         FROM "demo_data"."payment_transaction" ...``

A physical table name is essentially never present in ``raw_query``, so matching
``ModelTable.physical_name`` against it matched nothing and the whole feature
reported zero usage. But ``rewritten_query`` is no better as a sole authority:
whenever the query was accelerated it names the aggregate/pocket target
(``"trgt"."3732ce3df075"``) and contains no model table at all, so it
systematically loses exactly the hottest queries.

The real authority is neither text. It is the binder-produced stable column
reference persisted on the bind ``RouteLog`` (``column_usage_refs``), which
``GET /impact/column-usage`` already consumes. The texts are a fallback for logs
written before that contract existed.

``build_semantic_closure`` closes the remaining hole (Bug-8483): a calculated
measure or a UDA-backed field has no ``source_column_id``, so the binder cannot
emit a physical column for it. The semantic object identity is recorded instead,
and this module expands it to the physical columns it transitively reads.
"""
from __future__ import annotations

from typing import Iterable, Optional

import sqlglot
from sqlglot import exp

from shared.connector_qualify import CONNECTOR_TO_SQLGLOT
from shared.model_dependency.graph import build_graph
from shared.model_dependency.types import ObjectType

# Semantic object types that carry a physical-column closure. Matches the
# ``object_type`` values the query-router writes into ``semantic_object_refs``.
MEASURE = "measure"
DIMENSION = "dimension"
# A user-defined attribute named on its own: the default date dimension of a
# measure that reads an ordinary source column (query-router
# ``logging/query_logger.py``, ``_USER_DEFINED_ATTRIBUTE``).
USER_DEFINED_ATTRIBUTE = "user_defined_attribute"


def _clean(value) -> Optional[str]:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def build_semantic_closure(snapshot) -> dict[tuple[str, str], frozenset[str]]:
    """Find the physical columns read by each recorded semantic object."""
    graph = build_graph(snapshot)
    column_types = frozenset({ObjectType.COLUMN})
    return {
        (key.object_type.value, key.object_id): frozenset(
            column.object_id for column in graph.inputs_of(key, column_types)
            if column.model_id == snapshot.model_id
        )
        for key in graph.nodes
        if key.model_id == snapshot.model_id
        and key.object_type in (ObjectType.MEASURE, ObjectType.DIMENSION, ObjectType.USER_DEFINED_ATTRIBUTE)
    }


def build_semantic_name_index(snapshot) -> dict[str, set[tuple[str, str]]]:
    """Lowercased semantic name -> the objects that answer to it.

    Used only for LEGACY query logs, whose ``raw_query`` names measures and
    dimensions by their SEMANTIC name (``SUM("Revenue")``). A name shared by a
    measure and a dimension yields both; the caller unions their closures rather
    than picking one.
    """
    index: dict[str, set[tuple[str, str]]] = {}
    for object_type, rows in (
        (MEASURE, getattr(snapshot, "measures", ()) or ()),
        (DIMENSION, getattr(snapshot, "dimensions", ()) or ()),
    ):
        for row in rows:
            for candidate in (getattr(row, "name", None), getattr(row, "display_name", None)):
                name = _clean(candidate)
                if not name:
                    continue
                index.setdefault(name.lower(), set()).add((object_type, row.id))
    return index


def source_dialects(connector_types: Iterable[Optional[str]]) -> tuple[Optional[str], ...]:
    """sqlglot read dialects to try for a model's ``rewritten_query`` texts.

    ``rewritten_query`` is written in the SOURCE connector's dialect, so a model
    backed by BigQuery logs ``FROM `large_demo_data`.`payment_transaction```.
    Parsing that with sqlglot's default dialect yields NOTHING — backticks are
    not identifier quotes there — which silently disabled the physical-SQL half
    of the usage scan on every BigQuery model (measured: 313/369 modell logs,
    44/239 inventory, 6/19 onboarding all resolved zero tables).

    The mapping is the shared ``CONNECTOR_TO_SQLGLOT`` table, never a local
    per-connector branch. ``None`` (sqlglot's default) is always included so an
    unknown or missing connector type degrades to today's behaviour instead of
    parsing nothing at all — this must fail OPEN toward more parsing, because
    the failure mode being fixed is a silent empty result.
    """
    dialects: list[Optional[str]] = [None]
    for connector in connector_types:
        mapped = CONNECTOR_TO_SQLGLOT.get((connector or "").lower())
        if mapped and mapped not in dialects:
            dialects.append(mapped)
    return tuple(dialects)


def extract_physical_tables(
    sql: str,
    dialects: Iterable[Optional[str]] = (None,),
) -> set[tuple[Optional[str], str]]:
    """``(schema_lower_or_None, table_lower)`` for every table named in ``sql``.

    Parsed with sqlglot rather than matched with a regex because the physical SQL
    the router emits quotes every identifier — the live rewritten queries read
    ``FROM "demo_data"."payment_transaction"`` on PostgreSQL and
    ``FROM `demo_data`.`payment_transaction`` on BigQuery, neither of which a
    regex for the bare dotted spelling can see.

    Results are UNIONED across ``dialects`` (see :func:`source_dialects`). A
    dialect that cannot read the text contributes nothing rather than vetoing
    the ones that can, and the caller filters every candidate against the
    model's real table names, so a wrong-dialect misparse cannot invent usage.

    CTE names are excluded: a CTE is a query-local alias, not a physical table
    (Bug-8474 shape 1).

    Best-effort: a statement no dialect can parse contributes nothing.
    """
    tables: set[tuple[Optional[str], str]] = set()
    if not sql:
        return tables
    for dialect in dialects or (None,):
        try:
            parsed = sqlglot.parse(
                sql, read=dialect, error_level=sqlglot.ErrorLevel.IGNORE,
            )
        except Exception:
            continue
        for statement in parsed:
            if statement is None:
                continue
            cte_names = _cte_names(statement)
            for table in statement.find_all(exp.Table):
                name = (table.name or "").lower()
                if not name or name in cte_names:
                    continue
                db = (getattr(table, "db", "") or "").lower() or None
                # Bug-8700: BigQuery uses three-part names
                # (``project.dataset.table``). sqlglot exposes the project as
                # ``catalog``. Without preserving it, two different GCP
                # projects with the same dataset/table name would be
                # conflated, and ``tables_agree`` (which checks the
                # schema-qualified ``ModelTable.physical_name``) would fail
                # to match because the model stores
                # ``project.dataset.table`` while the scan produced only
                # ``dataset``.
                catalog = (getattr(table, "catalog", "") or "").lower() or None
                if catalog and db:
                    schema = f"{catalog}.{db}"
                else:
                    schema = db
                tables.add((schema, name))
    return tables


def _cte_names(statement) -> set[str]:
    """Lowercased names of every CTE declared anywhere in ``statement``."""
    names: set[str] = set()
    try:
        ctes = list(statement.find_all(exp.CTE))
    except Exception:
        return names
    for cte in ctes:
        alias = cte.alias_or_name
        if alias:
            names.add(str(alias).lower())
    return names


def split_table(name: Optional[str]) -> tuple[Optional[str], str]:
    """``"demo_data.orders"`` -> ``("demo_data", "orders")``; bare -> ``(None, n)``."""
    text = (name or "").lower()
    if "." in text:
        schema, _, table = text.rpartition(".")
        return (schema or None), table
    return None, text


def tables_agree(model_table: str, query_schema: Optional[str], query_table: str) -> bool:
    """Does a table named in a query refer to this model table?

    ``ModelTable.physical_name`` is stored schema-qualified in real models
    (``demo_data.dim_service_type``) but a query may name the table bare, via an
    alias, or under a DIFFERENT schema. Rules:

      * bare names must always match;
      * when BOTH sides carry a schema, the schemas must match too — otherwise
        ``other_schema.orders`` would be attributed to ``demo_data.orders``
        (Bug-8474 shape 3);
      * when either side is unqualified the bare match stands, because the
        missing schema genuinely does not contradict anything (Bug-8463).

    Bug-10217: qualifiers are compared part by part from the right, so a
    BigQuery model table stored as ``dataset.table`` still matches a query that
    names ``project.dataset.table`` (the missing project does not contradict),
    while an explicit different project or dataset is rejected.
    """
    model_schema, model_bare = split_table(model_table)
    if model_bare != (query_table or "").lower():
        return False
    model_parts = (model_schema or "").split(".") if model_schema else []
    query_parts = (query_schema or "").lower().split(".") if query_schema else []
    for model_part, query_part in zip(reversed(model_parts), reversed(query_parts)):
        if model_part != query_part:
            return False
    return True


def extract_semantic_names(sql: str) -> set[str]:
    """Lowercased FIELD references in a legacy semantic query.

    Legacy logs predate the stable bind reference, so the only record of what a
    query touched is the semantic text itself. Only ``exp.Column`` nodes count —
    deliberately NOT a plain identifier sweep. A sweep also returns output
    aliases, the model name in the FROM, and bare keywords, so a model with a
    measure named ``value`` would be credited usage by
    ``SELECT SUM("Revenue") AS value FROM "modelx"``, which names no such
    measure. That is the same over-attribution class as Bug-8474, and this path
    is load-bearing for the whole legacy corpus, so it must not be re-introduced
    here.

    Best-effort: an unparseable statement (a DAX/MDX raw query, say) contributes
    nothing, exactly as the existing column-usage fallback treats it.
    """
    names: set[str] = set()
    try:
        parsed = sqlglot.parse(sql or "", error_level=sqlglot.ErrorLevel.IGNORE)
    except Exception:
        return names
    for statement in parsed:
        if statement is None:
            continue
        for column in statement.find_all(exp.Column):
            if column.name:
                names.add(column.name.lower())
    return names


# Protocols whose ``raw_query`` is SQL that sqlglot can be trusted to read.
# A DAX/MDX statement is NOT: sqlglot parses
# ``EVALUATE SUMMARIZECOLUMNS("Region", "Total", [Revenue])`` into a column
# named ``evaluate`` and loses every real field, so a model with a field named
# ``evaluate`` would be credited usage by a query that names no such field.
# Both LEGACY text paths — the semantic-name resolution and the physical-token
# scan — must fail CLOSED on a language they cannot read.
#
# An allowlist, not a denylist, because an unrecognised protocol contributes
# nothing rather than inventing usage. The cost is under-reporting a NEW
# SQL-speaking protocol until it is added here, so the set is pinned by a test
# against the protocol values that actually occur
# (``test_sql_protocol_allowlist_covers_every_sql_speaking_protocol``).
# Deliberately excluded: ``discover_members``, whose raw_query is a
# ``DISCOVER_MEMBERS(field)`` metadata-discovery call rather than SQL and
# rather than an analytic read of the column.
SQL_PROTOCOLS: frozenset[str] = frozenset({
    "jdbc", "plugin", "headless", "introspect", "mcp", "preview",
})


def is_sql_protocol(protocol: Optional[str]) -> bool:
    return (protocol or "").strip().lower() in SQL_PROTOCOLS


def resolve_semantic_objects(
    sql: str,
    name_index: dict[str, set[tuple[str, str]]],
) -> set[tuple[str, str]]:
    """Semantic objects a legacy ``raw_query`` names, via ``name_index``."""
    found: set[tuple[str, str]] = set()
    for name in extract_semantic_names(sql):
        for obj in name_index.get(name, ()):  # type: ignore[arg-type]
            found.add(obj)
    return found


_OTHER_TYPE = {MEASURE: DIMENSION, DIMENSION: MEASURE}


def expand_objects(
    objects: Iterable[tuple[str, str]],
    closure: dict[tuple[str, str], frozenset[str]],
) -> list[str]:
    """Physical column ids each semantic object reads, WITH multiplicity.

    One entry per (object, column) pair, not a flattened set: two calculated
    measures that both read ``net_amount`` are two distinct semantic references
    to that column, exactly as two directly bound measures on the same column
    produce two ``column_usage_refs`` entries. Collapsing to a set here would
    make closure-reached references count less than direct ones for the same
    query shape.

    The declared ``object_type`` is tried first, then the other type. The binder
    wraps a dimension referenced inside an aggregate as a synthetic measure (and
    a measure referenced outside one as a synthetic dimension), carrying the
    WRAPPED object's id under the wrapper's type. Object ids are UUIDs, so the
    cross-type retry cannot collide with a different object — it only recovers
    the wrapper case instead of silently reporting no usage.
    """
    columns: list[str] = []
    for object_type, object_id in objects:
        hit = closure.get((object_type, object_id))
        if hit is None:
            hit = closure.get((_OTHER_TYPE.get(object_type, object_type), object_id))
        if hit:
            columns.extend(sorted(hit))
    return columns


def columns_for_objects(
    objects: Iterable[tuple[str, str]],
    closure: dict[tuple[str, str], frozenset[str]],
) -> set[str]:
    """Distinct physical column ids the given semantic objects read.

    Use for TABLE resolution, where multiplicity is meaningless. Use
    :func:`expand_objects` when the caller is counting references.
    """
    return set(expand_objects(objects, closure))
