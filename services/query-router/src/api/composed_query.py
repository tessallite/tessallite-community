"""Prepare governed execution over a selected composition program."""
from __future__ import annotations

from typing import Any

import sqlglot
from fastapi import HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

import src.api.governed_query as _owner_api_governed_query
import src.api.qualified_grouping as qualified_grouping
import src.api.query_admission as query_admission
import src.api.query_contracts as _owner_api_query_contracts
import src.ir.logical_query as _owner_ir_logical_query
import src.semantic.ordinary_programs as _owner_semantic_ordinary_programs
import src.api.composite_execution as _owner_api_composite_execution
import src.semantic.snapshot_resolver as semantic_snapshot_resolver
from shared.auth.middleware import CurrentUser
from shared.db.runtime import RuntimeDatabaseUnavailable
from shared.schemas.measure_kinds import default_aggregation
from src.api.error_detail import client_bind_error_detail
from src.api.query_contracts import ExecuteRequest, ExecuteResponse
from src.ir.logical_query import LogicalQuery, SemanticBindingError, UnsupportedComposedQueryError
from src.security import Principal


async def _select_composed_program(
    body: ExecuteRequest, logical_query: LogicalQuery, db: AsyncSession, persona: Any | None,
):
    """Select from the deployed snapshot in the same order for preflight and execution."""
    async def bind_fields(model, names, alignment_names=None):
        await _owner_api_governed_query.bind_composition_fields(
            model, names, db, persona=persona, alignment_names=alignment_names,
        )

    try:
        program_id = await semantic_snapshot_resolver.resolve_ordinary_semantic_program_id(
            body.model_id, db, logical_query, bind_measures=bind_fields,
        )
        if program_id is not None:
            selected = await semantic_snapshot_resolver.resolve_selected_semantic_program(
                body.model_id, db, program_id, expected_deployments=body.expected_deployments,
            )
        else:
            selected = await _owner_semantic_ordinary_programs.resolve_ordinary_composite_measure_program(
                body.model_id, db, logical_query,
                expected_deployments=body.expected_deployments, bind_fields=bind_fields,
            ) or await semantic_snapshot_resolver.resolve_ordinary_separate_group_composition(
                body.model_id, db, logical_query,
                expected_deployments=body.expected_deployments, bind_fields=bind_fields,
            )
            if selected is not None:
                program_id = str(selected.declaration.get("id"))
        return program_id, selected
    except _owner_ir_logical_query.DeployedSnapshotUnavailableError as exc:
        raise _owner_api_query_contracts.DeployedSnapshotConflict(str(exc)) from exc
    except UnsupportedComposedQueryError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=_owner_api_query_contracts._composed_query_unsupported_detail(exc),
        ) from exc


async def _prepare_composed_request(
    body: ExecuteRequest,
    logical_query: LogicalQuery,
    db: AsyncSession,
    *,
    principal: Principal | None,
    current_user: CurrentUser | None,
    service_scope_verified: bool,
    user_identity: str,
    tenant_id: str,
    persona: Any | None,
    authorize_only: bool = False,
):
    """Resolve and authorize a composed request without executing children.

    ``authorize_only`` skips operand routing: the result proves permission
    only and its operands cannot be executed (receipt reads use this).
    """
    qualified_binding = await qualified_grouping._resolve_qualified_grouping(
        body, logical_query, db, tenant_id=tenant_id,
        current_user=current_user, persona=persona, service_scope_verified=service_scope_verified,
    )
    selected_semantic_program_id, selected_program = await _select_composed_program(
        body, logical_query, db, persona,
    )
    prepared_program = None
    if selected_program is not None:
        # Composition executes child statements generated over the model. Bind
        # the caller's FROM identities before any child can replace its SQL.
        if (getattr(logical_query, "raw_query", None) or "").strip():
            from src.semantic.binder import bind_model_relations

            try:
                logical_query, _ = await bind_model_relations(
                    logical_query, selected_program.model, selected_program.shape, db,
                )
            except SemanticBindingError as exc:
                raise HTTPException(status_code=422, detail=client_bind_error_detail(exc)) from exc
        from src.semantic.snapshot_resolver import validate_requested_fact_group
        requested_group = body.requested_group_for(body.model_id)
        if requested_group is not None:
            try:
                validate_requested_fact_group(selected_program.shape, requested_group, model_label=body.model_id)
            except SemanticBindingError as exc:
                raise HTTPException(status_code=422, detail=client_bind_error_detail(exc)) from exc
        if qualified_binding is not None:
            qualified_model_id, conformed_id, binding_ids = qualified_binding
            declared = selected_program.semantic_program.get("operands") or []
            if not any(
                str(operand.get("model_id")) == qualified_model_id
                and any(
                    str(binding.get("conformed_dimension_id")) == conformed_id
                    and str(binding.get("binding_id")) in binding_ids
                    for binding in (operand.get("dimension_bindings") or [])
                )
                for operand in declared
            ):
                raise HTTPException(status_code=422, detail={"message": "The qualified field is not bound by a selected operand", "error_type": "composed_query_unsupported"})
        try:
            from src.composition.semantic_program import (
                prepare_selected_semantic_program,
            )
            # Bug-11219 (GR2-05): a composite measure named bare in a grouped
            # statement is parsed as a dimension (the parser cannot know the
            # model's field kinds). The resolver selected this program from
            # exactly that recognition, so the parent the composer validates
            # must carry the same classification: the composite is a measure
            # output of the program, never an alignment key.
            _selected_decl = getattr(selected_program, "declaration", None) or {}
            if isinstance(_selected_decl, dict) and _selected_decl.get("composite_measures"):
                _program_map = getattr(selected_program, "semantic_program", None) or {}
                _output_names = {
                    str(_col.get("name", "")).strip().casefold()
                    for _col in (_program_map.get("output") or {}).get("columns") or []
                    if isinstance(_col, dict)
                }
                _bare_composites = {
                    str(_name).strip()
                    for _name in (getattr(logical_query, "requested_dimensions", None) or [])
                    if str(_name).strip().casefold() in _output_names
                }
                if _bare_composites:
                    from dataclasses import replace as _replace_logical

                    from src.composition.semantic_program import _SUPPORTED_AGGREGATIONS
                    from src.ir.logical_query import SelectExpression

                    # The composer accepts a declared output only as a plain
                    # aggregate, so the bare reference becomes
                    # ``AGG(name) AS name`` — a bare measure means its own
                    # (default) aggregation, the same rule the source route
                    # applies (Bug-11095).
                    _shape_measures = {
                        str(getattr(_m, "name", "")).strip().casefold(): _m
                        for _m in getattr(
                            getattr(selected_program, "shape", None), "measures", None,
                        ) or []
                    }

                    def _as_bare_aggregate(_expr):
                        # Bug-11225 (MO F3): inner_column is NOT a bare-column
                        # proof — the parser also sets it on passthrough and
                        # arithmetic items (``gap * 100``). Only the parsed
                        # structure proves a bare column (optionally
                        # parenthesized and aliased). Anything else stays
                        # untouched, so the composer's own plain-aggregate
                        # guard refuses it with its existing message.
                        import sqlglot
                        from sqlglot import exp

                        from shared.semantic.sql_nodes import fragment, render

                        _raw = getattr(_expr, "raw_text", None)
                        if not isinstance(_raw, str) or not _raw.strip():
                            return _expr
                        try:
                            # Read as the first SELECT item, the parser's own context.
                            _item = sqlglot.parse_one(
                                render(exp.Select(expressions=[fragment(_raw)])), read="postgres",
                            ).expressions[0]
                        except (sqlglot.errors.ParseError, sqlglot.errors.TokenError):
                            return _expr
                        _node = _item.this if isinstance(_item, exp.Alias) else _item
                        while isinstance(_node, exp.Paren):
                            _node = _node.this
                        if not isinstance(_node, exp.Column):
                            return _expr
                        _expr_name = _node.name.strip()
                        if _expr_name not in _bare_composites:
                            return _expr
                        _measure = _shape_measures.get(_expr_name.casefold())
                        _agg = default_aggregation(_measure)
                        if _agg not in _SUPPORTED_AGGREGATIONS:
                            _agg = "sum"
                        # Bug-11226 (MO F4): the caller's alias is the public
                        # column name and the name ORDER BY resolves — keep it.
                        _public = (
                            str(getattr(_expr, "alias", None) or "").strip()
                            or _expr_name
                        )
                        # Bug-11252 (MO3): identifiers are built through the
                        # shared quoter — decoded names containing double
                        # quotes must be re-doubled, or the normalized SQL is
                        # malformed (SQL generation rule 2).
                        from shared.connector_qualify import identifier_node
                        from shared.semantic.sql_nodes import call, render

                        return SelectExpression(
                            raw_text=render(exp.alias_(
                                call(_agg.upper(), exp.Column(this=identifier_node(_expr_name))),
                                identifier_node(_public),
                            )),
                            alias=_public,
                            classification="analytical",
                            agg_function=_agg,
                            inner_column=_expr_name,
                            inner_literal=None,
                        )

                    logical_query = _replace_logical(
                        logical_query,
                        requested_dimensions=[
                            _name
                            for _name in (logical_query.requested_dimensions or [])
                            if str(_name).strip() not in _bare_composites
                        ],
                        requested_measures=[
                            *(logical_query.requested_measures or []),
                            *sorted(_bare_composites),
                        ],
                        select_expressions=[
                            _as_bare_aggregate(_expr)
                            for _expr in (
                                getattr(logical_query, "select_expressions", None) or []
                            )
                        ],
                    )
            prepared_program = await prepare_selected_semantic_program(
                selected_program,
                body,
                logical_query,
                db,
                principal=principal,
                current_user=current_user,
                service_scope_verified=service_scope_verified,
                user_identity=user_identity,
                tenant_id=tenant_id,
                route_operands=not authorize_only,
            )
            if not authorize_only and getattr(prepared_program, "output_alignment", ()):
                from src.composition.row_aligned_comparison import certify_row_aligned_comparisons

                prepared_program = await certify_row_aligned_comparisons(prepared_program, db)
        except RuntimeDatabaseUnavailable as exc:
            raise _owner_api_composite_execution._map_composite_execution_error(exc) from exc
        except _owner_ir_logical_query.DeployedSnapshotUnavailableError as exc:
            raise _owner_api_query_contracts.DeployedSnapshotConflict(str(exc)) from exc
        except UnsupportedComposedQueryError as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=_owner_api_query_contracts._composed_query_unsupported_detail(exc),
            ) from exc
    return selected_semantic_program_id, prepared_program


async def _is_independent_totals_request(
    body: ExecuteRequest, logical_query: LogicalQuery, db: AsyncSession, persona: Any | None,
) -> bool:
    async def bind_totals(model, names, alignment_names):
        await _owner_api_governed_query.bind_composition_fields(
            model, names, db, persona=persona, alignment_names=alignment_names,
        )

    try:
        return await semantic_snapshot_resolver.scalar_total_has_composite(
            body.model_id, db, logical_query, bind_fields=bind_totals,
        )
    except UnsupportedComposedQueryError:
        # The ordinary composer owns the refusal for an incompatible binding
        # and can explain it in terms of the complete, persona-bound request.
        return False


async def _independent_total_requests(
    body: ExecuteRequest, logical_query: LogicalQuery, db: AsyncSession, persona: Any | None,
) -> list[ExecuteRequest]:
    """Plan each total with its WHERE clause and leave row windows to the parent."""
    from sqlglot import exp
    from src.composition.semantic_program import _is_bare_aggregate

    expressions = getattr(logical_query, "select_expressions", None) or []
    dialect = query_admission._sqlglot_dialect(body.dialect)
    try:
        statement = _owner_ir_logical_query.raw_query_statement(logical_query)
    except sqlglot.errors.ParseError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if (
        not isinstance(statement, exp.Select)
        or len(statement.expressions) != len(expressions)
        or any(not _is_bare_aggregate(item) for item in expressions)
        or statement.args.get("joins")
        or statement.args.get("with_")
        or statement.args.get("having")
        or statement.args.get("group")
        or statement.args.get("order")
    ):
        raise HTTPException(
            status_code=422,
            detail={"message": "Totals side by side are answered for plain aggregate columns without grouping or ordering.", "error_type": "composed_query_unsupported"},
        )
    requests = []
    for expression in statement.expressions:
        part_sql = statement.copy()
        part_sql.set("expressions", [expression.copy()])
        part_sql.set("limit", None)
        part_sql.set("offset", None)
        requests.append(body.model_copy(update={"raw_query": part_sql.sql(dialect=dialect)}))
    if body.expected_deployments is None:
        return requests

    from src.api.query_parameters import _parse

    # Select without caller pins to discover dependencies. Only the validated
    # subsets go to recursive handlers, which recheck them on selection.
    programs = []
    for part in requests:
        discovery = part.model_copy(update={"expected_deployments": None})
        _, selected = await _select_composed_program(discovery, _parse(discovery), db, persona)
        programs.append(selected)
    try:
        subsets = await _owner_semantic_ordinary_programs.partition_total_deployments(
            db, programs, body.expected_deployments,
        )
    except UnsupportedComposedQueryError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=_owner_api_query_contracts._composed_query_unsupported_detail(exc),
        ) from exc
    return [
        part.model_copy(update={"expected_deployments": subset})
        for part, subset in zip(requests, subsets, strict=True)
    ]


async def _execute_independent_totals(
    body: ExecuteRequest,
    logical_query: LogicalQuery,
    db: AsyncSession,
    *,
    user_identity: str,
    principal: Principal | None,
    current_user: CurrentUser | None,
    service_scope_verified: bool,
    persona_id: str | None,
    persona: Any | None,
    tenant_id: str,
) -> ExecuteResponse:
    """Place independent, persona-governed scalar answers in one row."""
    import src.api.query_execution as query_execution
    from shared.result_column_names import disambiguate_column_names

    parts: list[ExecuteResponse] = []
    for part_body in await _independent_total_requests(body, logical_query, db, persona):
        parts.append(await query_execution._handle_execute(
            part_body, db, user_identity,
            principal=principal, current_user=current_user,
            service_scope_verified=service_scope_verified, persona_id=persona_id,
            persona=persona, tenant_id=tenant_id,
        ))
    # A part's receipt identifier is an internal log reference; a grand total
    # does not depend on it (Bug-11321).
    if any(len(part.rows) != 1 or len(part.columns) != 1 for part in parts):
        raise HTTPException(
            status_code=422,
            detail={"message": "Each governed grand total must return one row", "error_type": "composed_query_unsupported"},
        )
    part_labels = [part.columns[0] for part in parts]
    columns = disambiguate_column_names(part_labels)
    outputs = list(zip(columns, part_labels, parts, strict=True))
    field_ids = None if any(part.bound_field_ids is None for part in parts) else sorted({
        field_id for part in parts for field_id in (part.bound_field_ids or [])
    })
    source_columns = None if any(part.bound_source_columns is None for part in parts) else [
        column for part in parts for column in (part.bound_source_columns or [])
    ]
    rows = [{name: part.rows[0][label] for name, label, part in outputs}]
    # The parser owns validation of LIMIT/OFFSET and equivalent FETCH forms.
    offset, limit = logical_query.offset or 0, logical_query.limit
    rows = rows[offset:] if limit is None else rows[offset:offset + limit]
    answer = ExecuteResponse(
        rows=rows,
        columns=columns, bound_field_ids=field_ids,
        column_roles={name: part.column_roles[label] for name, label, part in outputs if label in part.column_roles},
        column_types={name: part.column_types[label] for name, label, part in outputs if label in part.column_types},
        bound_source_columns=source_columns, route_type="composite",
        output_measures=(
            {name: part.output_measures[label]
             for name, label, part in outputs if label in part.output_measures}
            if all(part.output_measures is not None for part in parts) else None
        ),
        reason=_owner_api_composite_execution._composite_reason(parts, reason="side-by-side governed grand totals"),
        comparison_unavailable=_owner_api_composite_execution._comparison_unavailable(parts),
        aggregate_id=None,
        execution_ms=sum(part.execution_ms for part in parts),
        bytes_processed=sum(part.bytes_processed for part in parts), rows_returned=len(rows),
        security_rules_applied=sorted({rule for part in parts for rule in part.security_rules_applied}),
        part_receipt_ids=[str(part.receipt_id) for part in parts if part.receipt_id],
        **_owner_api_query_contracts._composite_part_evidence(parts),
    )
    if body.client_kind == "headless":
        from shared.db.runtime import receipt_content_hash

        scopes = [part._result_security_scope for part in parts]
        if all(scope is not None for scope in scopes):
            answer._result_security_scope = receipt_content_hash({"parts": scopes})
    return answer
