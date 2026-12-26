"""
Join CRUD routes.
"""
from __future__ import annotations

from types import SimpleNamespace
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy import and_, or_, select

from shared.db.models import Join, ModelColumn, ModelTable, UserDefinedAttribute
from shared.db.session import get_tenant_db
from shared.schemas.pydantic_models import (
    JoinCreate,
    JoinKeyPair,
    JoinResponse,
    JoinUpdate,
    coerce_population_participation,
    coerce_population_participation_source,
)
from shared.semantic.graph_order import is_fact_table
from shared.semantic.join_keyword import normalise_join_type
from shared.semantic.join_predicate import (
    JoinPredicateGraph,
    refuse_duplicate_relationship,
    relationship_identity,
)
from shared.type_family import OTHER, resolve_source_scalar_type, scalar_family
from src.api._column_helpers import (
    JoinColumnProof,
    SourceColumns,
    discover_join_column,
    join_definition_changed,
    lock_discovery_connections,
    registered_table_connection_type,
    resolve_join_column,
)
from src.api._model_lock import acquire_model_definition_lock
from src.api._scope import ensure_model_in_project, scoped_select
from src.auth.middleware import CurrentUser, forbid_embed_user
from src.auth.rbac import require_role
from src.auth.forwarding import forward_user_token
from src.dependencies.guard import evaluate_delete_impact

router = APIRouter(
    prefix="/projects/{project_id}/models/{model_id}/joins", tags=["joins"]
)


async def _build_join_response(
    db,
    join: Join,
    *,
    project_id: UUID,
    table_cache: dict[UUID, tuple[ModelTable | None, str | None]] | None = None,
    predicate_graph: JoinPredicateGraph | None = None,
) -> JoinResponse:
    """Build the one authoritative join response, including type warnings."""
    left_col = (await db.execute(
        scoped_select(ModelColumn, model_id=join.model_id, project_id=project_id)
        .where(ModelColumn.id == join.left_column_id)
    )).scalars().one_or_none()
    right_col = (await db.execute(
        scoped_select(ModelColumn, model_id=join.model_id, project_id=project_id)
        .where(ModelColumn.id == join.right_column_id)
    )).scalars().one_or_none()
    warnings: list[str] | None = None
    key_pair_labels = []
    key_pairs = getattr(join, "key_pairs", None)
    if key_pairs is not None:
        graph = predicate_graph or await _join_predicate_graph(db, project_id=project_id, model_id=join.model_id)
        try:
            key_pair_labels = [f"{left.name} = {right.name}" for left, right in graph.resolve(join)]
        except ValueError:
            warnings = ["A key definition is missing or invalid. Edit this join before deploying the model."]
    if left_col and right_col:
        cache = table_cache if table_cache is not None else {}
        for table_id in (join.left_table_id, join.right_table_id):
            if table_id not in cache:
                table = (await db.execute(
                    scoped_select(ModelTable, model_id=join.model_id, project_id=project_id)
                    .where(ModelTable.id == table_id)
                )).scalars().one_or_none()
                cache[table_id] = table, (
                    await registered_table_connection_type(db, table, project_id=project_id) if table else None
                )
        left_table, left_connector = cache[join.left_table_id]
        right_table, right_connector = cache[join.right_table_id]
        if left_table and right_table:
            mismatch = _check_join_type_mismatch(
                left_col,
                right_col,
                left_table,
                right_table,
                left_col.column_name,
                right_col.column_name,
                left_connector=left_connector,
                right_connector=right_connector,
            )
            warnings = mismatch or None
    return JoinResponse(
        id=join.id,
        model_id=join.model_id,
        left_table_id=join.left_table_id,
        right_table_id=join.right_table_id,
        join_type=normalise_join_type(join.join_type) or join.join_type,
        cardinality=join.cardinality,
        # Bug-8615 G1: coerced on READ so a row written before the field
        # existed, or one carrying a value from a hand-edited bundle, cannot
        # make the joins list 500.
        population_participation=coerce_population_participation(
            join.population_participation
        ),
        population_participation_source=coerce_population_participation_source(
            getattr(join, "population_participation_source", None)
        ),
        left_column_id=join.left_column_id,
        right_column_id=join.right_column_id,
        key_pairs=key_pairs,
        key_pair_labels=key_pair_labels,
        left_column_name=left_col.column_name if left_col else None,
        right_column_name=right_col.column_name if right_col else None,
        created_at=join.created_at,
        warnings=warnings,
    )


async def _auto_hide_dim_join_key(
    db,
    left_table: ModelTable,
    right_table: ModelTable,
    left_col: ModelColumn,
    right_col: ModelColumn,
) -> None:
    """Hide the dimension-side join key column when a join is created.

    Only acts on fact-to-dimension joins.  Skips columns already managed
    by the user (hidden_reason='user').
    """
    dim_col: ModelColumn | None = None
    if is_fact_table(left_table) and right_table.table_type.startswith("dim_"):
        dim_col = right_col
    elif is_fact_table(right_table) and left_table.table_type.startswith("dim_"):
        dim_col = left_col

    if dim_col is None:
        return
    if dim_col.hidden_reason == "user":
        return

    dim_col.is_hidden = True
    dim_col.hidden_reason = "join"
    await db.flush()


async def _auto_unhide_dim_join_key(
    db,
    model_id,
    left_table: ModelTable,
    right_table: ModelTable,
    left_col: ModelColumn,
    right_col: ModelColumn,
    excluded_join_id=None,
) -> None:
    """Unhide the dimension-side join key when the last join referencing it
    is removed.

    Skips columns hidden by the user (hidden_reason='user') or columns
    that are still referenced by another join.
    """
    dim_col: ModelColumn | None = None
    if is_fact_table(left_table) and right_table.table_type.startswith("dim_"):
        dim_col = right_col
    elif is_fact_table(right_table) and left_table.table_type.startswith("dim_"):
        dim_col = left_col

    if dim_col is None:
        return
    if dim_col.hidden_reason != "join":
        return

    # Check if any other join still references this column
    other_joins = (
        await db.execute(
            select(Join).where(
                Join.model_id == model_id,
                (Join.left_column_id == dim_col.id)
                | (Join.right_column_id == dim_col.id),
                *([Join.id != excluded_join_id] if excluded_join_id else []),
            )
        )
    ).scalars().all()

    if len(other_joins) > 0:
        return

    dim_col.is_hidden = False
    dim_col.hidden_reason = None
    await db.flush()


async def discover_join_keys(
    db, *, project_id: UUID, model_id: UUID, bearer: str,
    left: tuple[UUID, str | None], right: tuple[UUID, str | None],
    source_columns: SourceColumns,
    new_left_alias: bool = False, new_right_alias: bool = False,
) -> tuple[JoinColumnProof, JoinColumnProof]:
    left_proof = await discover_join_column(
        db, *left, project_id=project_id, model_id=model_id,
        field_name="left_table_id", bearer=bearer, source_columns=source_columns,
        for_new_alias=new_left_alias,
    )
    right_proof = await discover_join_column(
        db, *right, project_id=project_id, model_id=model_id,
        field_name="right_table_id", bearer=bearer, source_columns=source_columns,
        for_new_alias=new_right_alias,
    )
    return left_proof, right_proof


async def _validate_join_edit(db, model_id: UUID, join: Join) -> None:
    try:
        relationship_identity(join)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    matching_tables = select(Join).where(Join.model_id == model_id, or_(
        and_(Join.left_table_id == join.left_table_id, Join.right_table_id == join.right_table_id),
        and_(Join.left_table_id == join.right_table_id, Join.right_table_id == join.left_table_id),
    ))
    if join.id is not None:
        matching_tables = matching_tables.where(Join.id != join.id)
    matches = (await db.execute(matching_tables.execution_options(autoflush=False))).scalars().all()
    try:
        refuse_duplicate_relationship(join, matches)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


async def _join_predicate_graph(db, *, project_id: UUID, model_id: UUID) -> JoinPredicateGraph:
    tables, columns, attributes = [
        (await db.execute(scoped_select(entity, model_id=model_id, project_id=project_id)
                          .execution_options(autoflush=False))).scalars().all()
        for entity in (ModelTable, ModelColumn, UserDefinedAttribute)
    ]
    return JoinPredicateGraph(tables, columns, attributes)


# Keyed by side, calculated-key use, canonical table and column name, so a
# new alias's copied column matches the canonical column it was proven by.
KeyPairProofs = dict[tuple[str, bool, str, str], JoinColumnProof]


def _key_pair_reads(graph: JoinPredicateGraph, join) -> dict[tuple[str, bool, str, str], tuple[UUID, str]]:
    """Every source column an explicit predicate reads, resolved by the shared predicate graph."""
    if any(str(table_id) not in graph.tables for table_id in (join.left_table_id, join.right_table_id)):
        raise HTTPException(status_code=404, detail="One of the join tables was not found.")
    try:
        columns = graph.source_columns(join)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    reads = {}
    for side, calculated, column in columns:
        table = graph.tables[str(column.model_table_id)]
        canonical = table.alias_of_table_id or table.id
        reads[(side, calculated, str(canonical), column.column_name)] = (column.model_table_id, column.column_name)
    return reads


async def discover_key_pair_columns(
    db, *, project_id: UUID, model_id: UUID, bearer: str,
    left_table_id: UUID, right_table_id: UUID, pairs: list[JoinKeyPair],
    source_columns: SourceColumns, new_left_alias: bool = False, new_right_alias: bool = False,
) -> KeyPairProofs:
    """Prove each source column of explicit key pairs before taking the model lock.

    The same source discovery as a column-name join, applied to every physical
    key and to the physical columns each calculated key reads.
    """
    probe = SimpleNamespace(
        id=None, join_type=None, left_table_id=left_table_id, right_table_id=right_table_id,
        left_column_id=None, right_column_id=None, key_pairs=[pair.model_dump(mode="json") for pair in pairs],
    )
    if not (new_left_alias or new_right_alias):
        # A new alias stands in for its canonical table here, so only existing
        # occurrences can be compared before the alias exists.
        try:
            relationship_identity(probe)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
    graph = await _join_predicate_graph(db, project_id=project_id, model_id=model_id)
    new_alias = {"left": new_left_alias, "right": new_right_alias}
    proofs: KeyPairProofs = {}
    for key, (table_id, column_name) in _key_pair_reads(graph, probe).items():
        side, calculated = key[0], key[1]
        proofs[key] = await discover_join_column(
            db, table_id, column_name, project_id=project_id, model_id=model_id,
            field_name=f"{side}_table_id", bearer=bearer, source_columns=source_columns,
            for_new_alias=new_alias[side] and not calculated,
        )
    return proofs


async def _apply_key_pairs(
    db, *, project_id: UUID, join: Join, pairs: list[JoinKeyPair], proofs: KeyPairProofs,
) -> tuple[ModelTable, ModelTable, ModelColumn, ModelColumn] | None:
    graph = await _join_predicate_graph(db, project_id=project_id, model_id=join.model_id)
    join.left_column_id = join.right_column_id = None
    join.key_pairs = [pair.model_dump(mode="json") for pair in pairs]
    try:
        reads = _key_pair_reads(graph, join)
    except HTTPException as exc:
        # Discovery resolved this predicate before the lock.
        raise join_definition_changed() from exc
    if reads.keys() != proofs.keys():
        raise join_definition_changed()
    for key, (table_id, column_name) in reads.items():
        await resolve_join_column(
            db, table_id, column_name, model_id=join.model_id, project_id=project_id,
            field_name=f"{key[0]}_table_id", proof=proofs[key],
        )
    if len(pairs) == 1 and pairs[0].left.kind == pairs[0].right.kind == "physical":
        join.left_column_id, join.right_column_id = pairs[0].left.id, pairs[0].right.id
        join.key_pairs = None
        return (
            graph.tables[str(join.left_table_id)], graph.tables[str(join.right_table_id)],
            graph.columns[str(join.left_column_id)], graph.columns[str(join.right_column_id)],
        )
    return None


async def create_model_join(
    db, *, project_id: UUID, model_id: UUID, body: JoinCreate,
    proofs: tuple[JoinColumnProof, JoinColumnProof] | None,
    key_proofs: KeyPairProofs | None = None,
    population_from: Join | None = None,
) -> Join:
    """Add one Join without committing (caller holds model and connection locks).

    Shared by ``create_join`` and the fact-group assistant's one-transaction
    apply (Bug-10504), so both run the same checks. Column-name keys carry
    ``proofs``; explicit key pairs carry ``key_proofs``.
    """
    if (body.key_pairs is None) != (key_proofs is None) or (proofs is None) == (key_proofs is None):
        raise RuntimeError("A join's keys must be proven by source discovery before the model lock.")
    left_col = right_col = None
    physical_keys = None
    if proofs is not None:
        left_table, left_col = await resolve_join_column(
            db, body.left_table_id, body.left_column_name,
            model_id=model_id, project_id=project_id,
            field_name="left_table_id", proof=proofs[0],
        )
        right_table, right_col = await resolve_join_column(
            db, body.right_table_id, body.right_column_name,
            model_id=model_id, project_id=project_id,
            field_name="right_table_id", proof=proofs[1],
        )
        physical_keys = (left_table, right_table, left_col, right_col)

    # Pydantic applies the compatibility default to the request model, so
    # inspect the original field set to distinguish an omitted value from
    # an explicit modeller choice of the same token.
    participation = body.population_participation
    participation_source = "manual" if "population_participation" in body.model_fields_set else "default"
    if population_from is not None:
        participation = population_from.population_participation
        participation_source = population_from.population_participation_source
    j = Join(
        model_id=model_id,
        left_table_id=body.left_table_id,
        right_table_id=body.right_table_id,
        join_type=body.join_type,
        cardinality=body.cardinality,
        # Bug-8615 G1: the schema default is ``preserve_base_rows``, so a
        # caller that does not send this field creates exactly the join it
        # created before the field existed.
        population_participation=participation,
        population_participation_source=participation_source,
        left_column_id=left_col.id if left_col else None,
        right_column_id=right_col.id if right_col else None,
    )
    if body.key_pairs is not None:
        physical_keys = await _apply_key_pairs(
            db, project_id=project_id, join=j, pairs=body.key_pairs, proofs=key_proofs,
        )
    await _validate_join_edit(db, model_id, j)
    db.add(j)

    if physical_keys is not None:
        await _auto_hide_dim_join_key(db, *physical_keys)

    # Bug-13208: a join can make a table reachable again, so clear the
    # "unreachable" flags a delete (which also revalidates) may have set.
    from shared.semantic.model_validator import revalidate_model

    await db.flush()
    await revalidate_model(model_id, db, aggregates=False)

    return j


@router.post(
    "",
    response_model=JoinResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[require_role("modeler")],
)
async def create_join(
    project_id: UUID,
    model_id: UUID,
    body: JoinCreate,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> JoinResponse:
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(
            db, project_id=project_id, model_id=model_id,
        )
        proofs = key_proofs = None
        if body.key_pairs is not None:
            key_proofs = await discover_key_pair_columns(
                db, project_id=project_id, model_id=model_id,
                bearer=forward_user_token(current_user), source_columns={},
                left_table_id=body.left_table_id, right_table_id=body.right_table_id, pairs=body.key_pairs,
            )
        else:
            proofs = await discover_join_keys(
                db, project_id=project_id, model_id=model_id,
                bearer=forward_user_token(current_user), source_columns={},
                left=(body.left_table_id, body.left_column_name),
                right=(body.right_table_id, body.right_column_name),
            )
        db.expire_all()
        await acquire_model_definition_lock(db, model_id)  # Bug-7982 cross-family lock (read-modify-write: entity read UNDER lock)
        await lock_discovery_connections(
            db, project_id=project_id,
            revisions=(proof.connection_revision for proof in [*(proofs or ()), *(key_proofs or {}).values()]),
        )
        j = await create_model_join(
            db, project_id=project_id, model_id=model_id, body=body, proofs=proofs, key_proofs=key_proofs,
        )
        await db.commit()
        await db.refresh(j)
        return await _build_join_response(db, j, project_id=project_id)


@router.get("", response_model=list[JoinResponse], dependencies=[require_role("modeler")])
async def list_joins(
    project_id: UUID,
    model_id: UUID,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> list[JoinResponse]:
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(
            db, project_id=project_id, model_id=model_id,
        )
        result = await db.execute(
            select(Join).where(Join.model_id == model_id)
        )
        joins = result.scalars().all()
        table_cache: dict[UUID, tuple[ModelTable | None, str | None]] = {}
        predicate_graph = None
        if any(getattr(join, "key_pairs", None) is not None for join in joins):
            predicate_graph = await _join_predicate_graph(db, project_id=project_id, model_id=model_id)
        responses = []
        for join in joins:
            response = await _build_join_response(
                db, join, project_id=project_id, table_cache=table_cache, predicate_graph=predicate_graph,
            )
            responses.append(response)
        return responses


@router.get("/{join_id}", response_model=JoinResponse, dependencies=[require_role("modeler")])
async def get_join(
    project_id: UUID,
    model_id: UUID,
    join_id: UUID,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> JoinResponse:
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(
            db, project_id=project_id, model_id=model_id,
        )
        j = (await db.execute(
            scoped_select(Join, model_id=model_id, project_id=project_id)
            .where(Join.id == join_id)
        )).scalars().one_or_none()
        if j is None:
            raise HTTPException(status_code=404, detail="Join not found")
        return await _build_join_response(db, j, project_id=project_id)


async def _join_update_rows(db, *, project_id: UUID, model_id: UUID, join_id: UUID):
    j = (await db.execute(
        scoped_select(Join, model_id=model_id, project_id=project_id)
        .where(Join.id == join_id)
    )).scalars().one_or_none()
    if j is None:
        raise HTTPException(status_code=404, detail="Join not found")

    # Refuse stale or foreign stored references before mutating the join.
    left_table = (await db.execute(
        scoped_select(ModelTable, model_id=model_id, project_id=project_id)
        .where(ModelTable.id == j.left_table_id)
    )).scalars().one_or_none()
    right_table = (await db.execute(
        scoped_select(ModelTable, model_id=model_id, project_id=project_id)
        .where(ModelTable.id == j.right_table_id)
    )).scalars().one_or_none()
    if left_table is None or right_table is None:
        raise HTTPException(status_code=404, detail="Join not found")
    if getattr(j, "key_pairs", None) is not None:
        return j, left_table, right_table, None, None
    old_left_col = (await db.execute(
        scoped_select(ModelColumn, model_id=model_id, project_id=project_id)
        .where(ModelColumn.id == j.left_column_id)
    )).scalars().one_or_none()
    old_right_col = (await db.execute(
        scoped_select(ModelColumn, model_id=model_id, project_id=project_id)
        .where(ModelColumn.id == j.right_column_id)
    )).scalars().one_or_none()
    if old_left_col is None or old_right_col is None:
        raise HTTPException(status_code=404, detail="Join not found")

    return j, left_table, right_table, old_left_col, old_right_col


def _join_key_identity(join: Join, left: ModelColumn, right: ModelColumn) -> tuple:
    return (
        join.left_table_id, join.right_table_id, join.left_column_id, join.right_column_id,
        left.column_name if left else None, right.column_name if right else None,
        getattr(join, "key_pairs", None),
    )


@router.patch(
    "/{join_id}",
    response_model=JoinResponse,
    dependencies=[require_role("modeler")],
)
async def update_join(
    project_id: UUID,
    model_id: UUID,
    join_id: UUID,
    body: JoinUpdate,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> JoinResponse:
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(
            db, project_id=project_id, model_id=model_id,
        )
        data = body.model_dump(exclude_unset=True)
        proofs = key_proofs = None
        if body.key_pairs is not None:
            prior, *_ = await _join_update_rows(
                db, project_id=project_id, model_id=model_id, join_id=join_id,
            )
            key_proofs = await discover_key_pair_columns(
                db, project_id=project_id, model_id=model_id,
                bearer=forward_user_token(current_user), source_columns={},
                left_table_id=prior.left_table_id, right_table_id=prior.right_table_id, pairs=body.key_pairs,
            )
            db.expire_all()
        elif "left_column_name" in data or "right_column_name" in data:
            prior, _, _, left_col, right_col = await _join_update_rows(
                db, project_id=project_id, model_id=model_id, join_id=join_id,
            )
            if left_col is None or right_col is None:
                raise HTTPException(status_code=422, detail="Replace a compound or calculated join using key pairs.")
            prior_keys = _join_key_identity(prior, left_col, right_col)
            proofs = await discover_join_keys(
                db, project_id=project_id, model_id=model_id,
                bearer=forward_user_token(current_user), source_columns={},
                left=(prior.left_table_id, data.get("left_column_name", left_col.column_name)),
                right=(prior.right_table_id, data.get("right_column_name", right_col.column_name)),
            )
            db.expire_all()

        await acquire_model_definition_lock(db, model_id)
        await lock_discovery_connections(
            db, project_id=project_id,
            revisions=(proof.connection_revision for proof in [*(proofs or ()), *(key_proofs or {}).values()]),
        )
        try:
            j, left_table, right_table, old_left_col, old_right_col = await _join_update_rows(
                db, project_id=project_id, model_id=model_id, join_id=join_id,
            )
        except HTTPException as exc:
            if proofs is not None or key_proofs is not None:
                raise join_definition_changed() from exc
            raise
        if proofs is not None and _join_key_identity(j, old_left_col, old_right_col) != prior_keys:
            raise join_definition_changed()

        if "join_type" in data:
            j.join_type = data["join_type"]
        if "cardinality" in data:
            # Orthogonal to join_type (contract invariant 3): declaring the
            # cardinality never changes the rendered JOIN keyword.
            j.cardinality = data["cardinality"]
        if data.get("population_participation") is not None:
            # Bug-8615 G1. Orthogonal to BOTH fields above: it declares the
            # modeller's INTENT about the model's row population, and in this
            # phase nothing reads it at serve time (wiring is phase G3). An
            # explicit null is ignored rather than treated as "clear it" —
            # ``population_participation`` is NOT NULL and its four states are
            # all meaningful, so there is nothing to clear TO.
            j.population_participation = data["population_participation"]
            j.population_participation_source = "manual"
        if body.key_pairs is not None:
            from shared.semantic.model_validator import revalidate_model

            physical_keys = await _apply_key_pairs(
                db, project_id=project_id, join=j, pairs=body.key_pairs, proofs=key_proofs,
            )
            await _validate_join_edit(db, model_id, j)
            if old_left_col is not None and old_right_col is not None:
                await _auto_unhide_dim_join_key(
                    db, model_id, left_table, right_table,
                    old_left_col, old_right_col, excluded_join_id=join_id,
                )
            if physical_keys is not None:
                await _auto_hide_dim_join_key(db, *physical_keys)
            await db.flush()
            await revalidate_model(model_id, db, aggregates=False)
        elif proofs is not None:
            from shared.semantic.model_validator import revalidate_model

            _, new_left_col = await resolve_join_column(
                db, j.left_table_id, data.get("left_column_name", old_left_col.column_name),
                model_id=model_id, project_id=project_id, field_name="left_table_id",
                proof=proofs[0],
            )
            _, new_right_col = await resolve_join_column(
                db, j.right_table_id, data.get("right_column_name", old_right_col.column_name),
                model_id=model_id, project_id=project_id, field_name="right_table_id",
                proof=proofs[1],
            )
            j.left_column_id = new_left_col.id
            j.right_column_id = new_right_col.id
            await _validate_join_edit(db, model_id, j)
            # Unhide old dimension-side column, hide new one
            await _auto_unhide_dim_join_key(
                db, model_id, left_table, right_table,
                old_left_col, old_right_col, excluded_join_id=join_id,
            )
            await _auto_hide_dim_join_key(
                db, left_table, right_table, new_left_col, new_right_col,
            )

            await db.flush()
            await revalidate_model(model_id, db, aggregates=False)
        elif "join_type" in data:
            await _validate_join_edit(db, model_id, j)

        await db.commit()
        await db.refresh(j)

        return await _build_join_response(db, j, project_id=project_id)


async def delete_model_join(
    db, *, tenant_id: str, project_id: UUID, model_id: UUID, join_id: UUID,
    request: Request | None = None,
) -> None:
    """Delete one Join without committing (caller holds the model lock).

    Shared by ``delete_join`` and the fact-group assistant's one-transaction
    apply (Bug-10504).
    """
    from shared.semantic.model_validator import revalidate_model

    j, left_table, right_table, left_col, right_col = await _join_update_rows(
        db, project_id=project_id, model_id=model_id, join_id=join_id,
    )
    await evaluate_delete_impact(db, tenant_id, project_id, model_id, "relationship", join_id, request=request)

    await db.delete(j)
    await db.flush()

    if left_col is not None and right_col is not None:
        await _auto_unhide_dim_join_key(db, model_id, left_table, right_table, left_col, right_col)

    await revalidate_model(model_id, db, aggregates=False)


@router.delete(
    "/{join_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[require_role("modeler")],
)
async def delete_join(
    project_id: UUID,
    model_id: UUID,
    join_id: UUID,
    current_user: CurrentUser = Depends(forbid_embed_user),
    request: Request = None,
) -> None:
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(
            db, project_id=project_id, model_id=model_id,
        )
        await acquire_model_definition_lock(db, model_id)  # Bug-7982 cross-family lock (read-modify-write: entity read UNDER lock)
        await delete_model_join(
            db, tenant_id=current_user.tenant_id, project_id=project_id,
            model_id=model_id, join_id=join_id, request=request,
        )
        await db.commit()


def _check_join_type_mismatch(
    left_col: ModelColumn,
    right_col: ModelColumn,
    left_table: ModelTable,
    right_table: ModelTable,
    left_name: str,
    right_name: str,
    *,
    left_connector: str | None = None,
    right_connector: str | None = None,
) -> list[str]:
    """Return warnings when join columns have incompatible data types.

    A declaration means what its own source says it means: TIMESTAMP is a row
    version on SQL Server, and a point in time elsewhere.
    """
    lt = (left_col.data_type or "").strip().upper()
    rt = (right_col.data_type or "").strip().upper()
    if not lt or not rt:
        return []
    left_type = resolve_source_scalar_type(lt, left_connector)
    right_type = resolve_source_scalar_type(rt, right_connector)
    if left_type.casefold() == right_type.casefold():
        return []
    family = scalar_family(left_type)
    if family != OTHER and family == scalar_family(right_type):
        return []
    return [
        f"Column type mismatch: {left_name} ({lt}) vs {right_name} ({rt}). "
        "Equality joins between different data types may produce unexpected results "
        f"or zero rows. Use source columns of matching types on "
        f"{left_table.physical_name} and {right_table.physical_name}."
    ]
