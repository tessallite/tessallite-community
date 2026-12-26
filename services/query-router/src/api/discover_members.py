"""Member discovery and member captions (display columns) for execute and discover requests (Bug-10470: split out of ``routes``)."""
from __future__ import annotations

import dataclasses
import time
import uuid
from types import SimpleNamespace
from typing import Any
from typing import Optional

from fastapi import HTTPException
from fastapi import status
from sqlalchemy.ext.asyncio import AsyncSession

from shared.auth.middleware import CurrentUser
from shared.db.models import Model
from shared.db.models import QueryLog
from shared.error_sanitizer import client_status_code
from shared.source_executor import QueryTimeoutError
from shared.spark_timestamp_result import SparkInstant
from src.api._sql_disclosure import row_security_misconfigured_detail
from src.api._sql_disclosure import source_error_detail
from src.api.filter_contract import SemanticFilter
from src.api.filter_contract import build_logical_filters
from src.api.query_contracts import DeployedSnapshotConflict
from src.api.query_contracts import DiscoverMembersRequest
from src.api.query_contracts import DiscoverMembersResponse
from src.execution.dispatcher import member_lookahead, model_result_max_rows
from src.ir.logical_query import DeployedSnapshotUnavailableError
from src.ir.logical_query import LogicalFilter
from src.ir.logical_query import LogicalQuery
from src.ir.logical_query import ModelNotDeployedError
from src.ir.logical_query import SelectExpression
from src.ir.logical_query import SemanticBindingError
from src.ir.logical_query import UnsupportedComposedQueryError
from src.ir.logical_query import set_history_text
from src.routing.artifact_generation_guard import ArtifactGenerationChangedError
from src.security import Principal
from src.security import RowSecurityCompileError


async def _log_discover_members_early_exit(
    db: AsyncSession,
    model_id: str,
    user_identity: str,
    fingerprint: str,
    dim_name: str,
    *,
    error_type: str,
    error_detail: str,
) -> None:
    """Bug-5415: persist a QueryLog row for discover-members early exits.

    The normal success path logs via ``log_query`` with a full BoundQuery.
    The early-exit paths (SemanticBindingError, no resolved dimensions)
    have no bound query, so this lightweight helper writes a minimal row
    so the failure is observable in query history and audit logs.
    """
    try:
        entry = QueryLog(
            model_id=uuid.UUID(model_id),
            user_identity=user_identity,
            actor_identity=_owner_logging_query_logger.query_actor_identity(user_identity),
            actor_account_id=_owner_logging_query_logger.query_actor_account_id(),
            display_identity=_owner_logging_query_logger.query_display_identity(),
            protocol="discover_members",
            raw_query=f"DISCOVER_MEMBERS({dim_name})",
            query_fingerprint=fingerprint,
            route_type="discover_members",
            execution_ms=0,
            rows_returned=0,
            bytes_processed=0,
            status="error",
            error_type=error_type,
            error_detail=error_detail[:4000],
        )
        db.add(entry)
        await db.commit()
    except Exception:
        _owner_api_query_failure_log.logger.warning("Failed to log discover_members early exit", exc_info=True)
        await db.rollback()


_DISCOVER_DISPLAY_ALIAS = "__display_caption"


# Bug-8285: the companion caption-column suffix. The gateway reads each pairing
# from ``ExecuteResponse.caption_columns`` (Bug-10652), so the alias is only a
# readable default; it is made unique when it clashes (Bug-11538).
_EXECUTE_CAPTION_SUFFIX = "__caption"


def _level_display_column_id(bound: Any, key_dim: Any) -> Any | None:
    """The caption column of the hierarchy level a dimension is the key of.

    Owner decision 2026-10-01 (Bug-10627): member captions (key/name pairing)
    belong only to HIERARCHY LEVELS that declare a display attribute
    (``HierarchyLevelAttribute.role == "display"``). A flat dimension shows its
    own value; ``Dimension.display_column_id`` no longer pairs captions.

    Decided from declared ids only, against the deployed snapshot the query is
    bound to: a hierarchy-level dimension uses its own level
    (``hierarchy_level_id``); any other dimension uses the levels whose key
    attribute is the dimension's own attribute (same source kind and id).
    Exactly one distinct physical display column must result; none, several
    (levels disagree) or a display attribute that is not a physical column
    yields ``None`` and the member shows its key. Names are never compared.
    """
    shape = getattr(bound, "deployed_shape", None)
    hierarchy_rows = getattr(shape, "hierarchy_rows", None) if shape is not None else None
    if not hierarchy_rows:
        return None
    level_id = getattr(key_dim, "hierarchy_level_id", None)
    uda_id = getattr(key_dim, "user_defined_attribute_id", None)
    column_id = getattr(key_dim, "source_column_id", None)
    if uda_id is not None:
        key = ("user_defined_attribute", str(uda_id))
    elif column_id is not None:
        key = ("physical_column", str(column_id))
    else:
        return None
    found: set[str] = set()
    for hierarchy in hierarchy_rows:
        if not isinstance(hierarchy, dict):
            continue
        for level in hierarchy.get("levels") or []:
            if not isinstance(level, dict):
                continue
            if level_id is not None:
                if str(level.get("id")) != str(level_id):
                    continue
            elif (
                str(level.get("key_attribute_source") or ""),
                str(level.get("key_attribute_id")),
            ) != key:
                continue
            for attribute in level.get("attributes") or []:
                if not isinstance(attribute, dict) or attribute.get("role") != "display":
                    continue
                attribute_id = attribute.get("attribute_id")
                if attribute_id is None:
                    continue
                if attribute.get("attribute_source") != "physical_column":
                    found.add(f"unsupported:{attribute_id}")
                    continue
                if (str(attribute.get("attribute_source")), str(attribute_id)) == key:
                    continue  # the key itself is not a caption
                found.add(str(attribute_id))
    if len(found) != 1:
        return None
    (only,) = found
    if only.startswith("unsupported:"):
        return None
    try:
        return uuid.UUID(only)
    except ValueError:
        return only  # a non-UUID id passes through, as the snapshot carries it


def _execute_caption_columns(
    bound: Any,
    columns: list[str],
    rows: list[dict] | None = None,
    caption_dimensions: list[str] | None = None,
) -> dict[str, str] | None:
    """Publish declared captions and the source-local display of Spark keys."""
    declared = getattr(bound, "execute_caption_columns", None)
    present = set(columns)
    out = {k: v for k, v in (declared or {}).items() if v in present} if isinstance(declared, dict) else {}
    if rows and caption_dimensions:
        taken = {name.casefold() for name in present}
        for name in dict.fromkeys(caption_dimensions):
            if name not in present:
                continue
            if name in out:
                for row in rows:
                    caption = row.get(out[name])
                    if isinstance(caption, SparkInstant):
                        row[out[name]] = str(caption)
            elif any(isinstance(row.get(name), SparkInstant) for row in rows):
                alias = _available_caption_alias(name, taken)
                taken.add(alias.casefold())
                columns.append(alias)
                out[name] = alias
                for row in rows:
                    value = row.get(name)
                    row[alias] = str(value) if isinstance(value, SparkInstant) else None
    return out or None


def _available_caption_alias(name: str, taken: set[str]) -> str:
    alias = f"{name}{_EXECUTE_CAPTION_SUFFIX}"
    suffix = 1
    while alias.casefold() in taken:
        suffix += 1
        alias = f"{name}{_EXECUTE_CAPTION_SUFFIX}_{suffix}"
    return alias


async def _augment_execute_with_caption_columns(
    bound: Any,
    db: AsyncSession,
    caption_dimensions: list[str] | None,
    *,
    persona: Any | None = None,
) -> list[str]:
    """Bug-8285: project each requested dimension's DISPLAY column into the bound
    execute query as a companion resolved column ``<dim>__caption`` so the XMLA
    Execute axis renders friendly member captions instead of raw keys.

    Owner decision 2026-10-01 (Bug-10627): the display column is the declared
    display attribute of the HIERARCHY LEVEL the dimension keys
    (``_level_display_column_id``). A flat dimension's ``display_column_id`` is
    not used: a flat dimension groups and shows its own value only.

    This is the PRODUCER half of the caption contract. The gateway
    (``xmla_server._mdx_to_sql``) emits ``SELECT "<dim>", <aggs> ... GROUP BY
    "<dim>"`` with NO display column — a raw unresolved projection would break the
    binder — so the display column is added here, AFTER binding, exactly the way
    ``_augment_discover_with_display_column`` (Bug-5434) does it for the flat
    member-discovery path, but for every axis dimension of the multi-dimension
    GROUP BY execute path:

      - a synthetic resolved dimension whose ``source_column_id`` is the display
        column, named ``<dim>__caption`` so the source rewriter emits it into
        SELECT (as a standalone item);
      - a passthrough ``SelectExpression`` aliased ``<dim>__caption`` so the
        rewriter treats it as a standalone SELECT item (dimensions are otherwise
        GROUP-BY-only);
      - the alias appended to ``logical_query.grain`` so the display column ALSO
        lands in GROUP BY. This is mandatory on the execute path (unlike the
        DISTINCT discover path, which emits no GROUP BY): the source rewriter
        builds GROUP BY strictly from ``grain`` (``source_sql`` grain_group_exprs),
        so a display column added to SELECT but NOT to grain would be an ungrouped,
        non-aggregated column under a GROUP BY — a hard source-DB error (42803),
        turning a working pivot into a fault. The display column is 1:1 with the
        key, so grouping by (key, display) yields the same rows as grouping by the
        key alone — no row multiplication. The source rewriter projects and
        groups the display value with a missing, empty or blank value as one
        (NULL), since each renders as the member key.

    Because the display column enters ``grain`` (which also drives aggregate
    matching), a captioned pivot deterministically source-routes rather than
    matching an aggregate that lacks the display column. That is a performance
    trade-off, not a correctness one (source returns correct rows); tracked
    separately for optimisation.

    The consumer (``mdx_execute._normalize_member_captions``) reads the
    ``<dim>__caption`` column per row to emit UName=key, Caption=display.

    Engine-safe: only the bound query (data) is mutated; the binder, router and
    rewriter engines are untouched. Returns the list of caption aliases added
    (for logging / tests). A dimension is skipped silently when it is not
    resolved, is not part of the query's GROUP BY grain (so a grouped caption
    cannot be projected without changing results / faulting), is not the key of
    a hierarchy level with exactly one display attribute, or whose display column
    is not in the bound snapshot.
    """
    added: list[str] = []
    if not caption_dimensions or not getattr(bound, "resolved_dimensions", None):
        return added
    from shared.connector_qualify import quote_identifier
    lq = bound.logical_query
    grain = list(getattr(lq, "grain", None) or [])
    # The execute pivot path always carries a GROUP BY (it aggregates measures),
    # so grain is non-empty. Only caption a dimension that is actually in that
    # GROUP BY — projecting a display column for an ungrouped dimension would
    # fault (ungrouped column) or multiply rows. When there is no GROUP BY at all
    # (grain empty) there is nothing to add a companion grouped column to.
    if not grain:
        return added
    grain_set = set(grain)
    wanted = {str(d) for d in caption_dimensions}
    # Snapshot the original resolved dims — never iterate while appending.
    originals = list(bound.resolved_dimensions)
    # Bug-11538: every name already projected or bound. A caption alias that
    # equals one of them (a measure named ``product__caption``) would replace
    # that column in the result, so the alias is made unique instead; the
    # gateway reads the pairing from ``caption_columns``, not from the name.
    taken = {
        str(n).casefold()
        for n in (
            *grain,
            *(getattr(se, "alias", None) or getattr(se, "inner_column", None)
              for se in (getattr(lq, "select_expressions", None) or [])),
            *(getattr(d, "name", None) for d in originals),
            *(getattr(m, "name", None)
              for m in (getattr(bound, "resolved_measures", None) or [])),
        )
        if n
    }
    captioned: set[str] = set()
    for key_dim in originals:
        name = getattr(key_dim, "name", None)
        if name is None or str(name) not in wanted or str(name) in captioned:
            continue
        if str(name) not in grain_set:
            continue
        display_column_id = _level_display_column_id(bound, key_dim)
        if display_column_id is None:
            continue
        alias = _available_caption_alias(name, taken)
        display_dim = SimpleNamespace(
            id=None,
            caption_of_dimension_id=getattr(key_dim, "id", None),
            name=alias,
            source_column_id=display_column_id,
            user_defined_attribute_id=None,
            calc_expression=None,
            is_invalid=False,
        )
        display_dim = await _owner_security_persona_gate.bind_optional_caption(
            bound, display_dim, db, persona=persona,
        )
        if display_dim is None:
            continue
        taken.add(alias.casefold())
        captioned.add(str(name))
        bound.resolved_dimensions.append(display_dim)
        # Bug-10652: published on ExecuteResponse.caption_columns.
        captions = getattr(bound, "execute_caption_columns", None)
        if not isinstance(captions, dict):
            captions = {}
            bound.execute_caption_columns = captions
        captions[str(name)] = alias
        # FactGroup selection resolves every GROUP BY name through this bound
        # lookup. The caption is a projection of the already-bound display
        # column, so carry that exact lineage into the lookup as well.
        bound.resolved_dimensions_by_name[alias] = display_dim
        lq.select_expressions.append(
            SelectExpression(
                raw_text=quote_identifier("postgresql", alias),
                alias=alias,
                classification="passthrough",
                agg_function=None,
                inner_column=alias,
                inner_literal=None,
            )
        )
        grain.append(alias)
        grain_set.add(alias)
        added.append(alias)
    # Write the extended grain back so GROUP BY (built from grain) includes the
    # display columns. Reassigned (not just mutated) so the change is visible even
    # if grain was an immutable/foreign sequence.
    if added:
        lq.grain = grain
    return added


async def _augment_discover_with_display_column(
    bound: Any,
    db: AsyncSession,
    *,
    persona: Any | None = None,
) -> str | None:
    """Bug-5434: if the discovered dimension is the key of a hierarchy level that
    declares a display attribute (owner decision 2026-10-01, Bug-10627; a flat
    dimension's ``display_column_id`` is not used), add that column to the bound
    query so the source rewriter selects it DISTINCT alongside the key.

    Appends:
      - a synthetic resolved dimension whose ``source_column_id`` is the display
        column (so ``_build_dimension_select_pieces`` emits the column), named
        with a fixed internal alias that cannot collide with a user dimension;
      - a passthrough ``SelectExpression`` for that alias so the rewriter marks
        it a standalone SELECT column (otherwise dimensions are GROUP-BY-only).

    Returns the internal alias the result rows will carry the display value under,
    or ``None`` when the dimension has no display column (the legacy path).

    Engine-safe: only the bound query (data) is mutated here; the binder, router
    and rewriter are not modified.
    """
    if not bound.resolved_dimensions:
        return None
    key_dim = bound.resolved_dimensions[0]
    display_column_id = _level_display_column_id(bound, key_dim)
    if display_column_id is None:
        return None
    alias = _DISCOVER_DISPLAY_ALIAS
    # Synthetic resolved dimension for the display column. Mirrors the fields the
    # source rewriter reads on a resolved dimension (name, source_column_id,
    # user_defined_attribute_id, calc_expression, is_invalid).
    display_dim = SimpleNamespace(
        id=None,
        name=alias,
        source_column_id=display_column_id,
        user_defined_attribute_id=None,
        calc_expression=None,
        is_invalid=False,
    )
    display_dim = await _owner_security_persona_gate.bind_optional_caption(
        bound, display_dim, db, persona=persona,
    )
    if display_dim is None:
        return None
    bound.resolved_dimensions.append(display_dim)
    # Passthrough SELECT expression so the rewriter treats the display column as a
    # standalone SELECT item (not GROUP-BY-only) and aliases it by ``alias``.
    bound.logical_query.select_expressions.append(
        SelectExpression(
            raw_text=alias,
            alias=None,
            classification="passthrough",
            agg_function=None,
            inner_column=alias,
            inner_literal=None,
        )
    )
    return alias


def _discover_members_refusal(exc: SemanticBindingError) -> HTTPException:
    """Bug-10526: member discovery that cannot bind or select its FactGroup
    refuses with a typed 422, as the composed refusals do."""
    return HTTPException(
        status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
        detail={"message": str(exc), "error_type": "binding_error"},
    )


def _flat_attribute_members(
    rows: list[dict], dim_name: str, display_alias: Optional[str], *,
    jsonb_member: bool = False,
) -> tuple[list[dict], list[str]]:
    """The members of one attribute and its one level, named after the attribute.

    Bug-11502: a model hierarchy built on the same column has levels of its
    own; the attribute's members are not on them.
    """
    members = []
    for i, row in enumerate(rows):
        # Source adapters may return the selected column under its physical
        # result name rather than the semantic dimension alias. Discovery is a
        # one-column query here, so preserve its sole value when the alias is
        # absent instead of silently publishing an empty member.
        raw_val = row.get(dim_name) if dim_name in row else next(iter(row.values()), None)
        val, ref_value = _discovery_member_value(
            raw_val, jsonb_member=jsonb_member,
        )
        str_val = "" if val is None else str(val)
        # Bug-5434: when a distinct display column was selected, surface its value
        # as the member CAPTION (the gateway emits it as MEMBER_NAME) while the key
        # value remains the member identity (MEMBER_KEY / name). When no display
        # column is configured, caption falls back to the key.
        member = {
            "name": str_val,
            "key": str_val,
            "value": val,
            "member_ref": _wizard_member_ref(dim_name, ref_value, jsonb_member=jsonb_member),
            "level": dim_name,
            "ordinal": i,
            "parent": "",
        }
        if display_alias is not None:
            disp_val = row.get(display_alias)
            member["caption"] = str(disp_val) if disp_val is not None and str(disp_val).strip() else str_val
        members.append(member)
    return members, [dim_name]



async def _execute_member_query(
    body: DiscoverMembersRequest, db: AsyncSession, raw_query: str, *,
    current_user: CurrentUser, persona: Any | None, principal: Principal | None,
    execute_child: Any | None = None, **overrides: Any,
):
    """Keep all governed member reads on the same Execute context relay."""
    import src.api.query_execution as query_execution

    request = _owner_api_query_contracts.ExecuteRequest(
        model_id=body.model_id, protocol="jdbc", raw_query=raw_query,
        expected_deployed_version_id=body.expected_deployed_version_id,
        persona_id=body.persona_id, session_vars=body.session_vars,
        fact_group_id=body.fact_group_id, model_fact_groups=body.model_fact_groups,
        model_personas=body.model_personas, **overrides,
    )
    with member_lookahead():
        if execute_child is not None:
            return await execute_child(request)
        return await query_execution._handle_execute(
            request, db, user_identity=current_user.email, current_user=current_user,
            principal=principal, persona=persona,
            persona_id=str(persona.id) if persona else body.persona_id,
            tenant_id=current_user.tenant_id,
        )


def _member_search_filters(body: DiscoverMembersRequest) -> list[LogicalFilter]:
    """The caller's member search as the governed ``contains`` filter.

    The text is matched literally (its LIKE wildcards are escaped) against
    each member's text form, so numbers, UUIDs and other types are found too,
    inside the persona-bound member query, before the limit is applied.
    """
    if not body.search:
        return []
    return [dataclasses.replace(search, text_match=True) for search in build_logical_filters([SemanticFilter(
        dimension=body.dimension_name, operator="contains", value=body.search,
    )])]


async def member_discovery_limit(db: AsyncSession, model_id: uuid.UUID) -> int:
    return min(
        _owner_config_settings.get_settings().MEMBER_DISCOVERY_LIMIT,
        await model_result_max_rows(db, model_id),
    )


async def _handle_discover_members(
    body: DiscoverMembersRequest,
    db: AsyncSession,
    *,
    current_user: CurrentUser,
    persona: Any | None = None,
    principal: Principal | None = None,
    offset: int = 0,
    include_lookahead: bool = False,
    execute_child: Any | None = None,
    shared_text_binding: tuple | None = None,
) -> DiscoverMembersResponse:
    import src.api.routed_execution as routed_execution

    import hashlib

    max_members = await member_discovery_limit(db, uuid.UUID(body.model_id))
    cap = min(body.limit or max_members, max_members)
    if getattr(body, "execution_context", False):
        # Bug-10783: navigation needs the complete governed level sequence,
        # independently of populated cells. Re-enter the existing Execute owner
        # for parameter, persona, RLS, size and deployment-binding semantics.
        from contextlib import nullcontext
        from sqlglot import exp
        from shared.connector_qualify import identifier_node
        from shared.semantic.sql_nodes import render
        from src.rewrite.conditions import text_form
        model = await db.get(Model, uuid.UUID(body.model_id))
        if model is None:
            raise HTTPException(status_code=404, detail="Model not found")
        def key():
            return exp.Column(this=identifier_node(body.dimension_name))

        relation = exp.Table(this=identifier_node(model.slug))
        source_only = {}
        member_input = nullcontext()
        if shared_text_binding is not None:
            from src.api.shared_text_members import native_text_binding
            from src.execution.member_comparison import MEMBER_ANCHOR, native_member_input

            dimension_name, declaration, connector = await native_text_binding(
                body, db, model, *shared_text_binding,
            )
            # Keep the native column available to the target renderer before
            # the outer grouping. Both levels still bind over the persona.
            dimension = exp.Column(this=identifier_node(dimension_name))
            relation = exp.select(exp.alias_(dimension, key().this)).from_(relation).subquery(MEMBER_ANCHOR)
            member_input = native_member_input(declaration, connector)
            source_only["force_route"] = "source"
        # Grouping permits the connector to express NULL placement as an
        # ordering expression without adding another result column.
        members = (exp.select(key()).from_(relation).group_by(key())
                   .order_by(exp.Ordered(this=key())).limit(cap + 1))
        for search in _member_search_filters(body):
            members = members.where(exp.Escape(
                this=exp.Like(this=text_form(key()), expression=exp.Literal.string(search.value)),
                expression=exp.Literal.string(search.like_escape),
            ))
        if offset:
            members = members.offset(offset)
        jsonb_member = await _discover_dimension_is_jsonb(
            db, model=model, dimension_name=body.dimension_name,
        )
        with member_input:
            executed = await _execute_member_query(
                body, db, render(members),
                current_user=current_user, persona=persona, principal=principal,
                execute_child=execute_child, **source_only,
            )
        # The conformed merge may consume the already-read spare key when its
        # own prefix reaches the cap and a source orders NULL first. Ordinary
        # callers still receive at most cap members. No extra source read.
        returned_cap = cap + int(include_lookahead and body.limit is not None)
        truncated = executed.truncated or len(executed.rows) > returned_cap
        # Completeness describes the caller's original prefix, not the
        # clamped SQL limit. Otherwise the spare row can prove that a public
        # response omitted a requested member while we still certify it.
        complete = (
            body.limit is not None
            and min(len(executed.rows), returned_cap) >= body.limit
        ) or not truncated
        members = []
        result_columns = list(executed.rows[0]) if executed.rows else [body.dimension_name]
        if body.dimension_name in result_columns:
            result_column = body.dimension_name
        elif len(result_columns) == 1:
            result_column = result_columns[0]
        else:
            raise HTTPException(422, "Execution-context discovery returned an ambiguous result shape")
        if any(list(row) != result_columns for row in executed.rows):
            raise HTTPException(422, "Execution-context discovery returned inconsistent result columns")
        # Bug-12453: a conformed field can have a synthetic name absent from
        # Dimension metadata. Execute's governed output type still describes
        # the raw driver value; decode it here, exactly once, for every child.
        jsonb_member = jsonb_member or (
            str((getattr(executed, "column_types", None) or {}).get(result_column) or "").strip().casefold() == "jsonb"
        )
        for index, row in enumerate(executed.rows[:returned_cap]):
            raw_value = row.get(result_column)
            value, ref_value = _discovery_member_value(
                raw_value, jsonb_member=jsonb_member,
            )
            display = "" if value is None else str(value)
            members.append({
                "name": display, "key": display, "value": value,
                "member_ref": _wizard_member_ref(body.dimension_name, ref_value, jsonb_member=jsonb_member),
                "level": body.dimension_name, "ordinal": index, "parent": "",
            })
        return DiscoverMembersResponse(
            members=members,
            levels=[body.dimension_name],
            truncated=truncated,
            complete=complete,
            executed_deployed_version_id=executed.executed_deployed_version_id,
            executed_deploy_epoch=executed.executed_deploy_epoch,
            security_rules_applied=executed.security_rules_applied,
        )

    dim_name = body.dimension_name
    search_filters = _member_search_filters(body)
    fp = hashlib.sha256(
        f"discover:{body.model_id}:{dim_name}"
        f"{f':search:{body.search}' if search_filters else ''}".encode()
    ).hexdigest()

    logical_query = LogicalQuery(
        model_id=body.model_id,
        protocol="discover_members",
        raw_query=f"DISCOVER_MEMBERS({dim_name})",
        requested_measures=[],
        requested_dimensions=[dim_name],
        filters=search_filters,
        grain=[],
        order_by=[(dim_name, "asc")],
        # The spare row distinguishes a full page from a partial domain.
        limit=cap + 1,
        offset=None,
        query_fingerprint=fp,
        has_distinct=True,
        select_expressions=[
            SelectExpression(
                raw_text=dim_name,
                alias=None,
                classification="passthrough",
                agg_function=None,
                inner_column=dim_name,
                inner_literal=None,
            ),
        ],
    )

    async def after_bind(bound, _persona):
        # DISCOVER_MEMBERS(...) is a logging label, not binder input SQL.
        set_history_text(bound.logical_query, logical_query.raw_query)
        return bool(bound.resolved_dimensions)

    display_alias = None

    async def before_group_selection(bound, prepared_persona):
        nonlocal display_alias
        # Keep hierarchy caption augmentation after persona default filters.
        display_alias = await _augment_discover_with_display_column(
            bound, db, persona=prepared_persona,
        )

    if principal is None:
        principal = Principal.from_current_user(current_user)
    try:
        prepared = await _owner_api_governed_query._prepare_governed_stages(
            dataclasses.replace(logical_query, raw_query=""), db,
            model_id=body.model_id, principal=principal, persona=persona,
            persona_id=body.persona_id,
            requested_fact_group_id=body.requested_group_for(body.model_id),
            after_bind=after_bind, before_group_selection=before_group_selection,
        )
    except _owner_api_governed_query.GovernedPreparationError as failure:
        e = failure.cause
        if failure.stage == "bind":
            if isinstance(e, DeployedSnapshotUnavailableError):
                raise DeployedSnapshotConflict(str(e)) from e
            if isinstance(e, ModelNotDeployedError):
                raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(e)) from e
        if failure.stage == "fact_group" and isinstance(e, RowSecurityCompileError):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=row_security_misconfigured_detail(e, surface="/discover/members"),
            ) from e
        if failure.stage in {"bind", "fact_group"}:
            if isinstance(e, UnsupportedComposedQueryError):
                raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=_owner_api_query_contracts._composed_query_unsupported_detail(e)) from e
            if isinstance(e, SemanticBindingError):
                await _log_discover_members_early_exit(
                    db, body.model_id, current_user.email, fp,
                    dim_name, error_type="binding_error", error_detail=str(e),
                )
                raise _discover_members_refusal(e) from e
        raise e

    bound, persona, compiled_rls = prepared.bound, prepared.persona, prepared.compiled_rls
    if not bound.resolved_dimensions:
        # Bug-5415: no resolved dimensions — log before returning empty.
        await _log_discover_members_early_exit(
            db, body.model_id, current_user.email, fp,
            dim_name, error_type="no_resolved_dimensions",
            error_detail=f"Dimension '{dim_name}' resolved to zero dimensions",
        )
        return DiscoverMembersResponse(members=[], levels=[], complete=True)

    try:
        # Member discovery routes like a normal SELECT DISTINCT <dim>: no
        # force_route. This lets a covering aggregate serve the member list
        # (a full GROUP BY over the fact carries every distinct value, so the
        # list stays complete) far faster than scanning the fact joined to the
        # dimension — the previous force_route="source" stalled Excel pivot
        # refreshes on high-cardinality dimensions.
        #
        # Completeness is preserved by the router's own gates, not by a hint:
        #   - Pockets are filtered slices. Member discovery carries no filters
        #     other than the caller's member search, so the pocket matcher
        #     admits only a pocket whose predicates that search implies; its
        #     DISTINCT is then the full searched set. A filtered pocket can
        #     never truncate the member list.
        #   - Aggregates have no build-time WHERE predicate, so DISTINCT over a
        #     covering aggregate equals DISTINCT over the source fact.
        #   - Bug-8018/Bug-8393: a principal with active row-security is NO LONGER
        #     forced to source here. `_route_with_row_security` attempts an
        #     RLS-safe pocket first, and it may serve one — but only after proving
        #     the pocket is a row-preserving `SELECT *` whose own row_manifest
        #     shows every security column materialised, with the same compiled
        #     predicate injected per scan. The member list is therefore still
        #     narrowed exactly as it would be on the source, so this is not a
        #     bypass; and the cache generation is re-proved at execution time
        #     (Bug-8392 for pockets, Bug-8457 for aggregates), which is why this
        #     function handles ArtifactGenerationChangedError below.
        decision = await _owner_routing_router.route_query(
            bound, db, principal=principal, persona=persona, row_security=compiled_rls,
        )
    except RowSecurityCompileError as e:
        # F-007-04: member discovery routes through route_query too, so a
        # misconfigured rule must fail closed here with a typed error rather
        # than a generic 500.
        # Bug-8809: identifier-free body; specifics go to the service log.
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=row_security_misconfigured_detail(
                e, surface="/discover/members",
            ),
        )
    except DeployedSnapshotUnavailableError as e:
        # Bug-8515 (shared-primitive sweep): member discovery routes through
        # ``route_query`` too, and it is an XMLA/BI-client surface — a 422 here
        # tells Excel the member request was malformed when the deployment is
        # unusable. Mirrors the bind-stage conflict a few lines above. MUST precede
        # ``except ValueError``.
        raise DeployedSnapshotConflict(str(e))
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(e),
        )

    start_ms = time.monotonic()
    tenant_id = current_user.tenant_id
    persona_uuid = persona.id if persona else None


    try:
        with member_lookahead():
            rows, bytes_processed, columns, _ = await routed_execution.execute_routed_query(bound, decision, db)
    except ArtifactGenerationChangedError as exc:
        # Bug-8392 (pocket) / Bug-8457 (aggregate): the cache artifact was
        # refreshed between admission and scan, so its member list may be a
        # different slice than the one proved to cover this query. Discard and
        # re-run the member discovery against the source — the same recovery
        # ``execute_with_observation`` applies, expressed here by forcing the
        # source route (member discovery has no cache-miss leg). Catches the
        # BASE error so the aggregate sibling takes the identical recovery
        # rather than escaping as a 502.
        _owner_api_query_failure_log.logger.warning(
            "Bug-8392/Bug-8457: cache artifact generation changed during member "
            "discovery (%s); re-routing to source", exc,
        )
        try:
            decision = await _owner_routing_router.route_query(
                bound, db, principal=principal, persona=persona,
                force_route="source",
            )
        except HTTPException:
            raise
        except DeployedSnapshotUnavailableError as snapshot_exc:
            # Bug-8515 (shared-primitive sweep): the Bug-8392 source re-route
            # re-enters ``route_query``, so it can fail closed on an unusable
            # deployed snapshot. Keep the Bug-7808 QueryLog contract but with
            # the typed conflict instead of the generic 502. MUST precede
            # ``except Exception``.
            _owner_api_query_failure_log.logger.error(
                "Bug-8515: member-discovery source re-route hit an unusable "
                "deployed snapshot: %s", snapshot_exc,
            )
            await _owner_api_query_failure_log._log_query_failure(
                db, current_user.email, tenant_id, bound, decision,
                start_ms, "snapshot_unavailable", str(snapshot_exc),
                persona_id=persona_uuid,
            )
            _mapped = DeployedSnapshotConflict(str(snapshot_exc))
            _mapped._tessallite_failure_logged = True  # type: ignore[attr-defined]
            raise _mapped
        except Exception as reroute_exc:
            # Bug-7808 discipline: a failure in the fallback re-route must still
            # produce a QueryLog row and a sanitized error, not a bare 500 with
            # no observability.
            _owner_api_query_failure_log.logger.error(
                "Bug-8392: source re-route failed after a pocket generation "
                "change: %s", reroute_exc, exc_info=True,
            )
            await _owner_api_query_failure_log._log_query_failure(
                db, current_user.email, tenant_id, bound, decision,
                start_ms, "routing_error", str(reroute_exc),
                persona_id=persona_uuid,
            )
            _mapped = HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail=source_error_detail(
                    reroute_exc, model_id=getattr(bound.model, "id", None), prefix="Failed to query members: ",
                ),
            )
            _mapped._tessallite_failure_logged = True  # type: ignore[attr-defined]
            raise _mapped
        try:
            with member_lookahead():
                rows, bytes_processed, columns, _ = await routed_execution.execute_routed_query(bound, decision, db)
        except HTTPException as retry_refusal:
            # Bug-8524: a typed refusal keeps its status, logged by its type.
            _error_type, _error_detail = _owner_api_query_failure_log._typed_refusal_log_fields(retry_refusal)
            await _owner_api_query_failure_log._log_query_failure(
                db, current_user.email, tenant_id, bound, decision,
                start_ms, _error_type, _error_detail, persona_id=persona_uuid,
            )
            retry_refusal._tessallite_failure_logged = True  # type: ignore[attr-defined]
            raise
        except Exception as retry_exc:
            _owner_api_query_failure_log.logger.error(
                "Failed to query members after pocket re-route: %s",
                retry_exc, exc_info=True,
            )
            await _owner_api_query_failure_log._log_query_failure(
                db, current_user.email, tenant_id, bound, decision,
                start_ms, _owner_api_query_failure_log._source_failure_type(retry_exc), str(retry_exc),
                persona_id=persona_uuid,
            )
            _mapped = HTTPException(
                status_code=client_status_code(retry_exc),
                detail=source_error_detail(
                    retry_exc, model_id=getattr(bound.model, "id", None), prefix="Failed to query members: ",
                ),
            )
            _mapped._tessallite_failure_logged = True  # type: ignore[attr-defined]
            raise _mapped
    except HTTPException as exc:
        # Bug-8524: a typed refusal raised while choosing the connection (no
        # source configured, several sources touched) keeps its own status and
        # body instead of becoming a 502 "Failed to query members".
        _error_type, _error_detail = _owner_api_query_failure_log._typed_refusal_log_fields(exc)
        await _owner_api_query_failure_log._log_query_failure(
            db, current_user.email, tenant_id, bound, decision,
            start_ms, _error_type, _error_detail, persona_id=persona_uuid,
        )
        exc._tessallite_failure_logged = True  # type: ignore[attr-defined]
        raise
    except QueryTimeoutError as exc:
        await _owner_api_query_failure_log._log_query_failure(
            db, current_user.email, tenant_id, bound, decision,
            start_ms, "timeout", str(exc), persona_id=persona_uuid,
        )
        _mapped = HTTPException(
            status_code=status.HTTP_408_REQUEST_TIMEOUT, detail=str(exc),
        )
        _mapped._tessallite_failure_logged = True  # type: ignore[attr-defined]
        raise _mapped
    except Exception as exc:
        _owner_api_query_failure_log.logger.error("Failed to query members: %s", exc, exc_info=True)
        await _owner_api_query_failure_log._log_query_failure(
            db, current_user.email, tenant_id, bound, decision,
            start_ms, _owner_api_query_failure_log._source_failure_type(exc), str(exc), persona_id=persona_uuid,
        )
        _mapped = HTTPException(
            status_code=client_status_code(exc),
            detail=source_error_detail(
                exc, model_id=getattr(bound.model, "id", None), prefix="Failed to query members: ",
            ),
        )
        _mapped._tessallite_failure_logged = True  # type: ignore[attr-defined]
        raise _mapped
    elapsed_ms = int((time.monotonic() - start_ms) * 1000)
    truncated = len(rows) > cap
    rows = rows[:cap]

    await _owner_logging_query_logger.log_query(
        db=db,
        bound_query=bound,
        decision=decision,
        execution_ms=elapsed_ms,
        rows_returned=len(rows),
        bytes_processed=bytes_processed,
        user_identity=current_user.email,
        persona_id=persona_uuid,
    )

    _owner_api_query_failure_log.logger.info(
        "[SOURCE_AUDIT] discoverMembers model=%s dim=%s user=%s",
        body.model_id, dim_name, current_user.email,
    )

    jsonb_member = await _discover_dimension_is_jsonb(
        db, model=bound.model, dimension_name=dim_name,
        bound_dimensions=bound.resolved_dimensions,
        shape=getattr(bound, "deployed_shape", None),
    )
    members, levels = _flat_attribute_members(
        rows, dim_name, display_alias, jsonb_member=jsonb_member,
    )

    return DiscoverMembersResponse(
        members=members,
        levels=levels,
        truncated=truncated,
        complete=not truncated,
        security_rules_applied=_owner_api_query_contracts._security_rule_ids(decision),
    )



async def _discover_dimension_is_jsonb(
    db: _owner_ext_asyncio.AsyncSession, *, model: _owner_typing.Any, dimension_name: str,
    bound_dimensions: list[_owner_typing.Any] | None = None,
    shape: _owner_typing.Any = None,
) -> bool:
    """Resolve the declared output type for one already-authorized member key.

    The type is the deployed one: the bound dimension (or the deployed
    dimension of that name) and its column or attribute are read from the
    deployed snapshot the member query is served from, never from draft rows.
    """
    if shape is None:
        from src.semantic.snapshot_resolver import resolve_deployed_shape

        shape = await resolve_deployed_shape(model, db)
    if shape is None:
        return False
    dim = next((d for d in (bound_dimensions or [])
                if str(getattr(d, "name", "")).casefold() == dimension_name.casefold()), None)
    if dim is None:
        dim = next((d for d in shape.dimensions if getattr(d, "name", None) == dimension_name), None)
    if dim is None:
        return False
    source_id = getattr(dim, "source_column_id", None)
    if source_id is not None:
        column = shape.columns_by_id.get(str(source_id))
        if column is not None:
            return str(column.get("data_type") or "").strip().casefold() == "jsonb"
    uda_id = getattr(dim, "user_defined_attribute_id", None)
    if uda_id is not None:
        uda = next((row for row in shape.user_defined_attribute_rows or []
                    if isinstance(row, dict) and str(row.get("id")) == str(uda_id)), None)
        if uda is not None:
            return str(uda.get("output_data_type") or "").strip().casefold() == "jsonb"
    return False

def _discovery_member_value(value: _owner_typing.Any, *, jsonb_member: bool) -> tuple[_owner_typing.Any, _owner_typing.Any]:
    """Return JSON-safe value and its typed member-reference value."""
    if not jsonb_member:
        return value, value
    from shared.typed_member_ref import JSON_NULL_MEMBER, decode_jsonb_source_value

    typed = decode_jsonb_source_value(value)
    if typed is JSON_NULL_MEMBER:
        return None, JSON_NULL_MEMBER
    return typed, typed

def _wizard_member_ref(dimension_name: str, value: _owner_typing.Any, *, jsonb_member: bool = False) -> str:
    """Publish the shared versioned gateway member token for formula consumers."""
    from shared.typed_member_ref import flat_member_name_tail

    dim = dimension_name.replace("]", "]]")
    return f"[{dim}].[{dim}].{flat_member_name_tail(value, jsonb_member=jsonb_member)}"

def _member_ref_is_json_null(member_ref: _owner_typing.Any) -> bool:
    """Inspect the existing typed key reference without changing response shape."""
    if not isinstance(member_ref, str):
        return False
    start = member_ref.rfind("[")
    end = member_ref.find("]", start + 1)
    if start < 0 or end < 0:
        return False
    token = member_ref[start + 1:end]
    from shared.typed_member_ref import JSON_NULL_MEMBER, decode_member_key_token
    return decode_member_key_token(token) is JSON_NULL_MEMBER

import shared.config.settings as _owner_config_settings
import sqlalchemy.ext.asyncio as _owner_ext_asyncio
import src.api.governed_query as _owner_api_governed_query
import src.api.query_contracts as _owner_api_query_contracts
import src.api.query_failure_log as _owner_api_query_failure_log
import src.logging.query_logger as _owner_logging_query_logger
import src.routing.router as _owner_routing_router
import src.security.persona_gate as _owner_security_persona_gate
import typing as _owner_typing
