"""Prove reuse in the publication transaction, before incompatible rows are staled."""

from __future__ import annotations

import logging
from types import SimpleNamespace

import sqlglot
from sqlalchemy import select
from sqlglot import exp
from sqlglot.optimizer.normalize_identifiers import normalize_identifiers

from shared.aggregate_connection import resolve_source_connection
from shared.artifact_version_gate import artifact_built_for_current, serving_pair
from shared.connector_qualify import CONNECTOR_TO_SQLGLOT_DIALECT, registered_relation
from shared.db.models import (
    AggregateColumn, AggregateDefinition, NamedQuery,
    NamedQueryArtifact, PocketDefinition,
)
from shared.definition_closure import ClosureSpec, closure_from_snapshot, compare_closures, parameter_definitions
from shared.deploy_resolver_core import index_snapshot_rows
from shared.deployed_definition_drift import _expand_measure_closure
from shared.model_snapshot.named_query_runtime import same_named_query_definition
from shared.named_query.result_order import ordered_output_name
from shared.named_query.star_expansion import expand_named_query_star_definition
from shared.schemas.connection_type import normalize_connection_type
from shared.semantic.aggregate_plan_bound import aggregate_plan_upper_bound
from shared.semantic.graph_order import is_fact_table, pick_anchor_table
from shared.semantic.join_population_serving import augment_required_table_ids
from shared.semantic.join_predicate import JoinPredicateGraph
from shared.semantic.materialization_plan import translate_canonical
from shared.semantic.parameter_placeholders import placeholder_spans
from shared.source_executor import execute_source_sql
from shared.source_snapshot import clear_historical_reads

logger = logging.getLogger(__name__)


def _query_fields(sql, measures, dimensions):
    """Collect inputs across the whole expanded definition, including filters and grouping."""
    statement, = sqlglot.parse(sql, read="postgres")
    if not isinstance(statement, exp.Select) or any(
        join.args.get("using") or join.method == "NATURAL" for join in statement.find_all(exp.Join)
    ) or any(
        not isinstance(star.parent, exp.Count) for star in statement.find_all(exp.Star)
    ):
        raise ValueError("Unresolved Named Query projection")
    normalize_identifiers(statement, dialect="postgres")
    # The projection itself is traversed below. Remove only direct references
    # to that output, leaving identically named predicate inputs untouched.
    output_refs = set()
    for scope in statement.find_all(exp.Select):
        order = scope.args.get("order")
        if not order:
            continue
        names = [item.output_name for item in scope.expressions]
        for term in order.expressions:
            if not isinstance(term.this, exp.Column):
                continue
            name = ordered_output_name(term.this, names)
            if name is not None:
                if not name or names.count(name) != 1:
                    raise ValueError("Ambiguous Named Query order key")
                output_refs.add(id(term.this))
    inputs = {column.name.casefold() for column in statement.find_all(exp.Column)
              if id(column) not in output_refs}
    names = [name for name in measures if name.casefold() in inputs]
    grain = [d["name"] for d in dimensions if d["name"].casefold() in inputs]
    resolved = {name.casefold() for name in (*names, *grain)}
    if resolved != inputs or len(names) + len(grain) != len(inputs):
        raise ValueError("Unresolved or ambiguous Named Query input")
    return names, grain


def _publication_closure(snapshot, spec, build, *, named):
    """Scope source metadata to semantic operands and the physical SELECT's reads."""
    columns = index_snapshot_rows(snapshot, "columns")
    tables = index_snapshot_rows(snapshot, "tables")
    fields = [m for m in snapshot["measures"] if m["name"] in spec.closure_measure_names]
    fields.extend(d for d in snapshot["dimensions"] if d["name"] in spec.grain_names)
    ids = {
        str(value) for row in fields for field, value in row.items()
        if (field.endswith("column_id") or field == "resolved_date_col_id") and value
    }
    attributes = {
        str(row[key]) for row in fields for key in ("user_defined_attribute_id", "date_dimension_uda_id")
        if row.get(key)
    }
    ids.update(str(ref["column_id"]) for ref in snapshot.get("uda_column_refs", ())
               if str(ref["attribute_id"]) in attributes)
    needed = {str(columns[key]["model_table_id"]) for key in ids}
    needed.update(str(row["calendar_model_table_id"]) for row in fields if row.get("calendar_model_table_id"))
    physical = {table.name.casefold() for table in build.find_all(exp.Table)}
    needed.update(key for key, table in tables.items()
                  if registered_relation(table["physical_name"]).name.casefold() in physical)
    joins = snapshot["joins"]
    if not needed.issubset(tables):
        raise ValueError("Unknown input relation")
    required = augment_required_table_ids(needed, joins, table_ids=tables)
    if required is None:
        raise ValueError("Incomplete population graph")
    # Keep the complete graph when a single model anchor cannot describe all fact groups.
    if sum(is_fact_table(t) for t in tables.values()) <= 1:
        anchor = pick_anchor_table(SimpleNamespace(**t) for t in tables.values())
        bound = aggregate_plan_upper_bound(
            table_ids=tables, anchor_table_id=anchor.id, needed_table_ids=required,
            edges=[(j["left_table_id"], j["right_table_id"]) for j in joins],
        )
        if not bound:
            raise ValueError("Unresolved relation dependencies")
    else:
        bound = set(tables)
    used_joins = [j for j in joins if j["left_table_id"] in bound and j["right_table_id"] in bound]
    graph = JoinPredicateGraph(tables.values(), columns.values(), snapshot.get("user_defined_attributes", ()))
    for join in used_joins:
        ids.update(str(column.id) for _, _, column in graph.source_columns(join))
    physical_columns = {c.name.casefold() for c in build.find_all(exp.Column)}
    ids.update(key for key, col in columns.items()
               if col["model_table_id"] in bound and col["column_name"].casefold() in physical_columns)
    for key in list(ids):
        while alias := columns[key].get("alias_of_column_id"):
            key = str(alias)
            if key in ids:
                break
            ids.add(key)
    if named:
        # An alias also depends on the canonical table whose columns it mirrors.
        bound = bound.union(str(columns[key]["model_table_id"]) for key in ids)
        scoped_tables = [t for key, t in tables.items() if key in bound or is_fact_table(t)]
        snapshot = dict(snapshot, tables=scoped_tables, joins=used_joins,
                        columns=[columns[key] for key in ids])
    result = closure_from_snapshot(snapshot, spec)
    for row in result.columns:
        key = str(row["id"])
        if key in ids:
            row["data_type"] = columns[key]["data_type"]
    return result


def unchanged_inputs(old, new, artifact, measure_ids, dialect="postgres"):
    """Compare the governed definition and the inputs its saved projection reads."""
    for snapshot in (old, new):
        if not isinstance(snapshot, dict) or not snapshot.get("tables"):
            return False
        if not isinstance(snapshot.get("model"), dict):
            return False
    if any(old["model"].get(k) != new["model"].get(k) for k in (
        "id", "project_id", "slug", "target_id", "fiscal_year_start_month",
    )):
        return False
    expanded = None
    if isinstance(artifact, NamedQueryArtifact):
        key = str(artifact.named_query_id)
        before, after = (index_snapshot_rows(s, "named_queries").get(key) for s in (old, new))
        if not before or not after or not before.get("definition_sql"):
            return False
        if not same_named_query_definition(after, before, both_deployed=True):
            return False

        expanded = expand_named_query_star_definition(before["definition_sql"], old)
        if expanded != expand_named_query_star_definition(after["definition_sql"], new):
            return False

    build, = sqlglot.parse(artifact.build_select_sql, read=dialect)
    # The source SELECT may already contain bound literals. Include authored
    # predicates as well as the transitive semantic operands of the projection.
    authored = expanded or getattr(artifact, "defining_sql", None)
    references = {
        ref.lower()
        for sql, language in ((authored, "postgres"), (artifact.build_select_sql, dialect))
        if sql and "@" in sql
        for _, _, ref in placeholder_spans(sql, language)
    }

    def closure(snapshot):
        measures = index_snapshot_rows(snapshot, "measures")
        by_name = {m["name"]: SimpleNamespace(**m) for m in measures.values()}
        if len(by_name) != len(measures):
            raise ValueError("Ambiguous measure dependency")
        if isinstance(artifact, AggregateDefinition):
            names = [measures[str(i)]["name"] for i in measure_ids]
            grain = artifact.grain or ()
        elif expanded is not None:
            names, grain = _query_fields(expanded, by_name, snapshot["dimensions"])
        else:
            names = by_name.keys()
            grain = [d["name"] for d in snapshot["dimensions"]]
        names = _expand_measure_closure(by_name, names, strict=True)
        inputs = _publication_closure(snapshot, ClosureSpec.of(names, grain), build,
                                      named=isinstance(artifact, NamedQueryArtifact))
        dependencies = references.copy()
        for field in (*inputs.measures, *inputs.dimensions):
            expression = field.get("expression") or field.get("calc_expression")
            if expression and "@" in expression:
                dependencies.update(ref.lower() for _, _, ref in placeholder_spans(expression, "postgres"))
        return inputs, parameter_definitions(snapshot, dependencies)

    current, parameters = closure(new)
    prior, previous_parameters = closure(old)
    return parameters == previous_parameters and not compare_closures(current, prior)


async def check_build_query(db, connection, artifact):
    """Bind the original governed SELECT against its source without fetching rows."""
    connector = normalize_connection_type(connection.connection_type)
    dialect = CONNECTOR_TO_SQLGLOT_DIALECT[connector]
    sql = artifact.build_select_sql
    if isinstance(artifact, AggregateDefinition):
        sql = translate_canonical(sql, connector)
    statement, = sqlglot.parse(sql, read=dialect)
    if not isinstance(statement, exp.Query) or statement.find(exp.DDL, exp.DML, exp.Into):
        return False
    # A build pinned to a past moment must still bind against today's source,
    # and that moment may have left the source's history.
    clear_historical_reads(statement)
    probe = exp.select("*").from_(statement.subquery("build_check")).limit(0)
    rows, _ = await execute_source_sql(
        connection, probe.sql(dialect=dialect), tenant_session=db, purpose="publication_build_check",
    )
    return not rows


async def carry_checked_artifacts(db, model_id, previous, previous_epoch, version_id, epoch, snapshot):
    if previous is None or previous_epoch is None or previous_epoch < 0:
        return
    connection = None
    for kind, scope in (
        (AggregateDefinition, AggregateDefinition.model_id == model_id),
        (PocketDefinition, PocketDefinition.model_id == model_id),
        (NamedQueryArtifact, NamedQueryArtifact.named_query_id.in_(
            select(NamedQuery.id).where(NamedQuery.model_id == model_id)
        )),
    ):
        statement = select(kind).where(
            scope, kind.status == "fresh", kind.retired_at.is_(None),
            kind.build_select_sql.is_not(None), kind.source_update_epoch.is_(None),
        )
        if kind is AggregateDefinition:
            statement = statement.where(kind.is_stale.is_(False), kind.invalid_reason.is_(None))
        # A concurrent writer that owns a row must pass the ordinary build
        # supersession check. Never award its replacement our earlier proof.
        result = await db.execute(statement.order_by(kind.id).with_for_update(skip_locked=True)
                                  .execution_options(populate_existing=True))
        artifacts = result.scalars().all()
        measures = {}
        if kind is AggregateDefinition and artifacts:
            columns = await db.execute(select(
                AggregateColumn.aggregate_definition_id, AggregateColumn.measure_id,
            ).where(
                AggregateColumn.aggregate_definition_id.in_([a.id for a in artifacts]),
                AggregateColumn.measure_id.is_not(None),
            ))
            for aggregate_id, measure_id in columns:
                measures.setdefault(aggregate_id, []).append(measure_id)
        for artifact in artifacts:
            if not artifact_built_for_current(*serving_pair(artifact), previous.id, previous_epoch):
                continue
            ids = measures.get(artifact.id, ())
            try:
                if connection is None:
                    connection = await resolve_source_connection(model_id, db)
                if connection.id != artifact.built_from_source_connection_id:
                    continue
                dialect = ("postgres" if kind is AggregateDefinition else
                           CONNECTOR_TO_SQLGLOT_DIALECT[normalize_connection_type(connection.connection_type)])
                if not unchanged_inputs(previous.snapshot_json, snapshot, artifact, ids, dialect):
                    continue
                if not await check_build_query(db, connection, artifact):
                    continue
            except Exception:
                logger.warning("Build could not be verified for %s %s. Rebuild required.", kind.__name__, artifact.id)
                continue
            artifact.reuse_version_id = version_id
            artifact.reuse_epoch = epoch
    await db.flush()
