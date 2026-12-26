"""Fact-group and path assistant API (revival plan Lane 3a, D1).

  GET  /projects/{p}/models/{m}/fact-group-assistant             items for the draft model
  POST /projects/{p}/models/{m}/fact-group-assistant/decisions   record an applied option
  POST /projects/{p}/models/{m}/fact-group-assistant/apply       apply an option, all or nothing
  POST /projects/{p}/models/{m}/fact-group-assistant/preview     one path pair, member by member

The analysis is ``shared.semantic.fact_group_assistant`` over the draft (live)
model, so the modeller sees items as they edit; path proofs are the last deploy's
``join_path_checks``, matched by pair key (a changed path is a new pair with no
proof). An option is applied by ``/apply`` (Bug-10504): the editor sends the
writes the option needs and they run in ONE transaction under the model
definition lock, through the same table, join and fact-group helpers as the
per-object routes, with the acceptance recorded in that transaction. Any
failure rolls everything back and names the failed write. The analysis itself
never edits the model. The preview runs through the query router's ``/introspect``, the audited,
modeller-only modelling surface (decision 4.4c, Bug-9896).
"""
from __future__ import annotations

import json
from typing import Any
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field, ValidationError
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import selectinload

from shared.db.models import (
    FactGroup,
    Join,
    JoinPathCheck,
    Measure,
    ModelAssistantDecision,
    ModelColumn,
    ModelTable,
    UserDefinedAttribute,
)
from shared.db.session import get_tenant_db
from shared.schemas.pydantic_models import (
    AssistantApplyError,
    AssistantApplyRequest,
    AssistantApplyResponse,
    AssistantCreateFactGroup,
    AssistantCreateJoin,
    AssistantCreateTableAlias,
    AssistantDecisionCreate,
    AssistantDecisionResponse,
    AssistantDeleteFactGroup,
    AssistantDeleteJoin,
    AssistantUpdateFactGroup,
    FactGroupCreate,
    FactGroupUpdate,
    JoinCreate,
)
from shared.semantic.fact_group_assistant import analyse_fact_groups, item_payload
from shared.semantic.join_path_validator import (
    AnchorWithoutKeyError,
    build_path_preview_sql,
    build_path_proof_sql,
    path_graph_from_snapshot,
)
from shared.semantic.model_validator import revalidate_model
from src.api._model_lock import acquire_model_definition_lock
from src.api._scope import ensure_model_in_project, scoped_select
from src.api.fact_groups import (
    _integrity_conflict,
    create_fact_group_rows,
    delete_fact_group_row,
    update_fact_group_rows,
    validate_single_fact_group_membership,
)
from src.api._column_helpers import JoinColumnProof, SourceColumns, lock_discovery_connections
from src.api.joins import (
    KeyPairProofs, create_model_join, delete_model_join, discover_join_keys, discover_key_pair_columns,
)
from src.api.table_preview import (
    _extract_bearer,
    _introspect_via_router,
    _resolve_table_context,
    _serialize_value,
)
from src.auth.middleware import CurrentUser, forbid_embed_user
from src.auth.forwarding import forward_user_token
from src.api.tables import create_model_table
from src.auth.rbac import require_role

router = APIRouter(
    prefix="/projects/{project_id}/models/{model_id}/fact-group-assistant",
    tags=["fact-group-assistant"],
)

PREVIEW_ROW_LIMIT = 20


class AssistantResponse(BaseModel):
    items: list[dict[str, Any]]
    blocking: int
    decisions: list[AssistantDecisionResponse]


class PreviewRequest(BaseModel):
    item_key: str = Field(min_length=1, max_length=64)
    pair_key: str = Field(min_length=1, max_length=64)


class PreviewResponse(BaseModel):
    target_table_id: str
    totals: dict[str, Any]
    rows: list[dict[str, Any]]
    columns: list[str]


def _as_dict(row: Any, fields: tuple[str, ...]) -> dict[str, Any]:
    return {name: getattr(row, name, None) for name in fields}


async def _draft_graph(db, model_id: UUID) -> dict[str, Any]:
    """The draft model in the snapshot shape the assistant and the proof read."""
    tables = (await db.execute(select(ModelTable).where(ModelTable.model_id == model_id))).scalars().all()
    table_ids = [t.id for t in tables]
    columns = (
        await db.execute(select(ModelColumn).where(ModelColumn.model_table_id.in_(table_ids)))
    ).scalars().all() if table_ids else []
    joins = (await db.execute(select(Join).where(Join.model_id == model_id))).scalars().all()
    attributes = (await db.execute(select(UserDefinedAttribute).where(
        UserDefinedAttribute.model_id == model_id,
    ))).scalars().all() if any(getattr(join, "key_pairs", None) is not None for join in joins) else []
    measures = (await db.execute(select(Measure).where(Measure.model_id == model_id))).scalars().all()
    groups = (
        await db.execute(
            select(FactGroup)
            .where(FactGroup.model_id == model_id)
            .options(selectinload(FactGroup.table_bindings))
        )
    ).scalars().all()
    return {
        "tables": [
            _as_dict(t, ("id", "model_id", "source_id", "table_type", "alias_of_table_id", "physical_name", "alias", "display_name"))
            for t in tables
        ],
        "columns": [
            _as_dict(c, ("id", "model_table_id", "column_name", "is_primary_key", "data_type", "drift_removed"))
            for c in columns
        ],
        "joins": [
            _as_dict(j, ("id", "left_table_id", "right_table_id", "left_column_id",
                         "right_column_id", "cardinality", "join_type", "key_pairs"))
            for j in joins
        ],
        "user_defined_attributes": [
            _as_dict(a, ("id", "table_id", "name", "expression", "output_data_type", "validated", "validation_error"))
            for a in attributes
        ],
        "measures": [_as_dict(m, ("id", "default_agg", "source_column_id")) for m in measures],
        "fact_groups": [
            {
                "id": g.id,
                "name": g.name,
                "table_bindings": [{"model_table_id": b.model_table_id} for b in g.table_bindings],
            }
            for g in groups
        ],
    }


def _stringify(graph: dict[str, Any]) -> dict[str, Any]:
    """Snapshot-style ids: every UUID as a string, as the deployed snapshot has them."""
    def conv(value: Any) -> Any:
        if isinstance(value, UUID):
            return str(value)
        if isinstance(value, dict):
            return {k: conv(v) for k, v in value.items()}
        if isinstance(value, list):
            return [conv(v) for v in value]
        return value
    return conv(graph)


async def _items_and_proofs(db, model_id: UUID):
    graph = _stringify(await _draft_graph(db, model_id))
    items = analyse_fact_groups(graph["tables"], graph["joins"], graph["fact_groups"])
    checks = (
        await db.execute(select(JoinPathCheck).where(JoinPathCheck.model_id == model_id))
    ).scalars().all()
    return graph, items, {c.pair_key: c for c in checks}


def _decision_response(row: ModelAssistantDecision) -> AssistantDecisionResponse:
    return AssistantDecisionResponse(
        id=row.id,
        item_key=row.item_key,
        item_kind=row.item_kind,
        option_code=row.option_code,
        option=row.option or {},
        evidence=row.evidence or {},
        decided_by=row.decided_by,
        decided_at=row.decided_at.isoformat() if row.decided_at else None,
    )


@router.get("", response_model=AssistantResponse, dependencies=[require_role("modeler")])
async def get_fact_group_assistant(
    project_id: UUID,
    model_id: UUID,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> AssistantResponse:
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        _graph, items, proofs = await _items_and_proofs(db, model_id)
        payloads = [item_payload(item, proofs) for item in items]
        decisions = (
            await db.execute(
                select(ModelAssistantDecision)
                .where(ModelAssistantDecision.model_id == model_id)
                .order_by(ModelAssistantDecision.decided_at.desc())
                .limit(50)
            )
        ).scalars().all()
        return AssistantResponse(
            items=payloads,
            blocking=sum(1 for p in payloads if p["blocking"]),
            decisions=[_decision_response(d) for d in decisions],
        )
    raise HTTPException(status_code=500, detail="tenant database session unavailable")


@router.post(
    "/decisions",
    response_model=AssistantDecisionResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[require_role("modeler")],
)
async def record_fact_group_assistant_decision(
    project_id: UUID,
    model_id: UUID,
    body: AssistantDecisionCreate,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> AssistantDecisionResponse:
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        row = ModelAssistantDecision(
            model_id=model_id,
            item_key=body.item_key,
            item_kind=body.item_kind,
            option_code=body.option_code,
            option=body.option,
            evidence=body.evidence,
            decided_by=current_user.email,
        )
        db.add(row)
        await db.commit()
        await db.refresh(row)
        return _decision_response(row)
    raise HTTPException(status_code=500, detail="tenant database session unavailable")


# ---------------------------------------------------------------------------
# Bug-10504: apply one option in one transaction
# ---------------------------------------------------------------------------


def _reason(detail: Any) -> str:
    """The human reason inside a step's HTTPException detail."""
    if isinstance(detail, str):
        return detail
    if isinstance(detail, dict):
        for key in ("message", "detail", "error"):
            if isinstance(detail.get(key), str):
                return detail[key]
    if isinstance(detail, list):
        return "; ".join(str(d.get("msg", d)) if isinstance(d, dict) else str(d) for d in detail)
    return json.dumps(detail, default=str)


class _StepFailed(Exception):
    def __init__(self, status_code: int, reason: str):
        super().__init__(reason)
        self.status_code = status_code
        self.reason = reason


def _resolve(ref: UUID | str, created: dict[str, ModelTable] | dict[str, UUID]) -> UUID:
    if isinstance(ref, UUID):
        return ref
    table = created.get(ref)
    if table is None:
        raise _StepFailed(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            f"It refers to table {ref}, which no earlier step of this option creates.",
        )
    return table if isinstance(table, UUID) else table.id


class _Names:
    """Display names for the error message, read only inside this model."""

    def __init__(self, db, model_id: UUID, created: dict[str, ModelTable]):
        self.db, self.model_id, self.created = db, model_id, created

    @staticmethod
    def _table_name(table: ModelTable) -> str:
        return table.display_name or table.alias or str(table.id)

    async def table(self, ref: UUID | str) -> str:
        if not isinstance(ref, UUID):
            created = self.created.get(ref)
            return self._table_name(created) if created is not None else ref
        row = await self.db.get(ModelTable, ref)
        return self._table_name(row) if row is not None and row.model_id == self.model_id else str(ref)

    async def join(self, join_id: UUID) -> str:
        row = await self.db.get(Join, join_id)
        if row is None or row.model_id != self.model_id:
            return str(join_id)
        return f"{await self.table(row.left_table_id)} -> {await self.table(row.right_table_id)}"

    async def group(self, group_id: UUID) -> str:
        row = await self.db.get(FactGroup, group_id)
        return row.name if row is not None and row.model_id == self.model_id else str(group_id)


async def _describe(names: _Names, operation) -> str:
    if isinstance(operation, AssistantCreateTableAlias):
        return operation.table.display_name or await names.table(operation.table.alias_of_table_id or operation.ref)
    if isinstance(operation, AssistantCreateJoin):
        join = operation.join
        return (
            f"{await names.table(join.left_table_id)} -> {await names.table(join.right_table_id)}"
            f" ({join.left_column_name} = {join.right_column_name})"
        )
    if isinstance(operation, AssistantDeleteJoin):
        return await names.join(operation.join_id)
    if isinstance(operation, AssistantCreateFactGroup):
        return operation.name
    return await names.group(operation.group_id)


async def _run_step(
    db, *, tenant_id: str, project_id: UUID, model_id: UUID, operation, created: dict[str, ModelTable],
    join_proofs: dict[int, tuple[JoinColumnProof, JoinColumnProof] | KeyPairProofs], index: int,
) -> None:
    """One write, through the same helper its per-object route uses."""
    if isinstance(operation, AssistantCreateTableAlias):
        created[operation.ref] = await create_model_table(
            db, project_id=project_id, model_id=model_id,
            source_id=operation.source_id, body=operation.table,
        )
    elif isinstance(operation, AssistantCreateJoin):
        data = operation.join.model_dump(exclude_unset=True)
        data["left_table_id"] = _resolve(operation.join.left_table_id, created)
        data["right_table_id"] = _resolve(operation.join.right_table_id, created)
        for side in ("left", "right"):
            reference = getattr(operation.join, f"{side}_table_id")
            if not isinstance(reference, str) or not data.get("key_pairs"):
                continue
            pairs = [pair[side] for pair in data["key_pairs"] if pair[side]["kind"] == "physical"]
            ids = {operand["id"] for operand in pairs}
            copies = (await db.execute(
                select(ModelColumn).where(
                    ModelColumn.model_table_id == data[f"{side}_table_id"],
                    ModelColumn.alias_of_column_id.in_(ids),
                )
            )).scalars().all() if ids else []
            copies_by_source = {column.alias_of_column_id: column.id for column in copies}
            for operand in pairs:
                if operand["id"] not in copies_by_source:
                    raise HTTPException(status_code=422, detail="The new table alias does not have a copy of a join key.")
                operand["id"] = copies_by_source[operand["id"]]
        population_from = None
        if operation.copy_population_from_join_id is not None:
            if "population_participation" in data:
                raise HTTPException(status_code=422, detail="Choose a population role or copy it from a join.")
            population_from = await db.scalar(
                scoped_select(Join, model_id=model_id, project_id=project_id)
                .where(Join.id == operation.copy_population_from_join_id)
            )
            if population_from is None:
                raise HTTPException(status_code=404, detail="The original join could not be found.")
        proofs = join_proofs.get(index)
        await create_model_join(
            db, project_id=project_id, model_id=model_id, body=JoinCreate(**data),
            proofs=None if isinstance(proofs, dict) else proofs,
            key_proofs=proofs if isinstance(proofs, dict) else None,
            population_from=population_from,
        )
    elif isinstance(operation, AssistantDeleteJoin):
        await delete_model_join(
            db, tenant_id=tenant_id, project_id=project_id, model_id=model_id, join_id=operation.join_id,
        )
    elif isinstance(operation, AssistantCreateFactGroup):
        body = FactGroupCreate(
            name=operation.name,
            table_bindings=[{"model_table_id": _resolve(b.model_table_id, created)} for b in operation.table_bindings],
        )
        await create_fact_group_rows(db, project_id=project_id, model_id=model_id, body=body)
    elif isinstance(operation, AssistantUpdateFactGroup):
        body = FactGroupUpdate(
            table_bindings=[{"model_table_id": _resolve(b.model_table_id, created)} for b in operation.table_bindings],
        )
        await update_fact_group_rows(
            db, project_id=project_id, model_id=model_id, group_id=operation.group_id, body=body,
        )
    elif isinstance(operation, AssistantDeleteFactGroup):
        await delete_fact_group_row(
            db, project_id=project_id, model_id=model_id, group_id=operation.group_id,
            confirmed_binding_ids=operation.confirmed_binding_ids,
        )
    # Surface a constraint failure at the step that caused it.
    await db.flush()


async def _discover_option_join_keys(db, *, project_id: UUID, model_id: UUID, operations, bearer: str):
    """Verify existing keys, using the canonical registration for a new alias."""
    aliases: dict[str, UUID] = {}
    proofs: dict[int, tuple[JoinColumnProof, JoinColumnProof] | KeyPairProofs] = {}
    source_columns: SourceColumns = {}
    for index, operation in enumerate(operations, start=1):
        if isinstance(operation, AssistantCreateTableAlias) and operation.table.alias_of_table_id is not None:
            aliases[operation.ref] = operation.table.alias_of_table_id
        elif isinstance(operation, AssistantCreateJoin):
            join = operation.join
            new_alias = {
                "new_left_alias": isinstance(join.left_table_id, str),
                "new_right_alias": isinstance(join.right_table_id, str),
            }
            try:
                if join.key_pairs is not None:
                    proofs[index] = await discover_key_pair_columns(
                        db, project_id=project_id, model_id=model_id, bearer=bearer,
                        left_table_id=_resolve(join.left_table_id, aliases),
                        right_table_id=_resolve(join.right_table_id, aliases),
                        pairs=join.key_pairs, source_columns=source_columns, **new_alias,
                    )
                else:
                    proofs[index] = await discover_join_keys(
                        db, project_id=project_id, model_id=model_id, bearer=bearer,
                        left=(_resolve(join.left_table_id, aliases), join.left_column_name),
                        right=(_resolve(join.right_table_id, aliases), join.right_column_name),
                        source_columns=source_columns, **new_alias,
                    )
            except (HTTPException, _StepFailed) as exc:
                # Preserve the transaction's ordered step errors. An earlier
                # write might fail before the join with failed discovery.
                return proofs, (index, exc)
    return proofs, None


@router.post(
    "/apply",
    response_model=AssistantApplyResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[require_role("modeler")],
    responses={
        404: {"model": AssistantApplyError},
        409: {"model": AssistantApplyError},
        422: {"model": AssistantApplyError},
    },
)
async def apply_fact_group_assistant_option(
    project_id: UUID,
    model_id: UUID,
    body: AssistantApplyRequest,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> AssistantApplyResponse:
    """Apply every write of one assistant option, all or nothing.

    On failure nothing is saved and ``detail`` is an ``AssistantApplyError``
    naming the failed write, its objects and the reason.
    """
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        join_proofs, discovery_failure = await _discover_option_join_keys(
            db, project_id=project_id, model_id=model_id, operations=body.operations,
            bearer=forward_user_token(current_user),
        )
        db.expire_all()
        await acquire_model_definition_lock(db, model_id)
        await lock_discovery_connections(
            db, project_id=project_id,
            revisions=(
                proof.connection_revision for proofs in join_proofs.values()
                for proof in (proofs.values() if isinstance(proofs, dict) else proofs)
            ),
        )
        created: dict[str, ModelTable] = {}
        names = _Names(db, model_id, created)
        # The acceptance record is the last step of the same transaction.
        step_count = len(body.operations) + 1
        groups_changed = any(isinstance(operation, (
            AssistantCreateFactGroup, AssistantUpdateFactGroup, AssistantDeleteFactGroup,
        )) for operation in body.operations)
        for index, operation in enumerate([*body.operations, None], start=1):
            op_name = operation.op if operation is not None else "record_decision"
            target = await _describe(names, operation) if operation is not None else body.decision.option_code
            binding_ids = None
            try:
                if operation is None:
                    if groups_changed:
                        await validate_single_fact_group_membership(db, model_id)
                        await revalidate_model(model_id, db, aggregates=False)
                    row = ModelAssistantDecision(
                        model_id=model_id,
                        item_key=body.decision.item_key,
                        item_kind=body.decision.item_kind,
                        option_code=body.decision.option_code,
                        option=body.decision.option,
                        evidence=body.decision.evidence,
                        decided_by=current_user.email,
                    )
                    db.add(row)
                    await db.flush()
                else:
                    if discovery_failure is not None and discovery_failure[0] == index:
                        raise discovery_failure[1]
                    await _run_step(
                        db, tenant_id=current_user.tenant_id, project_id=project_id, model_id=model_id,
                        operation=operation,
                        created=created, join_proofs=join_proofs, index=index,
                    )
                continue
            except _StepFailed as exc:
                failure = (exc.status_code, exc.reason)
            except HTTPException as exc:
                failure = (exc.status_code, _reason(exc.detail))
                if isinstance(operation, AssistantDeleteFactGroup) and isinstance(exc.detail, dict):
                    binding_ids = exc.detail.get("fact_group_binding_ids")
            except ValidationError as exc:
                failure = (
                    status.HTTP_422_UNPROCESSABLE_CONTENT,
                    "; ".join(str(e.get("msg", e)) for e in exc.errors()),
                )
            except IntegrityError as exc:
                failure = (
                    status.HTTP_409_CONFLICT,
                    _integrity_conflict(exc).detail
                    if op_name.endswith("_fact_group")
                    else "The database refused this change because it conflicts with "
                    "the model's current definition. Reload the model and try again.",
                )
            await db.rollback()
            status_code, reason = failure
            raise HTTPException(
                status_code=status_code,
                detail=AssistantApplyError(
                    message=(
                        f"Step {index} of {step_count} ({op_name}: {target}) failed: "
                        f"{reason} Nothing was changed."
                    ),
                    step=index,
                    step_count=step_count,
                    operation=op_name,
                    target=target,
                    reason=reason,
                    reason_status=status_code,
                    fact_group_binding_ids=binding_ids,
                ).model_dump(mode="json", exclude_none=True),
            )
        await db.commit()
        await db.refresh(row)
        return AssistantApplyResponse(
            decision=_decision_response(row),
            created_tables={ref: table.id for ref, table in created.items()},
        )
    raise HTTPException(status_code=500, detail="tenant database session unavailable")


@router.post("/preview", response_model=PreviewResponse, dependencies=[require_role("modeler")])
async def preview_fact_group_path_pair(
    request: Request,
    project_id: UUID,
    model_id: UUID,
    body: PreviewRequest,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> PreviewResponse:
    bearer = _extract_bearer(request)
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        graph, items, _proofs = await _items_and_proofs(db, model_id)
        pair = next(
            (
                p for item in items if item.key == body.item_key
                for p in item.path_pairs if p.key == body.pair_key
            ),
            None,
        )
        if pair is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="The assistant item or path pair no longer exists; reload the assistant.",
            )
        connector, source, _physical_name, error = await _resolve_table_context(
            db, UUID(pair.anchor_table_id), expected_project_id=project_id,
        )
        if error or not connector:
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=error)
        path_graph = path_graph_from_snapshot(graph)
        try:
            totals_sql = build_path_proof_sql(connector=connector, graph=path_graph, pair=pair)
            rows_sql = build_path_preview_sql(
                connector=connector, graph=path_graph, pair=pair, limit=PREVIEW_ROW_LIMIT,
            )
        except AnchorWithoutKeyError as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail={
                    "code": "ANCHOR_HAS_NO_KEY",
                    "message": (
                        "The fact table has no declared primary key. Declare its key "
                        "before comparing the two join paths."
                    ),
                },
            ) from exc
        except (KeyError, IndexError, TypeError, ValueError):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="A table or join column on this path is missing its physical name.",
            )
        # The path's tables are read on the anchor table's own source.
        totals_rows, _ = await _introspect_via_router(
            str(model_id), totals_sql, bearer, source_id=str(source.id),
        )
        rows, columns = await _introspect_via_router(
            str(model_id), rows_sql, bearer, source_id=str(source.id),
        )
        totals = {
            str(k).lower(): _serialize_value(v)
            for k, v in (totals_rows[0] if totals_rows else {}).items()
        }
        return PreviewResponse(
            target_table_id=pair.target_table_id,
            totals=totals,
            rows=[{k: _serialize_value(v) for k, v in r.items()} for r in rows],
            columns=list(columns),
        )
    raise HTTPException(status_code=500, detail="tenant database session unavailable")
