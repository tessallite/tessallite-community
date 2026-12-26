"""Carry late-authored measure references across a model publication."""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from uuid import UUID

import httpx
from fastapi import HTTPException
from sqlalchemy import exists, func, select
from sqlglot import errors, exp, parse

from shared.auth.middleware import CurrentUser
from shared.db.models import LocalUser, Measure, ModelVersion, NamedQuery, Persona, SavedQuery, ScratchpadMeasure
from shared.deploy_resolver_core import index_snapshot_rows, snapshot_has_shape
from shared.model_snapshot.import_contracts import REVERT_CERTIFICATION_KEY
from shared.named_query.star_expansion import exposed_star_fields_by_kind, is_expandable_star_definition
from shared.security.persona_resolver import persona_read_memo, resolve_effective_persona
from shared.security.predicate_compiler import Principal
from shared.semantic.canonical_dimensions import build_canonical_dimension_list_from_snapshot
from shared.workload_binding import (
    WILDCARD_PERSONA_DENIED_IDENTITY, RecordedWorkload, RenameBindingReference, WorkloadBindRequest,
    WorkloadCaller, probe_recorded_workloads, workload_governance_digest,
)
from src.api.scratchpad_measures import scratchpad_binding_sql
from src.measure_rename import (
    _contains_name, _named_query_dependencies, rewrite_semantic_sql,
)
from src.named_query_validation import parse_definition


async def previous_published_version(
    db, model, *, family: str = "measures",
) -> ModelVersion | None:
    version_id = (
        getattr(model, "deployed_version_id", None)
        or getattr(model, "last_published_version_id", None)
    )
    if version_id is None:
        return None
    version = await db.get(ModelVersion, version_id)
    if (
        version is not None and version.model_id == model.id
        and not getattr(version, "snapshot_unavailable", False)
        and isinstance(version.snapshot_json, dict)
        and snapshot_has_shape(version.snapshot_json, family=family)
    ):
        return version
    return None


async def previous_measure_version(db, model) -> ModelVersion | None:
    return await previous_published_version(db, model, family="measures")


async def validate_persona_default_filters_for_publication(db, model_id, snapshot: dict) -> None:
    """Check the live policy against the exact candidate definition under lock."""
    dimensions = index_snapshot_rows(snapshot, "dimensions")
    personas = (await db.execute(
        select(Persona.name, Persona.default_filters)
        .where(Persona.model_id == model_id).order_by(Persona.id)
    )).all()
    for name, filters in personas:
        missing = [key for key in filters if not key.startswith("@") and key not in dimensions]
        if missing:
            raise HTTPException(
                status_code=409,
                detail=(
                    f"Cannot publish because persona {name!r} uses default-filter dimensions "
                    f"missing from the selected version: {', '.join(missing)}. "
                    "Update the persona or choose a compatible version."
                ),
            )


def _namespace_counts(snapshot: dict) -> Counter:
    names = Counter(
        str(row["name"]).lower()
        for family in ("measures", "conformed_dimensions")
        for row in snapshot.get(family) or []
        if row.get("name")
    )
    names.update(
        name.lower()
        for dimension in build_canonical_dimension_list_from_snapshot(
            snapshot.get("dimensions") or [], snapshot.get("hierarchies") or [],
        )
        for name in dimension.all_names
    )
    return names


@dataclass(frozen=True)
class _MeasureRenames:
    names: dict[str, str]
    ambiguous: set[str]
    star_projects_rename: bool
    measure_ids: dict[str, UUID]
    affected_names: set[str]

    @classmethod
    def between(cls, previous: dict | None, selected: dict) -> _MeasureRenames:
        before = index_snapshot_rows(previous or {}, "measures")
        after = index_snapshot_rows(selected, "measures")
        changes = {
            measure_id: (before[measure_id], after[measure_id])
            for measure_id in before.keys() & after.keys()
            if before[measure_id].get("name") and after[measure_id].get("name")
            and before[measure_id]["name"] != after[measure_id]["name"]
        }
        if not changes:
            return cls({}, set(), False, {}, set())
        occupied_before = _namespace_counts(previous or {})
        occupied_after = _namespace_counts(selected)
        before_columns = index_snapshot_rows(previous or {}, "columns")
        after_columns = index_snapshot_rows(selected, "columns")
        bindings = (
            "source_column_id", "user_defined_attribute_id", "measure_type",
            "variant_kind", "variant_of_measure_id", "semantic_program_id",
            "cross_model_source_model_id", "cross_model_source_measure_id",
        )
        ambiguous = {
            old["name"].lower() for old, new in changes.values()
            if occupied_before[old["name"].lower()] != 1
            or occupied_after[new["name"].lower()] != 1
            or (old["name"].lower() != new["name"].lower()
                and occupied_after[old["name"].lower()])
            or any(old.get(key) != new.get(key) for key in bindings)
            or bool(before_columns.get(str(old.get("source_column_id")), {}).get("is_hidden"))
               != bool(after_columns.get(str(new.get("source_column_id")), {}).get("is_hidden"))
        }
        _, star_measures = exposed_star_fields_by_kind(previous or {})
        _, selected_star_measures = exposed_star_fields_by_kind(selected)
        exposed = {str(row["id"]) for row in star_measures}.union(
            str(row["id"]) for row in selected_star_measures
        )
        return cls(
            {old["name"]: new["name"] for old, new in changes.values()},
            ambiguous,
            bool(exposed.intersection(changes)),
            {old["name"].lower(): UUID(measure_id) for measure_id, (old, _) in changes.items()},
            {
                name.lower()
                for old, new in changes.values()
                for name in (
                    old["name"], new["name"],
                    before_columns.get(str(old.get("source_column_id")), {}).get("column_name"),
                    after_columns.get(str(new.get("source_column_id")), {}).get("column_name"),
                )
                if name
            },
        )

    def named_query(self, definition: str, model_slug: str) -> str:
        explicit, star = _named_query_dependencies(
            definition, {name.lower() for name in self.names},
        )
        if star and self.star_projects_rename:
            raise ValueError("The wildcard would change the Named Query output schema")
        if not explicit:
            return definition
        parse_definition(definition)
        rewritten, _ = rewrite_semantic_sql(
            definition, self.names, ambiguous_names=self.ambiguous,
            preserve_projection_names=True, require_unqualified=True, model_slug=model_slug,
        )
        return rewritten


def carry_named_queries_into_saved_version(previous: dict, snapshot: dict, model_slug: str) -> None:
    """Update a new, unsaved snapshot. Publication verifies it before use."""
    renames = _MeasureRenames.between(previous, snapshot)
    if not renames.names:
        return
    for row in snapshot.get("named_queries") or []:
        try:
            row["definition_sql"] = renames.named_query(row["definition_sql"], model_slug)
        except (ValueError, errors.ParseError, errors.TokenError):
            # Keep the authored definition available to repair in the editor.
            # An immutable version with this definition cannot be published.
            continue


def _block_named_query(name: str, *, saved_version: bool = False) -> HTTPException:
    remedy = (
        "Save a new version after reviewing its definition."
        if saved_version else "Review its definition before publishing."
    )
    return HTTPException(status_code=409, detail=(
        f"Cannot publish the measure rename because Named Query {name!r} "
        f"contains an affected reference that cannot be carried safely. {remedy}"
    ))


def _block_private_definition(kind: str) -> HTTPException:
    # Model write privileges do not grant access to other users' definitions.
    remedy = (
        "Someone with access must review, update or remove it."
        if kind == "saved query" else "Its owner must review, update or remove it."
    )
    return HTTPException(status_code=409, detail=(
        f"Cannot publish the measure rename because a {kind} may use an affected "
        f"measure reference that cannot be verified. {remedy}"
    ))


@dataclass(frozen=True)
class _ReferenceCheck:
    kind: str
    before: str
    after: str
    references: tuple[tuple[RenameBindingReference, RenameBindingReference], ...]
    owner: str | None = None
    label: str | None = None
    check_wildcard_projection: bool = False

    def refusal(self) -> HTTPException:
        if self.label is not None:
            return _block_named_query(self.label, saved_version=self.kind == "published Named Query")
        return _block_private_definition(self.kind)


def _affected_projection(
    sql: str, renames: _MeasureRenames, *, saved_query: bool = False,
) -> tuple[set[str], bool]:
    if not _contains_name(sql.replace('""', '"'), renames.affected_names) and "*" not in sql:
        return set(), False
    statements = [statement for statement in parse(sql, read="postgres") if statement]
    if len(statements) != 1 or not isinstance(statements[0], exp.Query):
        raise ValueError("Unsupported query shape")
    tree = statements[0]
    single_relation = (
        isinstance(tree, exp.Select) and not tree.args.get("with_")
        and not tree.args.get("joins")
        and all(scope is tree for scope in tree.find_all(exp.Query))
    )
    relation = tree.args.get("from_")
    table = relation.this if relation is not None else None
    if saved_query and single_relation and isinstance(table, exp.Table) and (
        isinstance(table.this, exp.Parameter) or table.name.startswith("@")
    ):
        # These names belong to the Named Query's output. Its model reads
        # are checked against the immutable definition below.
        return set(), False
    has_star = any(
        projection.is_star for query in tree.find_all(exp.Select)
        for projection in query.expressions
    )
    if has_star:
        pure_direct_star = (
            single_relation
            and isinstance(table, exp.Table)
            and not (table.args.get("alias") and table.args["alias"].columns)
            and len(tree.expressions) == 1
            and tree.expressions[0].is_star
        )
        if not pure_direct_star and (saved_query or not is_expandable_star_definition(sql)):
            raise ValueError("Cannot prove the wildcard output is unchanged")
    # The existing binder exposes per-input proof for projected measure reads.
    # Require an editor to repair affected legacy DSL or non-projection reads.
    for call in tree.find_all(exp.Anonymous):
        if call.name.lower() == "measure" and _contains_name(
            call.sql(dialect="postgres").replace('""', '"'), renames.affected_names,
        ):
            raise ValueError("Cannot prove the binding of a legacy measure expression")
    affected = [
        col for col in tree.find_all(exp.Column)
        if col.name.lower() in renames.affected_names
    ]
    if not affected:
        return set(), has_star
    projection_columns = {id(col) for item in tree.expressions for col in item.find_all(exp.Column)}
    if not single_relation or any(id(col) not in projection_columns for col in affected):
        raise ValueError("Cannot prove the identity of a reference outside a direct projection")
    return {col.name.lower() for col in affected}, has_star


def _reference_checks(affected: set[str], renames: _MeasureRenames, edits: set[str]):
    replacements = {old.lower(): new.lower() for old, new in renames.names.items()}
    return tuple(
        (
            RenameBindingReference(name=name, expected_measure_id=renames.measure_ids[name] if name in edits else None),
            RenameBindingReference(
                name=replacements[name] if name in edits else name,
                expected_measure_id=renames.measure_ids[name] if name in edits else None,
            ),
        )
        for name in sorted(affected)
    )


def _named_query_check(definition: str, renames: _MeasureRenames, model_slug: str):
    rewritten = renames.named_query(definition, model_slug)
    names = {name.lower() for name in renames.names}
    found, has_star = _affected_projection(definition, renames)
    edits = names & found if rewritten != definition else set()
    check_wildcard = has_star and not is_expandable_star_definition(definition)
    return rewritten, _reference_checks(found, renames, edits), check_wildcard


async def _rename_inventory(db, model, previous: dict, selected: dict, renames: _MeasureRenames, *, restoring):
    """Capture definitions and their proposed edits under the model lock."""
    checks = []
    updates = []
    draft_queries = {} if restoring else {
        str(row.id): row for row in (await db.scalars(
            select(NamedQuery).where(NamedQuery.model_id == model.id).order_by(NamedQuery.id)
        )).all()
    }
    previous_queries = index_snapshot_rows(previous, "named_queries")
    for row in selected.get("named_queries") or []:
        name, definition = row["name"], row["definition_sql"]
        try:
            # Save can edit the immutable copy before Deploy. Recover the old
            # expression from an authored row whose proposed rewrite matches it.
            draft = draft_queries.get(str(row["id"]))
            originals = dict.fromkeys((
                previous_queries.get(str(row["id"]), {}).get("definition_sql"),
                draft.definition_sql if draft is not None else None,
            ))
            carried = []
            for original in originals:
                if original is None or original == definition:
                    continue
                try:
                    proposed, refs, check_wildcard = _named_query_check(original, renames, model.slug)
                except (ValueError, errors.ParseError, errors.TokenError):
                    # An explicitly edited definition may have replaced the
                    # unsafe historical expression entirely.
                    continue
                if proposed == definition and (refs or check_wildcard):
                    carried.append((original, refs, check_wildcard))
            if not carried:
                proposed, refs, check_wildcard = _named_query_check(definition, renames, model.slug)
                if proposed != definition:
                    raise ValueError("The saved version still uses the previous measure name")
                if refs or check_wildcard:
                    carried.append((definition, refs, check_wildcard))
            checks.extend(
                (row["id"], _ReferenceCheck(
                    "published Named Query", original, definition, refs,
                    label=name, check_wildcard_projection=check_wildcard,
                ))
                for original, refs, check_wildcard in carried
            )
        except (ValueError, errors.ParseError, errors.TokenError) as exc:
            raise _block_named_query(name, saved_version=True) from exc

    for row in draft_queries.values():
        try:
            rewritten, refs, check_wildcard = _named_query_check(row.definition_sql, renames, model.slug)
        except (ValueError, errors.ParseError, errors.TokenError) as exc:
            raise _block_named_query(row.name) from exc
        if refs or check_wildcard:
            checks.append((row.id, _ReferenceCheck(
                "draft Named Query", row.definition_sql, rewritten, refs,
                label=row.name, check_wildcard_projection=check_wildcard,
            )))
        if rewritten != row.definition_sql:
            updates.append((row, "definition_sql", rewritten))

    for row in (await db.scalars(
        select(ScratchpadMeasure).where(ScratchpadMeasure.model_id == model.id).order_by(ScratchpadMeasure.id)
    )).all():
        try:
            edits: set[str] = set()
            rewritten, changed = rewrite_semantic_sql(
                row.expression, renames.names, scalar=True, ambiguous_names=renames.ambiguous,
                require_unqualified=True, matched_measure_names=edits,
            )
            before = scratchpad_binding_sql(model.slug, row.expression)
            affected, _ = _affected_projection(before, renames)
            refs = _reference_checks(affected, renames, edits)
        except (ValueError, errors.ParseError, errors.TokenError) as exc:
            if _contains_name(row.expression.replace('""', '"'), renames.affected_names):
                raise _block_private_definition("scratchpad measure") from exc
            continue
        if refs:
            checks.append((row.id, _ReferenceCheck(
                "scratchpad measure", before, scratchpad_binding_sql(model.slug, rewritten), refs,
                owner=row.created_by,
            )))
        if changed:
            if not refs:
                raise _block_private_definition("scratchpad measure")
            updates.append((row, "expression", rewritten))

    for row in (await db.scalars(
        select(SavedQuery).where(SavedQuery.model_id == model.id).order_by(SavedQuery.id)
    )).all():
        try:
            if (row.query_type or "sql").lower() != "sql":
                if _contains_name(row.query_text, renames.affected_names):
                    raise ValueError("Unsupported saved query language")
                continue
            affected, has_wildcard = _affected_projection(row.query_text, renames, saved_query=True)
            if not affected and not has_wildcard:
                continue
            edits = set()
            rewritten, changed = (
                rewrite_semantic_sql(
                    row.query_text, renames.names, ambiguous_names=renames.ambiguous,
                    preserve_projection_names=True, model_slug=model.slug,
                    saved_query=True, matched_measure_names=edits,
                )
                if affected else (row.query_text, False)
            )
            refs = _reference_checks(affected, renames, edits)
        except (ValueError, errors.ParseError, errors.TokenError) as exc:
            raise _block_private_definition("saved query") from exc
        checks.append((row.id, _ReferenceCheck(
            "saved query", row.query_text, rewritten, refs,
            owner=None if row.is_shared else row.created_by,
            check_wildcard_projection=has_wildcard,
        )))
        if changed:
            updates.append((row, "query_text", rewritten))
    return checks, updates


async def _owner_scopes(db, model_id, owner: str, tenant_id: str, personas):
    # Private library definitions store an owner identity, but no selected
    # session persona. Check every persona this local owner can use today.
    accounts = (await db.scalars(select(LocalUser).where(
        func.lower(LocalUser.email) == owner.lower(), LocalUser.is_active.is_(True),
    ).limit(2))).all()
    if len(accounts) != 1 or accounts[0].auth_source != "local":
        return ()
    account = accounts[0]
    user = CurrentUser(
        user_id=account.email, email=account.email, tenant_id=tenant_id, role=account.role,
        account_id=account.id, token_version=account.token_version,
    )
    scopes = {}
    with persona_read_memo():
        for requested in (None, *personas):
            try:
                persona = await resolve_effective_persona(
                    db, current_user=user, model_id=model_id, requested_persona_id=requested,
                )
            except HTTPException as exc:
                if exc.status_code not in {403, 404}:
                    raise
            else:
                scopes[persona.id if persona is not None else None] = None
    caller = WorkloadCaller.from_user(user)
    principal = Principal.from_current_user(user)
    return tuple((caller, principal, persona_id) for persona_id in scopes)


@dataclass(frozen=True)
class MeasureRenameCheck:
    before: WorkloadBindRequest
    after: WorkloadBindRequest
    inventory: list[tuple[str | UUID, _ReferenceCheck]]
    refusals: list[_ReferenceCheck]
    restoring: bool

    @property
    def callers(self) -> dict[str, WorkloadCaller]:
        return {query.caller.model_dump_json(): query.caller for query in self.before.queries}

    async def probe(self, tenant_id: str, governance: dict) -> None:
        policy = {"rename_governance_digest": workload_governance_digest(governance)}
        try:
            before = await probe_recorded_workloads(tenant_id, self.before.model_copy(update=policy))
            after = await probe_recorded_workloads(tenant_id, self.after.model_copy(update=policy))
        except (httpx.HTTPError, ValueError) as exc:
            if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code == 409:
                raise HTTPException(status_code=409, detail=(
                    "Access policies changed while checking the measure rename. Retry publication."
                )) from exc
            raise HTTPException(status_code=503, detail=(
                "Cannot verify dependent definitions for the measure rename. Retry publication."
            )) from exc
        for check, old_ok, new_ok, old_id, new_id in zip(
            self.refusals, before.verdicts, after.verdicts,
            before.binding_identities, after.binding_identities, strict=True,
        ):
            if (
                check.check_wildcard_projection
                and not check.references
                and not old_ok and not new_ok
                and old_id == WILDCARD_PERSONA_DENIED_IDENTITY
                and new_id == WILDCARD_PERSONA_DENIED_IDENTITY
            ):
                continue
            if not old_ok or not new_ok or old_id is None or new_id != old_id:
                raise check.refusal()


async def prepare_measure_rename(
    db, model, selected: ModelVersion, snapshot: dict, current_user, *, restoring: bool = False,
) -> MeasureRenameCheck | None:
    previous = await previous_measure_version(db, model)
    if previous is None:
        return None
    renames = _MeasureRenames.between(previous.snapshot_json, snapshot)
    if not renames.names:
        return None
    inventory, _ = await _rename_inventory(
        db, model, previous.snapshot_json, snapshot, renames, restoring=restoring,
    )
    before_queries, after_queries, checks = [], [], []
    if inventory:
        personas = (await db.scalars(
            select(Persona.id).where(Persona.model_id == model.id).order_by(Persona.id)
        )).all()
        publisher = WorkloadCaller.from_user(current_user)
        principal = Principal.from_current_user(current_user)
        public_scopes = tuple((publisher, principal, pid) for pid in (None, *personas))
        private_scopes = {}
        group_ids = {
            str(group["id"]) for version in (previous.snapshot_json, snapshot)
            for group in version.get("fact_groups") or []
        }
        groups = (None, *sorted(group_ids)) if len(group_ids) > 1 else (None,)
        for _, check in inventory:
            if check.owner is None:
                scopes = public_scopes
            else:
                if check.owner not in private_scopes:
                    private_scopes[check.owner] = await _owner_scopes(
                        db, model.id, check.owner, current_user.tenant_id, personas,
                    )
                scopes = private_scopes[check.owner]
            if not scopes:
                raise check.refusal()
            for caller, principal, persona_id in scopes:
                for group_id in groups:
                    before_query = RecordedWorkload(
                        query=check.before, caller=caller, principal=principal, persona_id=persona_id,
                        fact_group_id=group_id, check_public_persona=check.owner is None,
                        rename_references=[old for old, _ in check.references],
                        check_wildcard_projection=check.check_wildcard_projection,
                    )
                    before_queries.append(before_query)
                    after_queries.append(before_query.model_copy(update={
                        "query": check.after, "rename_references": [new for _, new in check.references],
                    }))
                    checks.append(check)
    request = WorkloadBindRequest(
        model_id=model.id, version_id=previous.id, deploy_epoch=model.deploy_epoch or 0,
        snapshot=previous.snapshot_json, include_binding_identities=True, queries=before_queries,
    )
    after = request.model_copy(update={
        "version_id": selected.id, "deploy_epoch": request.deploy_epoch + 1, "snapshot": snapshot,
        "queries": after_queries,
    })
    return MeasureRenameCheck(request, after, inventory, checks, restoring)


async def carry_measure_references_at_publication(
    db, model, previous_version: ModelVersion | None, selected_version: ModelVersion,
    *, had_publication: bool, rename_check: MeasureRenameCheck | None,
) -> None:
    """Apply only the verified edits in the publication transaction."""
    selected = selected_version.snapshot_json
    if previous_version is None:
        # A first publication has no previous binding to reconcile.
        if had_publication and (
            selected.get("named_queries") or await db.scalar(select(
                exists().where(ScratchpadMeasure.model_id == model.id)
                | exists().where(SavedQuery.model_id == model.id)
                | exists().where(NamedQuery.model_id == model.id)
            ))
        ):
            raise HTTPException(status_code=409, detail=(
                "Cannot verify measure references because the previous published definition "
                "is unavailable. Back up and remove dependent saved queries, Named Queries, "
                "and scratchpad measures before publishing."
            ))
        return
    previous = previous_version.snapshot_json
    renames = _MeasureRenames.between(previous, selected)
    if not renames.names:
        return
    if rename_check is None:
        raise HTTPException(status_code=409, detail="The model changed while checking the measure rename. Retry publication.")

    checked_definition = rename_check.after.snapshot
    selected_definition = selected
    if rename_check.restoring:
        # Revert records current named-set approval after the definition check.
        checked_definition = {key: value for key, value in checked_definition.items() if key != REVERT_CERTIFICATION_KEY}
        selected_definition = {key: value for key, value in selected.items() if key != REVERT_CERTIFICATION_KEY}
    if (
        rename_check.before.version_id != previous_version.id
        or rename_check.before.deploy_epoch + 1 != model.deploy_epoch
        or rename_check.before.snapshot != previous
        or checked_definition != selected_definition
    ):
        raise HTTPException(status_code=409, detail="The model changed while checking the measure rename. Retry publication.")
    inventory, updates = await _rename_inventory(
        db, model, previous, selected, renames, restoring=rename_check.restoring,
    )
    if rename_check.inventory != inventory:
        raise HTTPException(status_code=409, detail=(
            "Dependent definitions changed while checking the measure rename. Retry publication."
        ))

    if any(isinstance(row, NamedQuery) for row, _, _ in updates):
        selected_measures = {
            str(row["id"]): row["name"] for row in selected.get("measures") or []
            if row.get("name") in renames.names.values()
        }
        draft_measures = {str(measure_id): name for measure_id, name in (await db.execute(
            select(Measure.id, Measure.name).where(
                Measure.model_id == model.id, Measure.id.in_([UUID(measure_id) for measure_id in selected_measures]),
            )
        )).all()}
        if draft_measures != selected_measures:
            raise HTTPException(status_code=409, detail=(
                "Cannot carry affected Named Queries into the current draft because it "
                "has different measure names. Save and publish the current draft."
            ))
    for row, field, definition in updates:
        setattr(row, field, definition)
