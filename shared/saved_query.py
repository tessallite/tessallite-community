"""A saved query names its model by the name it had when it was saved.

The query router, model-service catalogue and preview, and XMLA gateway use
the same model-relation retargeting for saved lists and sets.
"""
from __future__ import annotations

from collections.abc import Collection, Mapping

from sqlglot import exp
from shared import sqlglot_compat  # noqa: F401 - register the PostgreSQL dialect patches for isolated callers


def recorded_list_query(builder_definition: object, refresh_context: object) -> str | None:
    """Read the saved definition, falling back to the last recorded refresh query."""
    if isinstance(builder_definition, Mapping):
        saved = builder_definition.get("saved_query")
        if isinstance(saved, str) and saved.strip():
            return saved
    if isinstance(refresh_context, Mapping):
        probe = refresh_context.get("probe_sql")
        if isinstance(probe, str) and probe.strip():
            return probe
    return None


async def saved_query_persona_relations(model_id, model_slug: str, db) -> set[str]:
    """Keep declared persona relation identities during saved-query retargeting."""
    if not isinstance(model_slug, str) or not model_slug:
        return set()
    from sqlalchemy import select

    from shared.db.models import Persona

    result = await db.execute(select(Persona.slug).where(Persona.model_id == model_id))
    return {f"{model_slug}_{slug.lower()}" for (slug,) in result.all() if slug}


def saved_query_over_model(
    sql: str, model_slug: str, *, persona_relation_names: Collection[str] = (),
    model_filters: Collection[str] = (),
) -> str:
    """Point a saved query at the model it belongs to, by its current name.

    A saved query names the model by the name it had when the list was saved.
    An imported, cloned or renamed model has another name, and the binder only
    accepts the model's own. A table name that is not the model's own name or
    one of its registered persona relation names is replaced by the model's
    name. Callers supply exact names from persona metadata; a shared prefix
    never proves relation identity. Optional report filters constrain the model
    relations before the saved query projects, groups, ranks or limits them.
    The authored query and its outer membership cap retain their structure.
    """
    import sqlglot

    if not isinstance(model_slug, str) or not model_slug:
        return sql
    slug = model_slug.lower()
    retained_names = {slug, *(name.lower() for name in persona_relation_names)}
    try:
        tree = sqlglot.parse_one(sql, read="postgres")
    except sqlglot.errors.ParseError:
        return sql
    changed = False
    cte_names = {(cte.alias_or_name or "").lower() for cte in tree.find_all(exp.CTE)}
    for table in tree.find_all(exp.Table):
        name = (table.name or "").lower()
        if table.args.get("db") or table.args.get("catalog") or name in cte_names:
            continue
        if not name or name in retained_names:
            continue
        if isinstance(table.this, exp.Identifier):
            if not table.args.get("alias"):
                # Qualified columns still name the relation as it was saved.
                table.set("alias", exp.TableAlias(this=table.this.copy()))
            table.set("this", exp.to_identifier(model_slug, quoted=True))
            changed = True
    if model_filters:
        from sqlglot.optimizer.qualify_tables import qualify_tables
        from sqlglot.optimizer.scope import traverse_scope

        # SQLGlot owns relation scopes, CTE identities and qualified aliases.
        # Project the query's own references: adding a new model star would
        # require a bound star surface that a named-projection query lacks.
        # These are SQL references, not a model field/visibility decision.
        qualify_tables(tree, dialect="postgres")
        for scope in traverse_scope(tree):
            for alias, (_, table) in scope.selected_sources.items():
                if not isinstance(table, exp.Table) or not isinstance(table.this, exp.Identifier):
                    continue
                if len(scope.selected_sources) == 1 and not scope.expression.args.get("joins"):
                    # Constrain the existing model SELECT before its grouping
                    # and derivation. Wrapping this single relation in another
                    # SELECT would change a semantic grouped measure into a
                    # nested SQL row value. Authored subqueries/CTEs keep their
                    # existing scopes; a join still needs a per-input wrapper.
                    for condition in model_filters:
                        scope.expression.where(condition, dialect="postgres", copy=False)
                    continue
                columns = {
                    column.name: column.this.copy() for column in scope.columns
                    if not column.table or column.table == alias
                }
                star = any(
                    item.is_star and (not isinstance(item, exp.Column) or item.table == alias)
                    for item in scope.expression.selects
                )
                projection = [exp.Star()] if star else list(columns.values()) or [exp.Literal.number(1)]
                source = table.copy()
                source.set("alias", None)
                relation = exp.select(*projection).from_(source, copy=False)
                for condition in model_filters:
                    relation = relation.where(condition, dialect="postgres")
                table.replace(relation.subquery(alias=table.args["alias"].copy()))
        changed = True
    return tree.sql(dialect="postgres") if changed else sql
