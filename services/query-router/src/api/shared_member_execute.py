"""Ordinary SQL browsing over the existing governed conformed-member owner."""
from __future__ import annotations

_SOURCE_ORDERED_MEMBER_TYPES = frozenset({
    "NUMERIC", "INTEGER", "BIGINT", "SMALLINT", "BOOLEAN", "DATE", "TIMESTAMP", "TIMESTAMPTZ",
})

from typing import TYPE_CHECKING
if TYPE_CHECKING:
    import shared.auth.middleware as _owner_auth_middleware
    import sqlalchemy.ext.asyncio as _owner_ext_asyncio
    import src.api.query_contracts as _owner_api_query_contracts
    import src.security as _owner_src_security
    import typing as _owner_typing

import dataclasses
import time
from typing import Any

from fastapi import HTTPException
from sqlglot import exp, parse_one

from shared.connector_qualify import is_text_type
from shared.db.models import Model
from shared.typed_member_ref import JSON_NULL_MEMBER, serialize_jsonb_value
from src.api.query_contracts import (
    DiscoverMembersRequest, ExecuteResponse, PipelineTrace, ResultFreshness, TraceStep,
)
from src.execution.member_comparison import active_member_input
from src.ir.logical_query import raw_query_statement


@dataclasses.dataclass(frozen=True)
class _MemberReadEvidence:
    """The parent browse only needs this evidence after consuming each page."""
    executed_deployed_version_id: str | None
    executed_deploy_epoch: int | None
    executed_fact_group_id: str | None
    freshness: ResultFreshness | None
    bytes_processed: int
    bound_field_ids: list[str] | None
    bound_source_columns: list[dict[str, str]] | None
    steps: list[TraceStep]
    receipt_id: str | None
    route_type: str
    persona_defaults_applied: bool
    cache_status: str | None
    cached_parts: bool


@dataclasses.dataclass(frozen=True)
class MemberBrowse:
    name: str
    label: str
    limit: int | None
    ordered: bool
    descending: bool
    nulls_first: bool
    # The caller's condition on the member itself, bound by every group read.
    condition: exp.Expression | None = None
    # (output label, asks for the last member) per MIN/MAX column; empty for a list.
    bounds: tuple[tuple[str, bool], ...] = ()


def _bounds_projection(query: exp.Expression) -> list[tuple[exp.Expression, exp.Expression | None, bool]]:
    """(field, alias, is the last member) when every column is MIN or MAX."""
    columns = []
    for projection in query.expressions if isinstance(query, exp.Select) else ():
        value = projection.unalias()
        if not isinstance(value, (exp.Min, exp.Max)) or value.expressions:
            return []
        columns.append((value.this, projection.args.get("alias"), isinstance(value, exp.Max)))
    return columns


def member_browse(query: exp.Expression, *, model_slug: str,
                  fields: set[str], input_names: set[str], model_id: str | None = None,
                  relation_aliases: dict[str, str] | None = None) -> MemberBrowse | None:
    """Recognize a question about the members of one shared field.

    Either its member list (one DISTINCT/GROUP BY column) or its first and
    last member (MIN/MAX columns), with an optional condition on that field.
    """
    bounds = _bounds_projection(query)
    clauses = {"expressions", "from_", "where"} | (
        set() if bounds else {"group", "order", "distinct", "limit"})
    if (not isinstance(query, exp.Select) or not bounds and len(query.expressions) != 1
            or any(value is not None and key not in clauses for key, value in query.args.items())):
        return None

    def pg_name(identifier: Any) -> str:
        return identifier.this if identifier.quoted else identifier.this.lower()

    def column_name(node: Any) -> str | None:
        if (not isinstance(node, exp.Column) or node.table
                or not isinstance(node.this, exp.Identifier)):
            return None
        return pg_name(node.this)

    projection = query.expressions[0]
    column = bounds[0][0] if bounds else projection.unalias()
    source = query.args.get("from_")
    table = source.this if source else None
    name = column_name(column)
    if (name not in fields or not isinstance(table, exp.Table)
            or not isinstance(table.this, exp.Identifier)
            or table.db or table.catalog):
        return None
    relation = pg_name(table.this).lower()
    aliases = {name.lower(): target.lower() for name, target in (relation_aliases or {}).items()}
    target = aliases.get(relation)
    # Resolve the existing JDBC transport name; governed children still bind
    # the selected persona's model and own all field/security decisions.
    if (target is None and relation != model_slug.lower()
            or target is not None and target not in {model_slug.lower(), str(model_id).lower()}):
        return None
    where = query.args.get("where")
    condition = where.this if where else None
    # The condition may name the shared field only. Anything else is another
    # question, which the ordinary binding answers or refuses.
    if condition is not None and (
        condition.find(exp.Query, exp.AggFunc, exp.Window)
        or {column_name(node) for node in condition.find_all(exp.Column)} != {name}
    ):
        return None
    if bounds:
        labels = [pg_name(label) if label is not None else "max" if last else "min"
                  for _field, label, last in bounds]
        if ({column_name(field) for field, _label, _last in bounds} != {name}
                or len(set(labels)) != len(labels)):
            return None
        return MemberBrowse(name, name, None, False, False, False, condition,
                            tuple(zip(labels, (last for _field, _label, last in bounds))))
    alias = pg_name(projection.args["alias"]) if isinstance(projection, exp.Alias) else None

    def names_projection(node: Any, *, grouping: bool = False) -> bool:
        reference = column_name(node)
        if reference == name:
            return True
        if reference is None or reference != alias:
            return False
        # GROUP BY resolves input names before output aliases.
        return not (grouping and reference.casefold() in input_names)

    group, distinct = query.args.get("group"), query.args.get("distinct")
    if not group and not distinct:
        return None
    if (group and (len(group.expressions) != 1
                   or not names_projection(group.expressions[0], grouping=True))
            or distinct and distinct.args.get("on")):
        return None
    order = query.args.get("order")
    if order and any(
        not isinstance(item, exp.Ordered) or not names_projection(item.this) or item.args.get("with_fill")
        for item in order.expressions
    ):
        return None
    limit_node, limit = query.args.get("limit"), None
    if limit_node is not None:
        if (not isinstance(limit_node, exp.Limit) or limit_node.this is not None
                or limit_node.args.get("limit_options") or limit_node.args.get("expressions")
                or not isinstance(limit_node.expression, exp.Literal) or limit_node.expression.is_string):
            return None
        try:
            limit = int(limit_node.expression.this)
        except (TypeError, ValueError):
            return None
        if limit < 0:
            return None
    item = order.expressions[0] if order and order.expressions else None
    return MemberBrowse(name, alias or name, limit, item is not None,
                        bool(item and item.args.get("desc")),
                        bool(item and item.args.get("nulls_first")), condition)


async def execute_shared_members(body, logical_query, db, *, user_identity, principal,
                                 current_user, service_scope_verified, persona_id,
                                 persona, tenant_id) -> ExecuteResponse | None:
    """Bug-11764: SQL eligibility belongs here, never in a protocol consumer."""
    import src.api.query_execution as query_execution
    import src.api.query_success_log as query_success_log

    import shared.auth.project_access as _owner_auth_project_access
    import src.api.discover_members as _owner_api_discover_members
    import src.api.query_contracts as _owner_api_query_contracts
    import src.composition.composite_receipt as _owner_composition_composite_receipt
    import src.ir.logical_query as _owner_ir_logical_query
    import src.logging.query_logger as _owner_logging_query_logger
    import src.security as _owner_src_security
    import src.semantic.snapshot_resolver as _owner_semantic_snapshot_resolver
    import uuid as _owner_uuid

    # Caption candidates are advisory; governed children decide what to project.
    if (current_user is None or body.requested_group_for(body.model_id) is not None
            or body.grouping_sets
            or (body.dialect and body.dialect not in {"postgres", "postgresql"})):
        return None
    # Avoid loading another model/surface for ordinary aggregate/detail reads.
    statement = raw_query_statement(logical_query)
    if (not _bounds_projection(statement)
            and (logical_query.requested_measures or len(logical_query.requested_dimensions) != 1)):
        return None
    model = await db.get(Model, _owner_uuid.UUID(body.model_id))
    if model is None or not getattr(model, "deployed_version_id", None):
        return None
    shape = await _owner_semantic_snapshot_resolver.resolve_deployed_shape(model, db)
    if not shape or not shape.conformed_dimensions:
        return None
    fields = {field["name"] for field in shape.conformed_dimensions}
    input_names = {str(item.name).casefold() for item in [*shape.dimensions, *shape.measures]}
    input_names.update(name.casefold() for name in fields)
    plan = member_browse(statement, model_slug=model.slug,
                         fields=fields, input_names=input_names, model_id=body.model_id,
                         relation_aliases=body.relation_aliases)
    if plan is None:
        return None
    model = await _owner_auth_project_access.load_authorized_model(
        db, current_user, model_id=body.model_id, min_role="viewer",
        service_scope_verified=service_scope_verified,
    )
    parts, usage, receipts = [], [], []
    types: set[str | None] = set()
    started = time.monotonic()

    async def execute_child(request):
        member_input = active_member_input()
        if plan.bounds and member_input is not None:
            # Each source orders text by its own collation, so the first text
            # of several groups has no single meaning.
            raise HTTPException(422, (
                f"The first and last value of the shared field '{plan.name}' cannot be read "
                "because it holds text. Ask for its list of values instead."))
        probe = member_input is not None and member_input.keys is not None
        # A comparison probe only orders members that were already read.
        if probe or not plan.bounds and plan.condition is None and plan.limit != 0:
            return await execute_read(request, request.raw_query)
        members = parse_one(request.raw_query, read="postgres")
        if plan.condition is not None:
            members = members.where(plan.condition.copy())
        if plan.limit == 0:
            members = members.limit(0)
        if not plan.bounds:
            return await execute_read(request, members.sql(dialect="postgres"))
        # This group's first and last member, each read in the source's order
        # as one governed member, instead of its whole list.
        field = members.expressions[0]
        members = members.where(exp.Not(this=exp.Is(this=field.copy(), expression=exp.Null()))).limit(1)
        ends = [await execute_read(request, members.order_by(
            exp.Ordered(this=field.copy(), desc=last), append=False).sql(dialect="postgres"))
            for last in sorted({last for _label, last in plan.bounds})]
        return ends[0].model_copy(update={"rows": [row for end in ends for row in end.rows]})

    async def execute_read(request, sql):
        member_input = active_member_input()
        child = body.model_copy(update={
            "raw_query": sql, "fact_group_id": request.fact_group_id,
            "model_fact_groups": request.model_fact_groups, "row_limit": None,
            **({"force_route": request.force_route} if request.force_route is not None else {}),
            **({"caption_dimensions": request.caption_dimensions}
               if request.caption_dimensions is not None else {}),
            **({"expected_deployments": {
                **request.expected_deployments, **(body.expected_deployments or {}),
            }} if request.expected_deployments is not None else {}),
        })
        with _owner_logging_query_logger.internal_split_execution() as traces, _owner_composition_composite_receipt.capture_complex_child_receipts() as captured:
            result = await query_execution._handle_execute(
                child, db, user_identity, principal=principal, current_user=current_user,
                service_scope_verified=service_scope_verified, persona_id=persona_id,
                persona=persona, tenant_id=tenant_id,
            )
        steps = result.trace.steps
        if member_input is not None and member_input.keys is not None:
            # Literal transports can embed the whole window in the rendered
            # statement. Keep its trace stage and its receipt, which records
            # the statement hash, without retaining the payload in the parent.
            steps = [
                step.model_copy(update={"data": {
                    key: value for key, value in step.data.items() if key != "rewritten_sql"
                }})
                if step.stage == "rewriter" else step
                for step in steps
            ]
        elif member_input is not None:
            # Native member pages project the key from this pinned declaration.
            # Comparison probes return ordering evidence and supply no key type.
            types.add(member_input.declaration)
        else:
            types.add(result.column_types.get(plan.name))
        parts.append(_MemberReadEvidence(
            executed_deployed_version_id=result.executed_deployed_version_id,
            executed_deploy_epoch=result.executed_deploy_epoch,
            executed_fact_group_id=result.executed_fact_group_id,
            freshness=result.freshness,
            bytes_processed=result.bytes_processed,
            bound_field_ids=result.bound_field_ids,
            bound_source_columns=result.bound_source_columns,
            steps=steps,
            receipt_id=result.receipt_id,
            route_type=result.route_type,
            persona_defaults_applied=result.persona_defaults_applied,
            cache_status=result.cache_status,
            cached_parts=result.cached_parts,
        ))
        usage.append(traces[0] if len(traces) == 1 else None)
        receipts.append(captured[0] if len(captured) == 1 else None)
        return result

    limit = None
    if plan.limit != 0 and not plan.descending and not plan.nulls_first and not plan.bounds:
        limits = [value for value in (plan.limit, body.row_limit + 1 if body.row_limit else None)
                  if value is not None]
        limit = min(limits) if limits else None
    domain = await _conformed_member_domain(
        DiscoverMembersRequest(
            model_id=body.model_id, dimension_name=plan.name, persona_id=persona_id,
            model_personas=body.model_personas, model_fact_groups=body.model_fact_groups,
            session_vars=body.session_vars, execution_context=True, limit=limit,
        ), db, model=model, current_user=current_user, effective_user=current_user,
        persona=persona, principal=principal or _owner_src_security.Principal.from_current_user(current_user),
        execute_child=execute_child,
    )
    if domain is None:
        return None  # ordinary persona binding owns an unknown/hidden field
    if domain.complete is not True:
        raise HTTPException(422, "Shared-field browsing requires a complete governed member list.")
    if not parts:
        raise HTTPException(422, "The shared field has no governed execution binding.")
    evidence = _owner_api_query_contracts._composite_part_evidence(parts)
    if (not evidence["executed_deployed_version_id"]
            or evidence["executed_deploy_epoch"] is None):
        raise HTTPException(409, "The shared-field execution has no deployed model identity.")
    if evidence["executed_deployed_version_id"] != str(model.deployed_version_id):
        raise HTTPException(409, "Deployed model changed; reload its field surface.")
    if not types or None in types or "" in types:
        raise HTTPException(422, "The shared-field executions do not declare one compatible key type.")
    if len(types) == 1:
        data_type = next(iter(types))
    elif all(is_text_type(data_type) for data_type in types):
        data_type = "text"
    else:
        raise HTTPException(422, "The shared-field executions do not declare one compatible key type.")
    jsonb = data_type.strip().casefold() == "jsonb"
    values = []
    for member in domain.members:
        value = member["value"]
        if jsonb:
            value = (serialize_jsonb_value(JSON_NULL_MEMBER)
                     if _owner_api_discover_members._member_ref_is_json_null(member.get("member_ref"))
                     else None if value is None else serialize_jsonb_value(value))
        values.append(value)
    if plan.ordered:
        non_null = [value for value in values if value is not None]
        if plan.descending:
            non_null.reverse()
        nulls = [value for value in values if value is None]
        values = [*nulls, *non_null] if plan.nulls_first else [*non_null, *nulls]
    if plan.limit is not None:
        values = values[:plan.limit]
    truncated = body.row_limit is not None and len(values) > body.row_limit
    if body.row_limit is not None and not plan.bounds:
        values = values[:body.row_limit]
    columns = [plan.label]
    rows = [{plan.label: value} for value in values]
    if plan.bounds:
        # The merged members are in ascending order, empty value last.
        present = [value for value in values if value is not None] or [None]
        columns = [label for label, _last in plan.bounds]
        rows, truncated = [{label: present[-1 if last else 0] for label, last in plan.bounds}], False
    elapsed = int((time.monotonic() - started) * 1000)
    reason = f"Shared member browse from {len(parts)} governed fact-group read(s)"
    decision = _owner_ir_logical_query.RouteDecision(
        route_type="composite", rewritten_query=body.raw_query, reason=reason,
        security_rules_applied=[{"rule_id": rule} for rule in domain.security_rules_applied],
    )
    await query_success_log.record_query_success(
        db, bound=_owner_ir_logical_query.BoundQuery(logical_query=logical_query, model=model,
                                   resolved_measures=[], resolved_dimensions=[], resolved_filters=[]),
        decision=decision, elapsed_ms=elapsed, rows_returned=len(rows),
        bytes_processed=sum(part.bytes_processed for part in parts), user_identity=user_identity,
        tenant_id=tenant_id, persona=persona, client_kind=body.client_kind,
        log_miss=False, columns=columns, account_source_bytes=False,
        parent_usage=tuple(usage), complex_parts=(parts, tuple(receipts)),
    )
    return ExecuteResponse(
        rows=rows, columns=columns, column_types=dict.fromkeys(columns, data_type),
        output_measures={},
        route_type="composite", reason=reason, aggregate_id=None,
        execution_ms=elapsed, bytes_processed=sum(part.bytes_processed for part in parts),
        rows_returned=len(rows), truncated=truncated, row_limit=body.row_limit,
        routed_sql=body.raw_query, security_rules_applied=domain.security_rules_applied,
        bound_field_ids=(None if any(part.bound_field_ids is None for part in parts) else
                         sorted({field for part in parts for field in part.bound_field_ids})),
        bound_source_columns=(None if any(part.bound_source_columns is None for part in parts) else
                              [column for part in parts for column in part.bound_source_columns]),
        trace=PipelineTrace(steps=[step for part in parts for step in part.steps]),
        receipt_id=decision.receipt_id,
        part_receipt_ids=[str(part.receipt_id) for part in parts if part.receipt_id],
        **evidence,
    )


async def _conformed_member_domain(
    body: _owner_api_query_contracts.DiscoverMembersRequest, db: _owner_ext_asyncio.AsyncSession, *, model: _owner_typing.Any,
    current_user: _owner_auth_middleware.CurrentUser, effective_user: _owner_auth_middleware.CurrentUser,
    persona: _owner_typing.Any | None, principal: _owner_src_security.Principal,
    execute_child: _owner_typing.Any | None = None,
) -> _owner_api_query_contracts.DiscoverMembersResponse | None:
    """Bug-10318: a shared key's domain, from its persona-bound group queries.

    The shape selects this handler, never grants a field. The existing field
    surface admits the bindings; every child re-enters governed Execute through
    the ordinary typed-member owner with an explicit group. No raw facts or
    ungoverned member lists are combined.
    """
    import fastapi as _owner_fastapi
    import heapq as _owner_heapq
    import src.api.discover_members as _owner_api_discover_members
    import src.api.field_surface as _owner_api_field_surface
    import src.api.query_contracts as _owner_api_query_contracts
    import src.semantic.snapshot_resolver as _owner_semantic_snapshot_resolver
    if not getattr(model, "deployed_version_id", None):
        return None
    shape = await _owner_semantic_snapshot_resolver.resolve_deployed_shape(model, db)
    if not shape or not any(
        str(field.get("name", "")).casefold() == body.dimension_name.casefold()
        for field in shape.conformed_dimensions
    ):
        return None
    surface, _ = await _owner_api_field_surface.persona_field_surface(
        db, current_user=effective_user, model=model, persona=persona,
        model_persona=[f"{mid}:{pid}" for mid, pid in (body.model_personas or {}).items()],
        fact_group_id=body.fact_group_id, model_fact_groups=body.model_fact_groups,
    )
    fields = [field for field in (surface.grouping.conformed_dimensions if surface.grouping else [])
              if field.name.casefold() == body.dimension_name.casefold()]
    if not fields:
        return None  # the ordinary persona bind owns the unknown-field refusal
    if len(fields) != 1:
        raise _owner_fastapi.HTTPException(422, "The shared field name is ambiguous")
    field = fields[0]
    max_members = await _owner_api_discover_members.member_discovery_limit(db, model.id)
    cap = min(body.limit or max_members, max_members)
    from shared.db.runtime_workarea_contracts import WorkareaColumn, normalize_value, type_kind

    key_column = WorkareaColumn(field.name, field.data_type or "TEXT")
    # Bug-11543: a bounded request reads each group's first cap+1 members.
    # Their merge is the domain's first members only when every source orders
    # this key type as the merge below does (the spare member covers a single
    # empty key wherever that source sorts it). Text is excluded because a
    # source collation may differ. A single text binding can instead use that
    # source's own ordered prefix without merging independent collations.
    try:
        key_type = type_kind(key_column.sql_type)[1]
    except ValueError:
        key_type = None
    source_ordered = key_type in _SOURCE_ORDERED_MEMBER_TYPES
    multi_text = key_type == "TEXT" and len(field.bindings) > 1
    single_text = key_type == "TEXT" and len(field.bindings) == 1
    child_limit = cap + 1 if body.limit and (source_ordered or single_text) else None

    def merge_order(value: _owner_typing.Any) -> tuple[bool, _owner_typing.Any]:
        return value is None, value

    values: dict[_owner_typing.Any, None] = {}
    text_bindings = []
    children_complete = bool(field.bindings)
    children_truncated = False
    versions: set[str | None] = set()
    epochs: set[int | None] = set()
    security_rules: dict[str, None] = {}
    child_count = 0
    denied_child_count = 0
    for binding in field.bindings:
        child_count += 1
        binding_denied = True
        choices = dict(body.model_fact_groups or {})
        choices[body.model_id] = binding.fact_group_id
        child = await _owner_api_discover_members._handle_discover_members(
            body.model_copy(update={
                "dimension_name": field.name, "fact_group_id": binding.fact_group_id,
                "model_fact_groups": choices, "execution_context": True, "limit": child_limit,
            }), db, current_user=current_user, persona=persona, principal=principal,
            offset=0,
            include_lookahead=child_limit is not None and child_limit > max_members,
            shared_text_binding=(shape, field, binding) if key_type == "TEXT" else None,
            **({"execute_child": execute_child} if execute_child is not None else {}),
        )
        # Page bodies are transient. Only the bounded member prefix and
        # scalar execution context survive the next governed read.
        versions.add(child.executed_deployed_version_id)
        epochs.add(child.executed_deploy_epoch)
        known_versions = versions - {None}
        if (len(known_versions) > 1 or len(epochs - {None}) > 1
                or (known_versions and surface.deployed_version_id
                    and known_versions != {surface.deployed_version_id})):
            raise _owner_fastapi.HTTPException(409, "Deployed model changed; reload its field surface")
        child_rules = list(child.security_rules_applied or [])
        child_denied = _owner_api_query_contracts.DENY_ALL_RULE_ID in child_rules
        binding_denied = binding_denied and child_denied
        # A child denial describes only that fact group's governed path.
        # Publish the global sentinel only when every binding was denied;
        # otherwise callers must not mistake an allowed sibling (including
        # an allowed-empty one) for a union-wide refusal.
        security_rules.update(dict.fromkeys(
            rule for rule in child_rules if rule != _owner_api_query_contracts.DENY_ALL_RULE_ID
        ))
        # Unordered merges require a whole child domain. A single text
        # binding can also supply a source-ordered page at the cap.
        single_text_prefix = single_text and (
            body.limit is not None or child.truncated and len(child.members) == cap
        )
        if not source_ordered and not single_text_prefix and child.complete is not True:
            raise _owner_fastapi.HTTPException(503, "Text member discovery requires one complete source read")
        try:
            if multi_text and child.members:
                text_bindings.append(binding)
            if key_type == "JSONB":
                # Child discovery already decoded the Execute transport.
                # Reduce its typed, governed values in the existing
                # runtime, keeping SQL NULL separate from JSON null. Native
                # equality and ordering must both precede prefix trimming.
                from sqlalchemy import text
                from shared.db.runtime import get_runtime_db

                encoded = []
                from shared.typed_member_ref import (
                    JSON_NULL_MEMBER, serialize_jsonb_value,
                )
                for member in child.members:
                    value = member.get("value")
                    if value is None:
                        # Native JSONB NULL and SQL NULL both have a public
                        # value of None; the member ref is their discriminator.
                        encoded.append(
                            "null" if _owner_api_discover_members._member_ref_is_json_null(member.get("member_ref")) else None
                        )
                        continue
                    if value is JSON_NULL_MEMBER:
                        encoded.append("null")
                    else:
                        encoded.append(serialize_jsonb_value(value))
                async with get_runtime_db() as runtime:
                    reduced = await runtime.execute(text(
                        "SELECT CAST(domain.value AS text) FROM ("
                        "SELECT DISTINCT CAST(value AS jsonb) AS value "
                        "FROM unnest(CAST(:keys AS text[])) AS members(value)"
                        ") AS domain ORDER BY domain.value ASC NULLS LAST LIMIT :limit"
                    ), {"keys": [*values, *encoded], "limit": cap + 1})
                    values = dict.fromkeys(reduced.scalars())
                del encoded, reduced
            else:
                for member in child.members:
                    values[normalize_value(member["value"], key_column)] = None
                    if multi_text and len(values) > max_members:
                        raise _owner_fastapi.HTTPException(503, "Shared text discovery requires one complete union within the member limit")
            if key_type not in {"JSONB", "TEXT"} and len(values) > cap + 1:
                # Memory stays bounded: only the first cap+1 merged keys
                # can reach the answer.
                values = dict.fromkeys(_owner_heapq.nsmallest(cap + 1, values, key=merge_order))
        except (KeyError, TypeError, ValueError) as exc:
            raise _owner_fastapi.HTTPException(422, "The shared field has incompatible member keys") from exc
        # A text key's source collation may differ from merge order, so an
        # incomplete governed read was refused above: independent OFFSET reads
        # cannot certify one source snapshot for the merged prefix (Bug-13070).
        children_complete = children_complete and child.complete is True
        children_truncated = children_truncated or child.truncated
        denied_child_count += int(binding_denied)
        del child
    try:
        if multi_text and values:
            from src.api.shared_text_members import order_shared_text_members

            ordered = await order_shared_text_members(
                body, db, model=model, shape=shape, field=field,
                bindings=text_bindings, values=values, cap=cap,
                version=next(iter(versions)) if len(versions) == 1 else None,
                epoch=next(iter(epochs)) if len(epochs) == 1 else None,
                current_user=current_user, persona=persona, principal=principal,
                execute_child=execute_child,
            )
        else:
            ordered = (list(values) if key_type == "JSONB"
                       or (key_type == "TEXT" and len(field.bindings) == 1)
                       else sorted(values, key=merge_order))
    except TypeError as exc:
        raise _owner_fastapi.HTTPException(422, "The shared field has incompatible member keys") from exc
    from shared.typed_member_ref import JSON_NULL_MEMBER, decode_jsonb_source_value
    members = []
    for index, raw_value in enumerate(ordered[:cap]):
        typed_value = (
            decode_jsonb_source_value(raw_value)
            if key_type == "JSONB" and raw_value is not None else raw_value
        )
        value = None if typed_value is JSON_NULL_MEMBER else typed_value
        display = "" if value is None else str(value)
        members.append({
            "name": display, "key": display, "value": value,
            "member_ref": _owner_api_discover_members._wizard_member_ref(field.name, typed_value, jsonb_member=key_type == "JSONB"),
            "level": field.name, "ordinal": index, "parent": "",
        })
    return _owner_api_query_contracts.DiscoverMembersResponse(
        members=members,
        levels=[field.name],
        truncated=children_truncated or len(ordered) > cap,
        # Bug-11739: a requested limit counts as answered only when the cap
        # did not shorten it; otherwise the answer is whole only if no merged
        # key is left out.
        complete=(children_complete
                  and (body.limit is not None and body.limit <= cap or len(ordered) <= cap)),
        security_rules_applied=(
            [*security_rules, _owner_api_query_contracts.DENY_ALL_RULE_ID]
            if child_count > 0 and denied_child_count == child_count
            else list(security_rules)
        ),
        executed_deployed_version_id=next(iter(versions)) if len(versions) == 1 else None,
        executed_deploy_epoch=next(iter(epochs)) if len(epochs) == 1 else None,
    )
