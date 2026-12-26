"""Connector-neutral materialisation plan and SQLGlot renderer.

Bug-7076: optimizer creation and scheduler refresh used parallel caller-level
BigQuery/PostgreSQL/Spark SQL programs. This module is the shared lifecycle
boundary: producers supply one PostgreSQL-canonical plan; connector capability
data selects replacement semantics; SQLGlot renders every executable statement.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import logging
from typing import TYPE_CHECKING, Any, Callable, Iterable

import sqlglot
from sqlglot import exp
from sqlglot.errors import ErrorLevel

from shared.aggregate_type_mapping import fit_exact_decimal, map_column_type
from shared.connector_qualify import CONNECTOR_TO_SQLGLOT_DIALECT
from shared.schemas.connection_type import normalize_connection_type
from shared.sqlglot_compat import parse_single_statement

if TYPE_CHECKING:
    from shared.source_snapshot import SourceMoment

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class ConnectorMaterializationCapabilities:
    """What one database can do for a materialisation build.

    The single home of per-database facts in the build path: callers ask
    ``supports(name, feature)`` and never compare connection types themselves.
    """

    sqlglot_dialect: str
    supports_create_or_replace: bool = False
    #: the live numeric(p,s) scale probe is valid (Bug-5454)
    numeric_scale_probe: bool = False
    #: PERCENTILE_CONT exactness: "any_target" (exact however it is materialised),
    #: "same_engine" (exact only when materialised back into this engine), "none"
    exact_percentiles: str = "none"
    #: build-then-swap refresh of a same-database aggregate (Bug-8768)
    atomic_swap: bool = False
    #: watermark DELETE + INSERT incremental refresh (F-012-12)
    incremental_delete_insert: bool = False
    #: Supports general ALTER COLUMN TYPE with an explicit conversion expression.
    staging_type_widening: bool = False
    #: native read of a table as of a past moment, used to prove the moment a
    #: build reflects (shared/source_snapshot.py): "version" renders
    #: ``FOR SYSTEM_TIME AS OF`` / ``TIMESTAMP AS OF``, "at" renders
    #: ``AT (TIMESTAMP => ...)``; empty when the database has none
    historical_read_clause: str = ""
    #: The database accepts that read on a view and returns the view's current
    #: rows, so only the catalogue can tell that the moment is not proven.
    historical_view_reads_current: bool = False
    #: The database refuses that read at a moment after the table's last commit,
    #: so each table is read as of its own last commit at the proven moment.
    historical_read_at_commit: bool = False


_CAPABILITIES: dict[str, ConnectorMaterializationCapabilities] = {
    "postgresql": ConnectorMaterializationCapabilities(
        CONNECTOR_TO_SQLGLOT_DIALECT["postgresql"], numeric_scale_probe=True, exact_percentiles="any_target",
        atomic_swap=True, incremental_delete_insert=True, staging_type_widening=True,
    ),
    "redshift": ConnectorMaterializationCapabilities(
        CONNECTOR_TO_SQLGLOT_DIALECT["redshift"], numeric_scale_probe=True, exact_percentiles="any_target",
        atomic_swap=True, incremental_delete_insert=True,
    ),
    "snowflake": ConnectorMaterializationCapabilities(
        CONNECTOR_TO_SQLGLOT_DIALECT["snowflake"], incremental_delete_insert=True,
        historical_read_clause="at",
    ),
    "sqlserver": ConnectorMaterializationCapabilities(CONNECTOR_TO_SQLGLOT_DIALECT["sqlserver"]),
    "bigquery": ConnectorMaterializationCapabilities(
        CONNECTOR_TO_SQLGLOT_DIALECT["bigquery"], supports_create_or_replace=True,
        historical_read_clause="version", historical_view_reads_current=True,
    ),
    # Delta tables accept DELETE, but the incremental refresh writes its
    # DELETE in canonical PostgreSQL after quoting names for the target, so
    # Databricks falls back to a full refresh, as SQL Server does (review D-1).
    # Listed before hadoop_spark so the shared "spark" dialect name keeps
    # Spark's set.
    "databricks": ConnectorMaterializationCapabilities(
        CONNECTOR_TO_SQLGLOT_DIALECT["databricks"], exact_percentiles="same_engine",
        historical_read_clause="version", historical_read_at_commit=True,
    ),
    "hadoop_spark": ConnectorMaterializationCapabilities(
        CONNECTOR_TO_SQLGLOT_DIALECT["hadoop_spark"], exact_percentiles="same_engine",
    ),
}
#: The same entries under their SQL dialect names (callers hold either).
_BY_NAME: dict[str, ConnectorMaterializationCapabilities] = {
    **{c.sqlglot_dialect: c for c in _CAPABILITIES.values()},
    **_CAPABILITIES,
}


def capabilities_of(name: str | None) -> ConnectorMaterializationCapabilities | None:
    """The capabilities for a connector or dialect name, or ``None`` when unknown."""
    if not name:
        return None
    key = str(name).lower()
    return _BY_NAME.get(key) or _BY_NAME.get(normalize_connection_type(key))


def supports(name: str | None, feature: str) -> bool:
    """Whether the named database has a boolean ``feature``; unknown → False."""
    capabilities = capabilities_of(name)
    return bool(capabilities is not None and getattr(capabilities, feature))


#: Every build statement is written in this dialect and translated once, when sent.
CANONICAL_DIALECT = "postgres"


def translate_canonical(sql: str, name: str | None, *, source_schema: dict | None = None) -> str:
    """Translate for a known connector/dialect; refuse unknown capabilities."""
    capabilities = capabilities_of(name)
    if capabilities is None:
        raise ValueError(f"Unsupported materialisation connector: {name!r}")
    if capabilities.sqlglot_dialect == CANONICAL_DIALECT:
        return sql
    return _render_canonical(sql, capabilities.sqlglot_dialect, source_schema=source_schema)


def translate_canonical_at(sql: str, name: str | None, moment: SourceMoment) -> str | None:
    """Render a canonical statement whose every read is pinned to *moment*.

    ``None`` when the database cannot read each table of it at that moment.
    """
    capabilities = capabilities_of(name)
    if capabilities is None:
        return None
    rendered, pinned_at = _render_canonical_with_historical_read(
        sql, capabilities.sqlglot_dialect,
        clause_kind=capabilities.historical_read_clause, historical_read_as_of=moment,
    )
    return rendered if pinned_at is not None else None


def translates_canonical_sql(name: str | None) -> bool:
    """Whether canonical build SQL is rewritten for this database (unknown: True).

    A rewritten build carries the target's function semantics, which a stored
    table records as its function-semantics baseline before it may be patched
    incrementally.
    """
    capabilities = capabilities_of(name)
    return capabilities is None or capabilities.sqlglot_dialect != CANONICAL_DIALECT


def exact_percentiles(name: str | None) -> str:
    capabilities = capabilities_of(name)
    return capabilities.exact_percentiles if capabilities is not None else "none"


@dataclass(frozen=True, slots=True)
class MaterializationPlan:
    """One canonical lifecycle program, independent of connector syntax."""

    drop_sql: str | None
    create_sql: str
    select_sql: str | None = None
    column_defs: tuple[tuple[str, str], ...] = ()
    allow_create_or_replace: bool = True
    historical_read_as_of: SourceMoment | None = None


@dataclass(frozen=True, slots=True)
class RenderedMaterializationPlan:
    statements: tuple[str, ...]
    select_sql: str | None
    column_defs: tuple[tuple[str, str], ...]
    destructive: bool
    proven_as_of: datetime | None = None


async def execute_materialization_statements(
    statements: Iterable[str],
    *,
    connection: Any,
    tenant_session: Any,
    execute_ddl: Callable[..., Any],
    as_batch: bool = False,
    on_statement_complete: Callable[[int, str], None] | None = None,
) -> None:
    """Execute only SQL returned by the shared materialisation renderer.

    Lifecycle owners pass their sanctioned ``execute_source_ddl`` boundary as
    a callback, keeping this module independent of connection plumbing while
    making the executable data flow explicit and statically checkable. Batch
    mode preserves operations that deliberately hand a discrete statement
    sequence to the executor; individual mode allows refresh to checkpoint a
    successful destructive DROP before attempting its CTAS (Bug-7076).
    """
    rendered = tuple(statement.strip() for statement in statements if statement.strip())
    if not rendered:
        raise ValueError("A rendered materialisation program cannot be empty")
    if as_batch:
        await execute_ddl(
            connection, list(rendered), tenant_session=tenant_session,
        )
        if on_statement_complete is not None:
            for index, statement in enumerate(rendered):
                on_statement_complete(index, statement)
        return
    for index, statement in enumerate(rendered):
        await execute_ddl(connection, statement, tenant_session=tenant_session)
        if on_statement_complete is not None:
            on_statement_complete(index, statement)


def _capabilities(connector: str) -> ConnectorMaterializationCapabilities:
    normalized = normalize_connection_type(connector)
    capabilities = _CAPABILITIES.get(normalized)
    if capabilities is None:
        raise ValueError(
            f"Unsupported materialisation connector: {normalized!r}"
        )
    return capabilities


def _render_tree_with_historical_read(
    tree: exp.Expression,
    dialect: str,
    *,
    clause_kind: str = "",
    historical_read_as_of: SourceMoment | None = None,
    pretty: bool = False,
) -> tuple[str, datetime | None]:
    """Attach historical-read clauses on a pre-render AST and render once."""
    if historical_read_as_of is not None and clause_kind:
        from shared.source_snapshot import (
            attach_historical_read_to_query,
            normalize_source_instant,
        )

        normalized = normalize_source_instant(historical_read_as_of.instant)
        pinned_tree = tree.copy()
        query = pinned_tree.expression if isinstance(pinned_tree, exp.Create) else pinned_tree
        if (
            normalized is not None
            and isinstance(query, exp.Query)
            and attach_historical_read_to_query(
                query, clause_kind=clause_kind, moment=historical_read_as_of,
            )
            is not None
        ):
            try:
                return (
                    pinned_tree.sql(
                        dialect=dialect, pretty=pretty, unsupported_level=ErrorLevel.RAISE,
                    ),
                    normalized,
                )
            except Exception as exc:  # noqa: BLE001 - unrenderable pin falls back cleanly
                logger.info(
                    "Pinned reads of a %s build not renderable (%s); reads stay unpinned",
                    dialect, exc,
                )
    return tree.sql(dialect=dialect, pretty=pretty), None


def _render_canonical(sql: str, dialect: str, *, source_schema: dict | None = None) -> str:
    rendered, _ = _render_canonical_with_historical_read(
        sql, dialect, source_schema=source_schema,
    )
    return rendered


def _render_canonical_with_historical_read(
    sql: str,
    dialect: str,
    *,
    source_schema: dict | None = None,
    clause_kind: str = "",
    historical_read_as_of: SourceMoment | None = None,
) -> tuple[str, datetime | None]:
    statements = sqlglot.parse(sql, read="postgres")
    if len(statements) != 1 or statements[0] is None:
        raise ValueError("A materialisation-plan statement must render once")
    lowered = _lower_canonical_tree(statements[0], dialect, source_schema=source_schema)
    return _render_tree_with_historical_read(
        lowered,
        dialect,
        clause_kind=clause_kind,
        historical_read_as_of=historical_read_as_of,
    )


def _lower_canonical_tree(
    tree: exp.Expression, dialect: str, *, source_schema: dict | None = None,
) -> exp.Expression:
    from sqlglot.schema import MappingSchema
    from shared.sqlglot_postgres_functions import rewrite_postgres_functions

    schema = MappingSchema(source_schema, normalize=False) if source_schema else None
    return rewrite_postgres_functions(tree, dialect, schema=schema)


def _target_column_type(data_type: exp.DataType, target_dialect: str) -> exp.DataType:
    """Use target text for PostgreSQL fixed-width character storage.

    The cross-connection parity gate remains responsible for differences in
    fixed-width comparison semantics.
    """
    if (
        data_type.this == exp.DataType.Type.BPCHAR
        and target_dialect != CANONICAL_DIALECT
    ):
        return exp.DataType.build("TEXT")
    return data_type


def _render_column_def_type(
    data_type_sql: str,
    *,
    target_connector: str,
    target_dialect: str,
) -> str:
    """Keep returned column metadata aligned with the rendered CREATE TABLE."""
    try:
        data_type = exp.DataType.build(data_type_sql, dialect=CANONICAL_DIALECT)
    except Exception:  # noqa: BLE001 — keep map_column_type's existing fallback.
        return map_column_type(
            data_type_sql, CANONICAL_DIALECT,
            normalize_connection_type(target_connector),
        )
    target_type = _target_column_type(data_type, target_dialect)
    canonical_type = target_type.sql(dialect=CANONICAL_DIALECT)
    return map_column_type(
        canonical_type, CANONICAL_DIALECT,
        normalize_connection_type(target_connector),
    )


def render_materialization_statement(
    canonical_sql: str,
    *,
    target_connector: str,
) -> str:
    """Render one PostgreSQL-canonical lifecycle statement via SQLGlot."""
    target = _capabilities(target_connector)
    return _render_canonical(canonical_sql, target.sqlglot_dialect)


def render_materialization_ctas(
    table_ref: str,
    compiled_select_sql: str,
    *,
    target_connector: str,
    temporary: bool = False,
    canonical_where: str | None = None,
) -> RenderedMaterializationPlan:
    """Wrap a governed SELECT already rendered for this same database.

    The router has already lowered the SELECT with its bound source types and
    connector semantics. Render the lifecycle and any outer filter without
    reinterpreting the inner SELECT.
    """
    if canonical_where is not None:
        target = _capabilities(target_connector)
        if not isinstance(
            parse_single_statement(compiled_select_sql, read=target.sqlglot_dialect), exp.Query,
        ):
            raise ValueError("Materialisation CTAS requires one governed SELECT")
        wrapper = exp.select("*").where(canonical_where, dialect=CANONICAL_DIALECT)
        wrapper = _lower_canonical_tree(wrapper, target.sqlglot_dialect)
        wrapper = wrapper.from_(
            exp.Subquery(this=exp.Var(this=compiled_select_sql.strip()), alias="materialized_input"),
        )
        compiled_select_sql = wrapper.sql(dialect=target.sqlglot_dialect)
    return render_materialization_plan(
        MaterializationPlan(
            drop_sql=None if temporary else f"DROP TABLE IF EXISTS {table_ref}",
            create_sql=f"CREATE {'TEMP ' if temporary else ''}TABLE {table_ref}",
            allow_create_or_replace=not temporary,
        ),
        target_connector=target_connector,
        compiled_select_sql=compiled_select_sql,
    )


def render_materialization_plan(
    plan: MaterializationPlan,
    *,
    target_connector: str,
    source_connector: str | None = None,
    source_schema: dict | None = None,
    compiled_select_sql: str | None = None,
) -> RenderedMaterializationPlan:
    """Render one canonical plan for its target and optional source.

    BigQuery's atomic ``CREATE OR REPLACE`` is selected from capability data,
    not a caller SQL branch. Every other target receives discrete DROP/CREATE
    statements, allowing the executor to release between independent units.
    """
    target = _capabilities(target_connector)
    use_replace = (
        plan.allow_create_or_replace and target.supports_create_or_replace
    )

    create_tree = parse_single_statement(plan.create_sql, read=CANONICAL_DIALECT)
    if not isinstance(create_tree, exp.Create) or create_tree.kind != "TABLE":
        raise ValueError("MaterializationPlan.create_sql must be CREATE TABLE")
    # Function precision must see PostgreSQL's original cast bounds, before
    # fitting any exact decimal types to the target's DDL.
    create_tree = _lower_canonical_tree(create_tree, target.sqlglot_dialect, source_schema=source_schema)
    # Bug-10478: a canonical exact decimal the target rejects (BigQuery
    # NUMERIC(38, 2)) becomes the target's own type for that scale.
    for data_type in list(create_tree.find_all(exp.DataType)):
        # Bug-12512: keep PostgreSQL's unbounded text, and fixed-width text of
        # any size (stored as text off PostgreSQL), Unicode-safe in SQL Server
        # DDL, in sync with the independently rendered column_defs.
        if target.sqlglot_dialect == "tsql" and (
            data_type.this == exp.DataType.Type.BPCHAR
            or (data_type.this == exp.DataType.Type.TEXT and not data_type.expressions)
        ):
            data_type.replace(
                exp.DataType.build("NVARCHAR(MAX)", dialect="tsql")
            )
            continue
        target_type = _target_column_type(data_type, target.sqlglot_dialect)
        if target_type is not data_type:
            data_type.replace(target_type)
            continue
        fitted = fit_exact_decimal(data_type, target.sqlglot_dialect)
        if fitted is not data_type:
            data_type.replace(fitted)
    if compiled_select_sql is not None:
        if create_tree.expression is not None or not isinstance(
            parse_single_statement(compiled_select_sql, read=target.sqlglot_dialect), exp.Query,
        ):
            raise ValueError("Materialisation CTAS requires one governed SELECT")
        # Keep the already-lowered SQL intact, including native casts and
        # operators.
        create_tree.set("expression", exp.Var(this=compiled_select_sql.strip()))
    statements: list[str] = []
    if use_replace:
        create_tree.set("replace", True)
    elif plan.drop_sql:
        statements.append(_render_canonical(plan.drop_sql, target.sqlglot_dialect))
    proven_as_of: datetime | None = None
    if compiled_select_sql is None and plan.select_sql is None:
        rendered_create, proven_as_of = _render_tree_with_historical_read(
            create_tree,
            target.sqlglot_dialect,
            clause_kind=target.historical_read_clause,
            historical_read_as_of=plan.historical_read_as_of,
            pretty=True,
        )
    else:
        rendered_create = create_tree.sql(dialect=target.sqlglot_dialect, pretty=True)
    statements.append(rendered_create)

    rendered_select = None
    if plan.select_sql is not None:
        if source_connector is None:
            raise ValueError(
                "source_connector is required when a plan carries select_sql"
            )
        source = _capabilities(source_connector)
        rendered_select, proven_as_of = _render_canonical_with_historical_read(
            plan.select_sql,
            source.sqlglot_dialect,
            source_schema=source_schema,
            clause_kind=source.historical_read_clause,
            historical_read_as_of=plan.historical_read_as_of,
        )

    normalized_target = normalize_connection_type(target_connector)
    rendered_defs = tuple(
        (
            name,
            _render_column_def_type(
                data_type,
                target_connector=normalized_target,
                target_dialect=target.sqlglot_dialect,
            ),
        )
        for name, data_type in plan.column_defs
    )
    return RenderedMaterializationPlan(
        statements=tuple(statements),
        select_sql=rendered_select,
        column_defs=rendered_defs,
        destructive=bool(plan.drop_sql) and not use_replace,
        proven_as_of=proven_as_of,
    )


def supports_pg_numeric_scale(connector: str) -> bool:
    """Whether the live numeric(p,s) probe is valid for this connector."""
    return supports(connector, "numeric_scale_probe")
