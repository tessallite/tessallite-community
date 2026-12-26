"""Pre-render historical source-read planning and proof (AS_OF coverage).

Owner decision (docs/questions/questions_phase3-owner-decisions.md, Q1, answered
2026-11-27): each refresh records the moment its data reflects, and a stored
table answers an "as of" request it provably covers.

A build proves a moment only when every physical table it reads is read at that
one moment through the source's own historical read (the connector capability
``historical_read_clause``: BigQuery ``FOR SYSTEM_TIME AS OF``, Snowflake
``AT (TIMESTAMP => ...)``, Databricks ``TIMESTAMP AS OF``). The moment is the
source's own clock, read with its time zone, so it can never lie in the source's
future. Every physical table in the build is probed once at that moment with no
rows returned; a table the source cannot read at that moment (a view, an
external table, a table with no retained history) fails that probe. BigQuery
accepts the read on a view and returns current rows, so there the catalogue must
also name each relation a table (``historical_view_reads_current``).

Databricks refuses a moment after a table's last commit
(``historical_read_at_commit``). There each table is read as of its own last
commit, and the moment is proven by observation: the source clock is read
between two readings of every table's history, and all the last commits must be
the same in both. No table changed in between, so together those commits are the
state of the source at that clock time, whatever is committed afterwards.

Historical-read clauses are attached to the pre-render query AST inside the
single governed rendering boundary (``shared/semantic/materialization_plan.py``
for canonical aggregate builds, and the query-router dialect render boundary
for pockets and Named Queries). Already-rendered connector SQL is never
reparsed or rewritten.

Anything that cannot be proven runs as the ordinary unpinned governed build and
records no moment, so the caller clears the artifact's proof and admission keeps
refusing AS_OF for it (``shared/saved_result_legality.py``). A refresh start or
completion time is never used as proof.
"""
from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Iterable, Sequence

from sqlglot import exp
from sqlglot.optimizer.scope import traverse_scope

from shared.connector_qualify import identifier_node
from shared.semantic.materialization_plan import CANONICAL_DIALECT, capabilities_of
from shared.sqlglot_compat import parse_single_statement

logger = logging.getLogger(__name__)


def normalize_source_instant(value: Any) -> datetime | None:
    """Return a timezone-aware UTC instant, or ``None`` when unprovable."""
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
    if not isinstance(value, datetime) or value.tzinfo is None:
        return None
    return value.astimezone(timezone.utc)


@dataclass(frozen=True, slots=True)
class SourceMoment:
    """One moment of a source, and how each table is read as it stood then."""

    instant: datetime
    #: The last commit of each table at ``instant``, on a source that reads a
    #: table only at a commit. ``None``: every table is read at ``instant``.
    table_commits: Mapping[tuple[str, ...], datetime] | None = None

    def read_time(self, parts: Sequence[str]) -> datetime | None:
        """The time to read this table at, or ``None`` when it has no proven one."""
        if self.table_commits is None:
            return normalize_source_instant(self.instant)
        return normalize_source_instant(self.table_commits.get(tuple(parts)))

    def compile_fields(self) -> dict[str, Any]:
        """The fields of a governed /explain request that pin its reads to this moment."""
        fields: dict[str, Any] = {"historical_read_as_of": self.instant.astimezone(timezone.utc).isoformat()}
        if self.table_commits is not None:
            fields["historical_read_commits"] = [
                {"table": list(parts), "committed_at": committed_at.isoformat()}
                for parts, committed_at in self.table_commits.items()
            ]
        return fields


def pinnable_source_tables(query: exp.Query) -> list[exp.Table] | None:
    """Every physical table a pre-render query reads, or None when one could escape the pin."""
    for item in query.find_all(exp.From, exp.Join):
        if not isinstance(item.this, (exp.Table, exp.Subquery, exp.Unnest)):
            return None  # a row source (table function, external query) the pin cannot reach
    scopes = traverse_scope(query)
    leaves = {
        id(source): source
        for scope in scopes
        for _, source in scope.selected_sources.values()
        if isinstance(source, exp.Table)
    }
    cte_names = {cte.alias_or_name for cte in query.find_all(exp.CTE)}
    for table in query.find_all(exp.Table):
        if table.args.get("version") is not None or table.args.get("when") is not None:
            return None  # the statement already chooses its own moment
        if id(table) in leaves:
            if not isinstance(table.this, exp.Identifier):
                return None  # a table function, not a table
            continue
        if not table.args.get("db") and not table.args.get("catalog") and table.name in cte_names:
            continue
        return None
    return list(leaves.values()) or None


def table_parts(table: exp.Table) -> tuple[str, ...]:
    """Structured identifier parts (catalog, db, table) of a physical table node."""
    return tuple(part.name for part in table.parts)


def table_from_parts(parts: Sequence[str], *, quoted: bool = True) -> exp.Table:
    """Construct a physical ``exp.Table`` from 1 to 3 identifier parts without parsing SQL."""
    cleaned = [str(part) for part in parts if str(part)]
    if not cleaned or len(cleaned) > 3:
        raise ValueError(f"Expected 1 to 3 table identifier parts, got {parts!r}")
    nodes = [
        identifier_node(part, strip_existing=False) if quoted
        else exp.Identifier(this=part, quoted=False)
        for part in cleaned
    ]
    return exp.Table(
        this=nodes[-1],
        db=nodes[-2] if len(nodes) > 1 else None,
        catalog=nodes[-3] if len(nodes) > 2 else None,
    )


def _apply_historical_clause(table: exp.Table, clause_kind: str, instant: datetime) -> None:
    moment = exp.cast(
        exp.Literal.string(instant.isoformat(sep=" ")), exp.DataType.build("TIMESTAMPTZ"),
    )
    if clause_kind == "at":
        table.set("when", exp.HistoricalData(this="AT", kind="TIMESTAMP", expression=moment))
    else:
        table.set("version", exp.Version(this="TIMESTAMP", kind="AS OF", expression=moment))


def clear_historical_reads(query: exp.Query) -> None:
    """Make every table read in ``query`` a read of the current data."""
    for table in query.find_all(exp.Table):
        table.set("when", None)
        table.set("version", None)


def attach_historical_read_to_query(
    query: exp.Query,
    *,
    clause_kind: str,
    moment: SourceMoment,
) -> list[tuple[str, ...]] | None:
    """Attach historical-read clauses to every physical table of a pre-render query AST.

    Returns the deduplicated identifier-part tuples of the pinned physical tables,
    or ``None`` (leaving ``query`` unmodified) when any source read cannot be pinned.
    """
    if clause_kind not in ("version", "at") or normalize_source_instant(moment.instant) is None:
        return None
    if query.find(exp.From, exp.Table) is None:
        return []  # a constant reads no table, so it holds at every moment
    tables = pinnable_source_tables(query)
    if not tables:
        return None
    read_times = {table_parts(table): moment.read_time(table_parts(table)) for table in tables}
    if None in read_times.values():
        return None
    for table in tables:
        _apply_historical_clause(table, clause_kind, read_times[table_parts(table)])
    return list(read_times)


def canonical_source_tables(canonical_sql: str) -> list[exp.Table] | None:
    """Extract the provable physical source tables from canonical PostgreSQL build SQL."""
    if not canonical_sql or not canonical_sql.strip():
        return None
    try:
        tree = parse_single_statement(canonical_sql, read=CANONICAL_DIALECT)
    except Exception as exc:  # noqa: BLE001 - unparseable canonical SQL stays unpinned
        logger.info("Canonical build SQL not pinnable (%s); reads stay unpinned", exc)
        return None
    query: exp.Query | None
    if isinstance(tree, exp.Create):
        query = tree.expression if isinstance(tree.expression, exp.Query) else None
    elif isinstance(tree, exp.Query):
        query = tree
    else:
        query = None
    if query is None:
        return None
    return pinnable_source_tables(query)


def _probe_sql_for_tables(
    tables: Iterable[Sequence[str] | exp.Table],
    *,
    clause_kind: str,
    dialect: str,
    moment: SourceMoment,
) -> list[str]:
    probes: dict[str, None] = {}
    for entry in tables:
        if isinstance(entry, exp.Table):
            probe_table = entry.copy()
            probe_table.set("alias", None)
        else:
            probe_table = table_from_parts(entry, quoted=True)
        read_time = moment.read_time(table_parts(probe_table))
        if read_time is None:
            raise ValueError("A source table has no proven read time")
        _apply_historical_clause(probe_table, clause_kind, read_time)
        probe = exp.select(exp.Literal.number(1)).from_(probe_table).limit(0).sql(dialect=dialect)
        probes[probe] = None
    return list(probes)


async def _views_read_current_rows(
    tables: Iterable[Sequence[str] | exp.Table],
    *,
    connection: Any,
    connector: str | None,
    tenant_session: Any,
) -> bool:
    """Whether a relation is a view the source would read at the present moment."""
    if not capabilities_of(connector).historical_view_reads_current:
        return False
    from shared.source_introspection import discover_tables

    for *schema, name in {table_parts(entry) if isinstance(entry, exp.Table) else tuple(entry) for entry in tables}:
        found = await discover_tables(
            connection, schema=".".join(schema), table_filter=name, tenant_session=tenant_session,
        )
        kinds = [row["type"] for row in found["tables"]]
        if not kinds or any("VIEW" in kind.upper() for kind in kinds):
            logger.info("Relation %s is not a table with its own history; reads stay unpinned", name)
            return True
    return False


def _historical_capability(connector: str | None) -> tuple[str, str] | None:
    capabilities = capabilities_of(connector)
    clause_kind = capabilities.historical_read_clause if capabilities is not None else ""
    if not clause_kind:
        return None
    return clause_kind, capabilities.sqlglot_dialect


async def read_source_clock(
    *,
    connection: Any,
    connector: str | None,
    tenant_session: Any,
    purpose: str,
) -> datetime | None:
    """Read the source's own timezone-aware clock when historical reads are supported."""
    capability = _historical_capability(connector)
    if capability is None:
        return None
    _clause_kind, dialect = capability
    from shared.source_executor import open_source_connection

    clock_sql = exp.select(exp.CurrentTimestamp().as_("source_now")).sql(dialect=dialect)
    try:
        async with open_source_connection(
            connection, purpose=purpose, tenant_session=tenant_session,
        ) as sc:
            row = await sc.fetch_one(clock_sql)
    except Exception as exc:  # noqa: BLE001 - an unprovable clock leaves the build unpinned
        logger.info("Source clock not readable for %s build (%s); reads stay unpinned", connector, exc)
        return None
    instant = normalize_source_instant(next(iter(row.values()), None) if row else None)
    if instant is None:
        logger.info("Source clock for %s returned no time zone; reads stay unpinned", connector)
    return instant


async def _last_commits(
    sc: Any, tables: Iterable[Sequence[str] | exp.Table], *, dialect: str,
) -> dict[tuple[str, ...], tuple[int, datetime]] | None:
    """The version and time of each table's last commit, or ``None`` when one has no usable history."""
    commits: dict[tuple[str, ...], tuple[int, datetime]] = {}
    for entry in tables:
        parts = table_parts(entry) if isinstance(entry, exp.Table) else tuple(entry)
        if parts in commits:
            continue
        history = exp.Describe(this=table_from_parts(parts), style="HISTORY")
        row = await sc.fetch_one(
            exp.select("version", "timestamp").from_(exp.Subquery(this=history))
            .order_by(exp.column("version").desc()).limit(1).sql(dialect=dialect)
        )
        committed_at = normalize_source_instant(row["timestamp"]) if row else None
        if committed_at is None:
            return None
        commits[parts] = (int(row["version"]), committed_at)
    return commits


async def _prove_source_moment(
    tables: Sequence[Sequence[str] | exp.Table],
    *,
    instant: datetime | None,
    connection: Any,
    connector: str | None,
    tenant_session: Any,
    purpose: str,
) -> SourceMoment | None:
    """Prove one moment at which every table can be read; without ``instant`` it is the source clock."""
    capability = _historical_capability(connector)
    if capability is None or not tables:
        return None
    clause_kind, dialect = capability
    at_commit = capabilities_of(connector).historical_read_at_commit
    from shared.source_executor import open_source_connection

    clock_sql = exp.select(exp.CurrentTimestamp().as_("source_now")).sql(dialect=dialect)
    try:
        async with open_source_connection(
            connection, purpose=purpose, tenant_session=tenant_session,
        ) as sc:
            commits = await _last_commits(sc, tables, dialect=dialect) if at_commit else None
            if instant is None or at_commit:
                row = await sc.fetch_one(clock_sql)
                instant = normalize_source_instant(next(iter(row.values()), None) if row else None)
                if instant is None:
                    logger.info("Source clock for %s returned no time zone; reads stay unpinned", connector)
                    return None
            if at_commit and (
                not commits
                or any(committed_at > instant for _version, committed_at in commits.values())
                or await _last_commits(sc, tables, dialect=dialect) != commits
            ):
                logger.info("A %s table changed while its moment was read; reads stay unpinned", connector)
                return None
            moment = SourceMoment(
                instant, {parts: committed_at for parts, (_version, committed_at) in commits.items()} if commits else None,
            )
            for probe in _probe_sql_for_tables(
                tables, clause_kind=clause_kind, dialect=dialect, moment=moment,
            ):
                await sc.fetch_one(probe)
        if await _views_read_current_rows(
            tables, connection=connection, connector=connector, tenant_session=tenant_session,
        ):
            return None
    except Exception as exc:  # noqa: BLE001 - an unprovable moment leaves the build unpinned
        logger.info("Source moment not provable for %s build (%s); reads stay unpinned", connector, exc)
        return None
    return moment


async def prove_historical_read_tables(
    tables: Iterable[Sequence[str] | exp.Table],
    *,
    instant: datetime,
    connection: Any,
    connector: str | None,
    tenant_session: Any,
    purpose: str,
) -> SourceMoment | None:
    """Prove every physical table can be read as it stood at one moment on ``connection``.

    That moment is ``instant``, except on a source that reads tables at their
    commits: there the proof names its own, later moment. A caller whose SQL is
    pinned to anything but the returned moment compiles it again.
    """
    normalized = normalize_source_instant(instant)
    if normalized is None:
        return None
    return await _prove_source_moment(
        list(tables), instant=normalized, connection=connection, connector=connector,
        tenant_session=tenant_session, purpose=purpose,
    )


async def prove_canonical_source_snapshot(
    canonical_sql: str,
    *,
    connection: Any,
    connector: str | None,
    tenant_session: Any,
    purpose: str,
) -> SourceMoment | None:
    """Read the source clock and prove every physical table in canonical PostgreSQL build SQL.

    Used before ``render_materialization_plan`` renders canonical aggregate builds
    once into the target/source dialect. Returns the proven moment, or ``None``
    when the connector, statement shape, clock, or any table cannot be proven.
    """
    if _historical_capability(connector) is None:
        return None
    return await _prove_source_moment(
        canonical_source_tables(canonical_sql) or [], instant=None, connection=connection,
        connector=connector, tenant_session=tenant_session, purpose=purpose,
    )


__all__ = [
    "SourceMoment",
    "attach_historical_read_to_query",
    "canonical_source_tables",
    "normalize_source_instant",
    "pinnable_source_tables",
    "prove_canonical_source_snapshot",
    "prove_historical_read_tables",
    "read_source_clock",
    "table_from_parts",
    "table_parts",
]
