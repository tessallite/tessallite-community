"""Native comparison of a bounded, already-governed shared text domain."""
from __future__ import annotations

from bisect import bisect_right
from collections.abc import Awaitable, Callable
from typing import Any

from fastapi import HTTPException
from sqlglot import exp

from shared.connector_qualify import identifier_node, is_text_type
from shared.schemas.connection_type import normalize_connection_type
from shared.semantic.sql_nodes import bare_alias, ordered, render
from shared.source_executor import BigQueryComparisonRequestTooLarge
from shared.type_family import parse_scalar_type
from src.api.discover_members import _execute_member_query
from src.api.query_contracts import ExpectedDeploymentBinding
from src.execution.member_comparison import (
    MEMBER_ANCHOR, MemberKey, member_transport, native_member_input,
)
from src.semantic.conformed_binding import resolve_conformed_binding


async def _bounded_prefix(
    keys: list[MemberKey],
    sizes: dict[MemberKey, int],
    budget: int,
    limit: int,
    compare: Callable[[list[MemberKey], int], Awaitable[list[int]]],
    max_rows: int,
) -> list[MemberKey]:
    """Sort bounded runs and merge their prefixes using source comparison."""
    offsets = _byte_offsets(keys, sizes)
    if offsets[-1] <= budget and len(keys) <= max_rows:
        return [keys[slot] for slot in await compare(keys, limit)]

    runs = []
    start = 0
    while start < len(keys):
        end = bisect_right(offsets, offsets[start] + budget, hi=min(len(offsets), start + max_rows + 1)) - 1
        if end == start:
            raise HTTPException(422, "A shared text member exceeds the source input budget")
        batch = keys[start:end]
        runs.append([batch[slot] for slot in await compare(batch, limit)])
        start = end

    while len(runs) > 1:
        merged = [
            await _merge_prefix(left, right, sizes, budget, limit, compare, max_rows)
            for left, right in zip(runs[::2], runs[1::2])
        ]
        if len(runs) % 2:
            merged.append(runs[-1])
        runs = merged
    return runs[0]


def _byte_offsets(run: list[MemberKey], sizes: dict[MemberKey, int]) -> list[int]:
    offsets = [0]
    for key in run:
        offsets.append(offsets[-1] + sizes[key])
    return offsets


async def _merge_prefix(left, right, sizes, budget, limit, compare, max_rows) -> list[MemberKey]:
    left_offsets, right_offsets = _byte_offsets(left, sizes), _byte_offsets(right, sizes)
    first = second = 0
    prefix = []
    while first < len(left) and second < len(right) and len(prefix) < limit:
        left_head, right_head = sizes[left[first]], sizes[right[second]]
        if left_head + right_head > budget:
            raise HTTPException(422, "Shared text members cannot be compared within the source input budget")
        # Reserve space for both heads. Give the right run any space the left
        # run could not use while staying near an even split of the budget.
        left_budget = max(left_head, min(budget // 2, budget - right_head))
        left_end = bisect_right(
            left_offsets, left_offsets[first] + left_budget,
            hi=min(len(left_offsets), first + max_rows),
        ) - 1
        right_budget = budget - (left_offsets[left_end] - left_offsets[first])
        right_end = bisect_right(
            right_offsets, right_offsets[second] + right_budget,
            hi=min(len(right_offsets), second + max_rows - (left_end - first) + 1),
        ) - 1
        left_start, right_start = first, second
        left_count = left_end - left_start
        window = left[left_start:left_end] + right[right_start:right_end]
        for slot in await compare(window, limit - len(prefix)):
            if slot < left_count:
                if slot != first - left_start:
                    raise HTTPException(422, "Shared text source ordering changed during comparison")
                first += 1
            else:
                if slot != left_count + second - right_start:
                    raise HTTPException(422, "Shared text source ordering changed during comparison")
                second += 1
            prefix.append(window[slot])
            # The next unseen key in the exhausted window can precede the
            # other window's remaining keys. Compare again before emitting it.
            if ((first == left_end and first < len(left))
                    or (second == right_end and second < len(right))):
                break
    remaining = limit - len(prefix)
    if remaining:
        prefix.extend((left[first:] if second == len(right) else right[second:])[:remaining])
    return prefix


async def native_text_binding(body, db, model, shape, field, binding):
    """Find the physical type and connector for an admitted conformed binding."""
    from src.routing.cross_connection_parity import text_column_source

    pinned = [key for key, row in getattr(shape, "conformed_bindings_by_id", {}).items()
              if str(row.get("conformed_dimension_id")) == field.id
              and str(row.get("fact_group_id")) == binding.fact_group_id
              and str(row.get("dimension_id")) == binding.dimension.id]
    if len(pinned) != 1:
        raise HTTPException(422, "Shared text collation requires one pinned native binding")
    key = resolve_conformed_binding(
        shape=shape, model_id=body.model_id, fact_group_id=binding.fact_group_id,
        conformed_dimension_id=field.id, binding_id=pinned[0], grain_rank=0,
        model_label=model.slug,
    )
    declaration = shape.columns_by_id[key.key_column_id].get("data_type")
    if not is_text_type(declaration):
        raise HTTPException(422, "Shared text collation requires physical text keys")
    _, connection, _ = await text_column_source(db, model, shape, key.key_table_id)
    return key.dimension_name, declaration, normalize_connection_type(connection.connection_type)


async def order_shared_text_members(
    body, db, *, model, shape, field, bindings, values, cap,
    version, epoch, current_user, persona, principal, execute_child=None,
) -> list[Any]:
    """Prove the finite prefix under every contributing source column.

    Complete child domains precede this call. NULLIF(key,key) is always NULL
    but retains the native column comparison context; COALESCE transfers that
    context to already-returned keys without adding a model population. A
    constant branch can lose that context during source simplification.
    """
    if not version or epoch is None:
        raise HTTPException(409, "Shared text comparison requires a pinned deployed model")
    if len(values) == 1:
        return list(values)
    expected = ExpectedDeploymentBinding(
        model_id=body.model_id, deployed_version_id=version, deploy_epoch=epoch,
    )
    count_name = "_member_key_count" + ("_" if field.name.casefold() == "_member_key_count" else "")
    slot_name = "_member_key_slot" + ("_" if field.name.casefold() == "_member_key_slot" else "")
    # A non-NULL first row fixes the literal column's text type on sources
    # that infer UNION or VALUES types from the first arm.
    keys = [value for value in values if value is not None]
    if None in values:
        keys.append(None)
    ordered_members = None
    for binding in bindings:
        dimension_name, declaration, connector = await native_text_binding(body, db, model, shape, field, binding)
        native_type = parse_scalar_type(declaration)
        fixed_width = native_type is not None and native_type.this in {exp.DType.CHAR, exp.DType.BPCHAR}
        width = None
        if fixed_width:
            # Spark RPAD takes a character count. Keep the width constant
            # across batches so sorting and merging use the same comparison.
            width = max(
                len(key) if connector in {"hadoop_spark", "databricks"} else len(key.encode("utf-8"))
                for key in keys if key is not None
            )
        transport = member_transport(connector)
        sizes, budget = transport.windows(keys)
        available = budget
        choices = {**(body.model_fact_groups or {}), body.model_id: binding.fact_group_id}
        comparison_body = body.model_copy(
            update={"fact_group_id": binding.fact_group_id, "model_fact_groups": choices},
        )

        async def compare(batch: list[MemberKey], limit: int) -> list[int]:
            nonlocal available
            sql = render(_member_comparison(
                field.name, model.slug, dimension_name, count_name, slot_name, limit,
                width=max(1, width) if width is not None else None,
            ))
            with native_member_input(declaration, connector, batch):
                try:
                    child = await _execute_member_query(
                        comparison_body, db, sql, current_user=current_user, persona=persona, principal=principal,
                        execute_child=execute_child, force_route="source", caption_dimensions=[],
                        expected_deployments={body.model_id: expected},
                    )
                except HTTPException as exc:
                    # Execute wraps a wire-size refusal in HTTP 413. Only that
                    # refusal can lower the input budget for a retry.
                    cause = exc.__cause__ or exc.__context__
                    while cause is not None and not isinstance(cause, BigQueryComparisonRequestTooLarge):
                        cause = cause.__cause__ or cause.__context__
                    if cause is not None:
                        available = sum(sizes[key] for key in batch) - cause.excess_bytes
                    raise
            if child.executed_deployed_version_id != version or child.executed_deploy_epoch != epoch:
                raise HTTPException(409, "Deployed model changed; reload its field surface")
            if child.route_type != "source" or child.truncated:
                raise HTTPException(422, "Shared text comparison requires a complete source prefix")
            if any(row.get(count_name) != 1 for row in child.rows):
                raise HTTPException(422, "Shared text source equality would collapse distinct member identities")
            slots = [row.get(slot_name) for row in child.rows]
            if (len(slots) != min(len(batch), limit)
                    or any(type(slot) is not int or not 0 <= slot < len(batch) for slot in slots)
                    or len(set(slots)) != len(slots)
                    or any(row.get(field.name) != "1" for row in child.rows)):
                raise HTTPException(422, "Shared text comparison did not preserve its governed keys")
            return slots

        while True:
            try:
                prefix = await _bounded_prefix(
                    keys, sizes, budget, cap + 1, compare, transport.max_rows or len(keys),
                )
                break
            except HTTPException:
                if available >= budget:
                    raise
                budget = available
        if ordered_members is not None and prefix != ordered_members:
            raise HTTPException(422, "Shared text source collations disagree on member ordering")
        ordered_members = prefix
    return ordered_members or []


def _member_comparison(
    key_name, model_slug, dimension_name, count_name, slot_name, limit, *, width,
):
    """Compare in the native column's context and retain each input's identity."""
    def key(table=None):
        return exp.Column(this=identifier_node(key_name), table=exp.to_identifier(table) if table else None)

    dimension = exp.Column(this=identifier_node(dimension_name))
    anchor_row = (exp.select(exp.alias_(dimension.copy(), identifier_node(key_name)))
                  .from_(exp.Table(this=identifier_node(model_slug)))
                  .group_by(dimension.copy()).limit(1))
    slot = exp.column("slot", table="keys")
    # Only the input relation's shape enters persona binding. Its data stays
    # request-local until the SQLGlot render and source execution boundaries.
    keys = bare_alias(exp.Values(
        expressions=[exp.Tuple(expressions=[
            exp.Cast(this=exp.Null(), to=exp.DataType.build("text")),
            exp.Literal.number(0),
        ])],
        alias=exp.TableAlias(this=exp.to_identifier("keys"),
                             columns=[exp.to_identifier("value"), exp.to_identifier("slot")]),
    ))
    compared = exp.Coalesce(
        this=exp.Nullif(this=key(MEMBER_ANCHOR), expression=key(MEMBER_ANCHOR)),
        expressions=[exp.column("value", table="keys")],
    )
    if width is not None:
        # Compare as blank-padded text without shortening keys from a wider
        # peer. The slot keeps any padding added by the cast out of the result.
        compared = exp.Cast(this=compared, to=exp.DataType.build(f"CHAR({width})", dialect="postgres"))
    member_keys = (
        exp.select(exp.alias_(compared, identifier_node(key_name)),
                   exp.alias_(slot, identifier_node(slot_name)))
        .from_(bare_alias(exp.Subquery(this=anchor_row, alias=exp.TableAlias(this=exp.to_identifier(MEMBER_ANCHOR)))))
        .join(keys, join_type="CROSS")
    )
    return (
        exp.select(key(), exp.alias_(exp.Count(this=exp.Star()), identifier_node(count_name)),
                   exp.alias_(exp.Min(this=exp.Column(this=identifier_node(slot_name))), identifier_node(slot_name)))
        .from_(bare_alias(exp.Subquery(this=member_keys, alias=exp.TableAlias(this=exp.to_identifier("member_keys")))))
        .group_by(key()).order_by(ordered(key(), "ASC", nulls_first=False)).limit(limit)
    )
