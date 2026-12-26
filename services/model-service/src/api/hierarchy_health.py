"""Hierarchy health check: validate level chains, column refs, calendar bindings."""
from __future__ import annotations

import logging
from collections import defaultdict, deque
from typing import Any
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from shared.db.models import (
    CalendarTable,
    DataSource,
    Dimension,
    HierarchyDefinition,
    HierarchyLevel,
    Join,
    Model,
    ModelColumn,
    ModelTable,
    QueryMissLog,
    UserDefinedAttribute,
)
from shared.db.session import get_tenant_db
from shared.schemas.domains.hierarchies import COMPARISON_ROLE
from shared.semantic.calendar_dialects import (
    CALENDAR_COLUMN_SETS,
    TABLE_BOUND_CALENDAR_TYPES,
)
from src.api.hierarchies import _time_level_order_detail, _week_level_detail

_TEXT_PERIOD_TYPES = frozenset({"TEXT", "VARCHAR", "CHAR", "CHARACTER", "STRING"})


def _is_text_period_type(data_type: object) -> bool:
    if not isinstance(data_type, str) or not data_type.strip():
        return False
    token = data_type.strip().upper().split("(")[0].split()[0]
    return token in _TEXT_PERIOD_TYPES


async def _append_unrepeated_level_warning(db, issues: list, hier, levels) -> None:
    """Bug-11016, Bug-11255: a level keyed on a full date has a key that occurs
    under one parent only, so its members correspond across years only through
    a declared comparison value; without one, prior-year figures at the level
    are empty with a note (query router, ``rewrite/period_map.py``)."""
    from shared.connector_qualify import is_date_anchor_type
    from shared.db.models import HierarchyLevelAttribute, ModelColumn, UserDefinedAttribute

    for lvl in sorted(levels, key=lambda item: item.ordinal or 0)[1:]:
        key_id = getattr(lvl, "key_attribute_id", None)
        if key_id is None:
            continue
        if getattr(lvl, "key_attribute_source", None) == "user_defined_attribute":
            row = await db.get(UserDefinedAttribute, key_id)
            data_type = getattr(row, "output_data_type", None)
        else:
            row = await db.get(ModelColumn, key_id)
            data_type = getattr(row, "data_type", None)
        if not isinstance(data_type, str) or not is_date_anchor_type(data_type):
            continue
        declared = await db.scalar(
            select(HierarchyLevelAttribute.id)
            .where(
                HierarchyLevelAttribute.level_id == getattr(lvl, "id", None),
                HierarchyLevelAttribute.role == COMPARISON_ROLE,
            )
            .limit(1)
        )
        if declared is not None:
            continue
        issues.append({
            "issue_type": "period_level_never_repeats",
            "severity": "warning",
            "detail": {
                "level_name": lvl.name,
                "ordinal": lvl.ordinal,
                "hierarchy": getattr(hier, "name", None),
                "reason_key": "hierarchies.healthIssue.periodLevelFullDateReason",
                "reason_params": {"level": lvl.name},
                "reason": (
                    f"Level '{lvl.name}' is keyed on a full date, a value that "
                    "occurs under one parent only, and it has no comparison value. "
                    "Prior-year figures at this level are empty with a note, and so "
                    "are prior-quarter and prior-month figures at a day level; "
                    "to-date and previous-period figures work. Set the level's "
                    "comparison value to a field that holds the matching value (the "
                    "day of the month, the month number), or build the hierarchy "
                    "again (new hierarchies key the day on the day of the month)."
                ),
            },
        })


def _append_text_period_warning(issues: list, hier, lvl) -> None:
    issues.append({
        "issue_type": "text_period_attribute",
        "severity": "warning",
        "detail": {
            "level_name": lvl.name,
            "ordinal": lvl.ordinal,
            "hierarchy": getattr(hier, "name", None),
            "reason_key": "hierarchies.healthIssue.textPeriodAttributeReason",
            "reason_params": {"level": lvl.name},
            "reason": (
                f"Level '{lvl.name}' is a time period stored as text. "
                "Ranges on it compare letters, not dates. Prefer a number "
                "or a date such as the first day of the period."
            ),
        },
    })
from shared.semantic.calendar_types import normalize_calendar_type
from shared.semantic.graph_order import FACT_TABLE_TYPE
from src.auth.middleware import CurrentUser, enforce_model_scope, forbid_embed_user
from src.auth.rbac import require_role
from src.api.hierarchy_health_issues import sync_hierarchy_health_issues
from src.api.hierarchy_history_check import check_period_history
from src.api.hierarchy_key_encoding_check import check_key_encodings
from src.api._persona_scope import resolve_effective_persona
from shared.auth.credential import select_credential
from src.api._scope import ensure_model_in_project

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/projects/{project_id}/models/{model_id}/hierarchy-health",
    tags=["hierarchy-health"],
)




async def _load_levels(db: AsyncSession, hier: Any) -> list[Any]:
    levels_result = await db.execute(
        select(HierarchyLevel)
        .where(HierarchyLevel.hierarchy_id == hier.id)
        .order_by(HierarchyLevel.ordinal)
    )
    return list(levels_result.scalars().all())


async def _check_hierarchy_health(
    db: AsyncSession, hier: Any, levels: list[Any] | None = None,
    structures: dict[UUID, Any] | None = None,
    *, project_id: UUID | None = None,
) -> list[dict[str, Any]]:
    """Return list of issue dicts for the hierarchy. Empty = healthy.

    ``structures`` lets a whole-model run load the model structure once and
    reuse it for every hierarchy (Bug-11525)."""
    issues: list[dict[str, Any]] = []
    if levels is None:
        levels = await _load_levels(db, hier)

    if len(levels) == 0 and hier.type == "explicit":
        issues.append({"issue_type": "empty_levels", "severity": "error", "detail": {}})

    ordinals = [l.ordinal for l in levels]
    if len(ordinals) != len(set(ordinals)):
        issues.append({
            "issue_type": "duplicate_level_ordinals",
            "severity": "error",
            "detail": {"ordinals": ordinals},
        })

    if hier.type == "date_embedded":
        dc = getattr(hier, "date_config", None)
        if dc and isinstance(dc, dict) and not dc.get("source_attribute_id"):
            issues.append({
                "issue_type": "missing_date_config",
                "severity": "error",
                "detail": {},
            })

    if getattr(hier, "dimension_kind", None) == "time":
        ordered = sorted(levels, key=lambda level: level.ordinal)
        if detail := _time_level_order_detail(ordered):
            issues.append({
                "issue_type": "time_level_order",
                "severity": "error",
                "detail": detail,
            })
        elif detail := _week_level_detail(getattr(hier, "calendar_type", None), ordered):
            issues.append({
                "issue_type": "time_level_order",
                "severity": "error",
                "detail": detail,
            })
        await _append_unrepeated_level_warning(db, issues, hier, levels)

    # Bug-10653: XMLA clients type a time level only from its declared
    # time_unit (never from the level name). Ask the modeller to declare it.
    if getattr(hier, "dimension_kind", None) == "time":
        for lvl in levels:
            if not (getattr(lvl, "time_unit", None) or "").strip():
                issues.append({
                    "issue_type": "time_level_missing_time_unit",
                    "severity": "warning",
                    "detail": {
                        "level_name": lvl.name,
                        "ordinal": lvl.ordinal,
                        "reason_key": "hierarchies.healthIssue.timeLevelMissingTimeUnitReason",
                        "reason_params": {"level": lvl.name},
                        "reason": (
                            f"Level '{lvl.name}' of this time hierarchy has no declared "
                            "time unit. Excel and other XMLA clients treat it as a "
                            "regular level, so date filters and timelines do not "
                            "work on it. Set the level's time unit."
                        ),
                    },
                })

    for lvl in levels:
        attr_id = getattr(lvl, "key_attribute_id", None)
        source = getattr(lvl, "key_attribute_source", None)
        if not attr_id:
            issues.append({
                "issue_type": "missing_key_attribute",
                "severity": "error",
                "detail": {"level_name": lvl.name, "ordinal": lvl.ordinal},
            })
            continue
        if source == "physical_column":
            col = await db.get(ModelColumn, attr_id)
            if col is None:
                issues.append({
                    "issue_type": "dangling_key_attribute",
                    "severity": "error",
                    "detail": {
                        "level_name": lvl.name,
                        "ordinal": lvl.ordinal,
                        "key_attribute_id": str(attr_id),
                        "key_attribute_source": source,
                    },
                })
            elif (
                getattr(hier, "dimension_kind", None) == "time"
                and _is_text_period_type(getattr(col, "data_type", None))
            ):
                _append_text_period_warning(issues, hier, lvl)
        elif source == "user_defined_attribute":
            uda = await db.get(UserDefinedAttribute, attr_id)
            if uda is None:
                issues.append({
                    "issue_type": "dangling_key_attribute",
                    "severity": "error",
                    "detail": {
                        "level_name": lvl.name,
                        "ordinal": lvl.ordinal,
                        "key_attribute_id": str(attr_id),
                        "key_attribute_source": source,
                    },
                })
            elif (
                getattr(hier, "dimension_kind", None) == "time"
                and _is_text_period_type(getattr(uda, "output_data_type", None))
            ):
                _append_text_period_warning(issues, hier, lvl)
        elif source:
            issues.append({
                "issue_type": "unknown_key_attribute_source",
                "severity": "warning",
                "detail": {
                    "level_name": lvl.name,
                    "key_attribute_source": source,
                },
            })

    join_result = await db.execute(
        select(Join.left_table_id, Join.right_table_id)
        .where(Join.model_id == hier.model_id)
    )
    join_graph: dict[UUID, set[UUID]] = defaultdict(set)
    for left_id, right_id in join_result.all():
        join_graph[left_id].add(right_id)
        join_graph[right_id].add(left_id)

    fact_result = await db.execute(
        select(ModelTable.id)
        .where(
            ModelTable.model_id == hier.model_id,
            ModelTable.table_type == FACT_TABLE_TYPE,
            ModelTable.alias_of_table_id.is_(None),
        )
    )
    fact_table_ids = list(fact_result.scalars().all())
    fact_table_id = fact_table_ids[0] if fact_table_ids else None

    reachable: set[UUID] = set()
    if fact_table_id is not None:
        queue: deque[UUID] = deque([fact_table_id])
        reachable.add(fact_table_id)
        while queue:
            node = queue.popleft()
            for neighbour in join_graph.get(node, set()):
                if neighbour not in reachable:
                    reachable.add(neighbour)
                    queue.append(neighbour)

    level_tables = []
    for lvl in levels:
        attr_id = getattr(lvl, "key_attribute_id", None)
        source = getattr(lvl, "key_attribute_source", None)
        table_id = None
        if source == "physical_column" and attr_id:
            col = await db.get(ModelColumn, attr_id)
            if col:
                table_id = col.model_table_id
        elif source == "user_defined_attribute" and attr_id:
            uda = await db.get(UserDefinedAttribute, attr_id)
            if uda:
                table_id = uda.table_id
        level_tables.append((lvl, table_id))

    if len(fact_table_ids) > 1:
        # Bug-11475: a hierarchy may belong to any complete fact group. Use
        # the existing structural owner and require ONE group to hold the
        # entire hierarchy; pooling disconnected groups would hide a defect.
        from shared.semantic.model_validator import _load_model_structure
        from shared.semantic.variant_date import hierarchy_date_source
        from src.api.hierarchies import _resolve_attribute

        if structures is None:
            structures = {}
        structure = structures.get(hier.model_id)
        if structure is None:
            structure = await _load_model_structure(hier.model_id, db)
            structures[hier.model_id] = structure
        required = {table for _level, table in level_tables if table is not None}
        date_reference = hierarchy_date_source(hier)
        if date_reference is not None:
            try:
                attribute = await _resolve_attribute(
                    db, project_id=project_id, model_id=hier.model_id, attribute_id=UUID(str(date_reference[1])),
                    source="physical_column" if date_reference[0] == "column" else "user_defined_attribute",
                    require_dimension_table=False,
                )
                required.add(attribute.table.id)
            except (HTTPException, ValueError):
                pass
        if structure.has_complete_fact_groups:
            groups = list(structure.fact_group_reachable_tables.values())
        else:
            # Bug-11693: until every fact belongs to exactly one fact group
            # the groups prove nothing; judge each fact's own join component
            # provisionally (the model validator reports the incomplete setup).
            groups = []
            for fact_id in fact_table_ids:
                component = {fact_id}
                queue = deque([fact_id])
                while queue:
                    for neighbour in join_graph.get(queue.popleft(), set()):
                        if neighbour not in component:
                            component.add(neighbour)
                            queue.append(neighbour)
                groups.append(component)
        candidates = [tables for tables in groups if required <= tables]
        reachable = set().union(*candidates)

    for lvl, table_id in level_tables:
        if table_id and table_id not in reachable:
            issues.append({
                "issue_type": "unreachable_level_table",
                "severity": "warning",
                "detail": {
                    "level_name": lvl.name,
                    "ordinal": lvl.ordinal,
                    "table_id": str(table_id),
                },
            })

    # F-016-15: calendar-binding check. A time hierarchy whose calendar_type
    # needs a materialised calendar table (retail_445 / hijri) silently
    # computes Gregorian periods at query time when no calendar table is
    # reachable (F-016-09 makes the query path fail loud, but the health panel
    # should surface the gap before a query is ever run). Expression-capable
    # types (standard / fiscal / iso_week / thai_buddhist) need no table.
    cal_type = normalize_calendar_type(getattr(hier, "calendar_type", None))
    is_time_hier = (
        getattr(hier, "dimension_kind", None) == "time"
        or hier.type == "date_embedded"
    )
    # Compare the hierarchy's own declared calendar, not other calendars the
    # fact happens to reach. An expression hierarchy on a fact date has no
    # calendar binding unless generation recorded one in date_config.
    # Bug-11524: without a declared id, the hierarchy's calendar is the one
    # supplying its period date or any of its level keys. Bug-11692: this one
    # resolution feeds the binding, column and type checks alike.
    own_cal_aliases: list[tuple[UUID, UUID]] = []
    if is_time_hier and cal_type is not None:
        from shared.semantic.variant_date import hierarchy_date_source
        from src.api.hierarchies import _resolve_attribute

        config = hier.date_config if isinstance(getattr(hier, "date_config", None), dict) else {}
        declared_calendar = config.get("calendar_table_id")
        own_tables = {table for _level, table in level_tables if table is not None}
        reference = hierarchy_date_source(hier)
        if declared_calendar is None and reference is not None:
            try:
                attribute = await _resolve_attribute(
                    db, project_id=project_id, model_id=hier.model_id, attribute_id=UUID(str(reference[1])),
                    source="physical_column" if reference[0] == "column" else "user_defined_attribute",
                    require_dimension_table=False,
                )
                own_tables.add(attribute.table.id)
            except (HTTPException, ValueError):
                pass
        cal_alias_result = await db.execute(
            select(ModelTable.id, ModelTable.calendar_table_id)
            .join(CalendarTable, CalendarTable.id == ModelTable.calendar_table_id)
            .join(DataSource, DataSource.id == CalendarTable.data_source_id)
            .where(
                ModelTable.model_id == hier.model_id,
                # A legacy link to another model's calendar is no binding.
                DataSource.model_id == hier.model_id,
            )
        )
        own_cal_aliases = [
            (mt_id, cal_table_id)
            for mt_id, cal_table_id in cal_alias_result.all()
            if (
                str(cal_table_id) == str(declared_calendar)
                if declared_calendar is not None
                else mt_id in reachable and mt_id in own_tables
            )
        ]

    if is_time_hier and cal_type in TABLE_BOUND_CALENDAR_TYPES:
        # (alias_model_table_id, calendar_table_id) for the hierarchy's own
        # reachable calendar aliases.
        # An explicit calendar identifies the type even for expression-backed
        # hierarchies with no join (Bug-11797). Table-bound periods still need
        # a physically reachable alias before they can supply any columns.
        reachable_cal_aliases = [item for item in own_cal_aliases if item[0] in reachable]
        has_reachable_calendar = bool(reachable_cal_aliases)
        if not has_reachable_calendar:
            issues.append({
                "issue_type": "calendar_table_not_bound",
                "severity": "warning",
                "detail": {
                    "calendar_type": cal_type,
                    "reason_key": "hierarchies.healthIssue.calendarNotBoundReason",
                    "reason": (
                        "This calendar type requires a calendar table joined to "
                        "the fact table; none is reachable, so time-variant "
                        "measures cannot compute its period boundaries."
                    ),
                },
            })
        else:
            # Bug-7198: a reachable calendar alias ROW existing is not enough —
            # the row-materialised period math (retail_445 / hijri, etc.) reads
            # the CalendarTable's CONFIGURED column mapping (date_column /
            # year_column / ... — see calendar_support / VariantBinding), which
            # calendar registration lets the modeler point at arbitrary physical
            # names. Verifying the CANONICAL CALENDAR_COLUMN_SETS names would
            # false-alarm on a healthy calendar registered under non-canonical
            # names AND miss a mapping that points at a dropped column. So per
            # reachable alias that matches this hierarchy's calendar type, load
            # its CalendarTable, take its configured period columns (falling back
            # to the canonical set only when the mapping is unset), and confirm
            # each exists as a physical ModelColumn ON THAT alias. Pooling across
            # aliases (a same-named column on a different calendar) would mask a
            # real gap, so each alias is checked independently.
            #
            # COVERAGE, not just existence: the runtime reads the CONFIGURED
            # mapping field for each period key the type needs (calendar_support
            # / time_variants_sql), with NO canonical fallback — an UNMAPPED
            # required key (e.g. retail_445 with year_column NULL) makes every
            # period-aware query fail loud at runtime. So for each key the type
            # requires, resolve its configured value and flag it when it is
            # unmapped (a mapping gap) OR mapped-but-physically-absent. The
            # CALENDAR_COLUMN_SETS keys are exactly the CalendarTable field
            # names (date_column / year_column / ...), so the required key set
            # maps 1:1 onto the configured fields.
            required_field_keys = sorted(
                (CALENDAR_COLUMN_SETS.get(cal_type) or {}).keys()
            )
            for mt_id, cal_tbl_id in reachable_cal_aliases:
                cal_row = (
                    await db.get(CalendarTable, cal_tbl_id)
                    if cal_tbl_id is not None
                    else None
                )
                # Only assess an alias whose calendar type matches the
                # hierarchy's expected type — a same-model alias of a different
                # type is not this hierarchy's binding (its own type mismatch is
                # reported by the Bug-5680 check below).
                if cal_row is not None:
                    alias_cal_type = normalize_calendar_type(cal_row.calendar_type)
                    if alias_cal_type is not None and alias_cal_type != cal_type:
                        continue

                present_cols_result = await db.execute(
                    select(ModelColumn.column_name).where(
                        ModelColumn.model_table_id == mt_id,
                    )
                )
                present = {
                    str(c).lower()
                    for (c,) in present_cols_result.all()
                    if c is not None
                }

                # Per-required-key resolution.
                unmapped_keys: list[str] = []
                missing: list[str] = []
                required_columns: list[str] = []
                for field_key in required_field_keys:
                    canonical_name = (
                        CALENDAR_COLUMN_SETS.get(cal_type) or {}
                    ).get(field_key)
                    configured_name = (
                        getattr(cal_row, field_key, None) if cal_row is not None
                        else None
                    )
                    # Fall back to the canonical name ONLY when the backlink is
                    # unbound (no CalendarTable row); a bound-but-unmapped field
                    # is a real gap the runtime would hit.
                    effective = configured_name or (
                        canonical_name if cal_row is None else None
                    )
                    if not effective:
                        unmapped_keys.append(field_key)
                        continue
                    required_columns.append(effective)
                    if effective.lower() not in present:
                        missing.append(effective)

                if missing or unmapped_keys:
                    issues.append({
                        "issue_type": "calendar_source_columns_missing",
                        "severity": "error",
                        "detail": {
                            "calendar_type": cal_type,
                            "calendar_alias_table_id": str(mt_id),
                            "missing_columns": missing,
                            "unmapped_period_keys": unmapped_keys,
                            "required_columns": sorted(set(required_columns)),
                            "reason_key": "hierarchies.healthIssue.calendarColumnsMissingReason",
                            "reason": (
                                "The bound calendar table is reachable but its "
                                "period column mapping is incomplete or points "
                                "at column(s) missing from the physical table; "
                                "time-variant measures using this calendar would "
                                "fail at query time or silently fall back to "
                                "Gregorian (wrong) period boundaries."
                            ),
                        },
                    })

    if own_cal_aliases:
        reported_calendars = set()
        for _mt_id, cal_table_id in own_cal_aliases:
            if cal_table_id in reported_calendars:
                continue
            reported_calendars.add(cal_table_id)
            cal_row = await db.get(CalendarTable, cal_table_id)
            if cal_row is None:
                continue
            actual_type = normalize_calendar_type(cal_row.calendar_type)
            if actual_type is not None and actual_type != cal_type:
                issues.append({
                    "issue_type": "calendar_type_mismatch",
                    "severity": "warning",
                    "detail": {
                        "expected_type": cal_type,
                        "actual_type": actual_type,
                        "calendar_table_id": str(cal_table_id),
                        "reason_key": "hierarchies.healthIssue.calendarTypeMismatchReason",
                        "reason_params": {"expected": cal_type, "actual": actual_type},
                        "reason": (
                            f"Hierarchy expects calendar type '{cal_type}' but "
                            f"the bound calendar table is '{actual_type}'. "
                            "Period boundaries may be incorrect."
                        ),
                    },
                })

    return issues


async def _get_model_hierarchy_health(
    db: AsyncSession,
    model_id: UUID,
    *,
    project_id: UUID | None = None,
    probe_members: bool = False,
    tenant_slug: str | None = None,
    bearer: str | None = None,
    persona_id: UUID | None = None,
    user_id: str | None = None,
) -> list[dict[str, Any]]:
    result = await db.execute(
        select(HierarchyDefinition).where(HierarchyDefinition.model_id == model_id)
    )
    hierarchies = list(result.scalars().all())
    model = await db.get(Model, model_id) if probe_members else None

    output = []
    structures: dict[UUID, Any] = {}
    for hier in hierarchies:
        levels = await _load_levels(db, hier)
        issues = await _check_hierarchy_health(db, hier, levels, structures, project_id=project_id)
        # Bug-8510: fail closed. Member integrity counts as checked only when
        # the probe actually ran AND covered every adjacent level pair; every
        # other path (not requested, no project context, partial coverage)
        # leaves this false.
        members_probed = False
        # F-016-02: opt-in member-integrity probes read live source data
        # through the audited source-execution boundary to detect broken-drill
        # conditions (orphans, many-to-many parentage) that the metadata check
        # cannot see. Only run when explicitly requested and the owning project
        # is known (needed for fail-closed connection resolution).
        if probe_members and project_id is not None:
            from src.api.hierarchy_member_integrity import (
                probe_hierarchy_member_integrity,
            )
            probe = await probe_hierarchy_member_integrity(
                db, hier, project_id=project_id, tenant_slug=tenant_slug,
            )
            issues = issues + probe.issues
            members_probed = probe.fully_scanned
        # Bug-10719: declared key encodings are checked in the same live run,
        # over the caller's persona model query.
        encoding = await check_key_encodings(
            db, hier, levels, project_id=project_id,
            model_slug=getattr(model, "slug", None), bearer=bearer,
            persona_id=persona_id, user_id=user_id,
            run=probe_members and project_id is not None,
        )
        issues = issues + encoding.issues
        # Bug-11016: short history, read the same governed way in the same run.
        issues = issues + await check_period_history(
            db, hier, levels,
            model_slug=getattr(model, "slug", None), bearer=bearer,
            persona_id=persona_id, run=probe_members and project_id is not None,
        )
        # Bug-8519 / Bug-10207: stage the findings for the alerts reader; the
        # endpoint commits. Member findings resolve only on a full probe.
        await sync_hierarchy_health_issues(
            db, model_id, hier.id, issues, members_probed=members_probed,
            encoding=encoding,
        )
        # F-016-08: a clean metadata check with NO member probe must NOT report
        # "ok" — that reads as "healthy" while orphan members (broken drill /
        # double-count) remain undetected. Report the honest "unverified_members"
        # so the UI shows a neutral "members not checked" state, not a green tick,
        # until a modeler runs the probe. Real metadata findings (error/warning)
        # still take precedence and are reported without a probe.
        if any(i["severity"] == "error" for i in issues):
            status = "error"
        elif any(i["severity"] == "warning" for i in issues):
            status = "warning"
        elif members_probed and any(
            i.get("issue_type") == "key_encoding_unchecked" for i in issues
        ):
            # The population was read, but a declared key format was not
            # compared. That is not a clean result and not a data error.
            status = "unchecked_encoding"
        elif members_probed:
            status = "ok"
        else:
            status = "unverified_members"
        output.append({
            "hierarchy_id": str(hier.id),
            "hierarchy_name": hier.name,
            "status": status,
            "members_probed": members_probed,
            "issues": issues,
        })
    return output


class HierarchyHealthResponse(BaseModel):
    """Health verdict for ONE hierarchy.

    Bug-8510 — ``status`` alone is not the whole truth. The endpoint answers two
    structurally different questions depending on ``probe_members``: with the
    probe off it runs metadata checks ONLY and says nothing whatsoever about
    member integrity, so a hierarchy whose source data is full of orphan members
    still reports ``status="ok"`` with an empty ``issues`` list. ``status="ok"``
    therefore means "nothing found by the checks that RAN", and only
    ``status == "ok" and members_probed`` means "healthy".

    Consumers must not reconstruct this from the request they sent, from the
    caller's role, or by scanning ``issues`` for ``member_integrity_unprobed``:
    the probe can run and still skip individual level pairs, and a 403 on a
    requested probe is reported by the HTTP status, not the body.
    """

    hierarchy_id: str
    hierarchy_name: str
    status: str
    members_probed: bool = Field(
        description=(
            "True only when the live member-integrity probe ran for this "
            "hierarchy AND scanned every adjacent level pair. False when the "
            "probe was not requested (probe_members=false), or ran but could "
            "not scan one or more pairs (a level not backed by a physical "
            "column, a cross-table parent/child pair, an unresolvable source "
            "connection, or a probe failure). When false, orphan members and "
            "members with multiple parents have NOT been ruled out, whatever "
            "`status` says."
        ),
    )
    issues: list[dict]


@router.get(
    "",
    response_model=list[HierarchyHealthResponse],
    dependencies=[require_role("modeler")],
)
async def get_hierarchy_health(
    request: Request,
    project_id: UUID,
    model_id: UUID,
    persona_id: UUID | None = Query(
        default=None,
        description=(
            "Persona whose model query the live key-encoding check reads "
            "(probe_members=true). Defaults to the caller's effective persona."
        ),
    ),
    probe_members: bool = Query(
        default=False,
        description=(
            "When true, run bounded member-integrity probes against the live "
            "source (orphan children, many-to-many parentage). Reads source "
            "data through the audited execution boundary; slower than the "
            "default metadata-only check."
        ),
    ),
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> list[HierarchyHealthResponse]:
    """Report per-hierarchy health for a model.

    Bug-8510 — read ``members_probed`` on every entry, not just ``status``. A
    hierarchy is only genuinely healthy when ``status == "ok"`` AND
    ``members_probed`` is true; otherwise the member-integrity checks did not
    run (or did not cover every level pair) and orphan / multi-parent members
    have not been ruled out.
    """
    enforce_model_scope(current_user, str(model_id), project_id=str(project_id))
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        persona = None
        bearer = None
        if probe_members:
            persona = await resolve_effective_persona(
                db, current_user=current_user, model_id=model_id,
                requested_persona_id=persona_id,
            )
            bearer = select_credential(request).token or None
        health = await _get_model_hierarchy_health(
            db, model_id,
            project_id=project_id,
            probe_members=probe_members,
            tenant_slug=current_user.tenant_id,
            bearer=bearer,
            persona_id=persona.id if persona is not None else None,
            user_id=current_user.user_id,
        )
        # Bug-10207: this GET owns the short transaction that makes the
        # observed findings durable for the alerts reader. Persistence is
        # best-effort by policy: a failed commit is rolled back and logged,
        # and the caller still receives the health verdict.
        try:
            await db.commit()
        except SQLAlchemyError:
            await db.rollback()
            logger.warning(
                "Bug-10207: hierarchy health for model %s was not persisted.",
                model_id, exc_info=True,
            )
        return [HierarchyHealthResponse(**h) for h in health]
    return []


class GrainSuggestion(BaseModel):
    label: str
    grain: list[str]
    source: str
    hierarchy_id: str


@router.get(
    "/grain-suggestions",
    response_model=list[GrainSuggestion],
    dependencies=[require_role("modeler")],
)
async def get_hierarchy_grain_suggestions(
    project_id: UUID,
    model_id: UUID,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> list[GrainSuggestion]:
    """Suggest aggregate grains at hierarchy rollup levels above recent miss grains."""
    from datetime import datetime, timedelta, timezone

    enforce_model_scope(current_user, str(model_id), project_id=str(project_id))
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        cutoff = datetime.now(timezone.utc) - timedelta(days=7)
        miss_result = await db.execute(
            select(QueryMissLog)
            .where(
                QueryMissLog.model_id == model_id,
                QueryMissLog.last_seen_at >= cutoff,
            )
            .limit(100)
        )
        misses = list(miss_result.scalars().all())

        hier_result = await db.execute(
            select(HierarchyDefinition).where(HierarchyDefinition.model_id == model_id)
        )
        hierarchies = list(hier_result.scalars().all())

        for h in hierarchies:
            level_result = await db.execute(
                select(HierarchyLevel)
                .where(HierarchyLevel.hierarchy_id == h.id)
                .order_by(HierarchyLevel.ordinal)
            )
            h._loaded_levels = list(level_result.scalars().all())

        # Bug-10650: a level is tied to a dimension only through its declared key
        # attribute id (``key_attribute_source`` + ``key_attribute_id``), never
        # through its display name or time unit. A miss's grain holds the
        # dimension names the router resolved; they are resolved to dimension
        # ids within this model, and every suggested grain is the KEY DIMENSION
        # of a rollup level, so it is always a buildable dimension.
        dimensions = list((await db.execute(
            select(Dimension).where(Dimension.model_id == model_id)
        )).scalars().all())
        dim_by_name = {d.name: d for d in dimensions}
        dim_by_key: dict[tuple[str, str], Dimension] = {}
        for d in dimensions:
            if d.source_column_id is not None:
                dim_by_key.setdefault(("physical_column", str(d.source_column_id)), d)
            if d.user_defined_attribute_id is not None:
                dim_by_key.setdefault(("user_defined_attribute", str(d.user_defined_attribute_id)), d)

        def _level_dimension(lvl: HierarchyLevel) -> Dimension | None:
            return dim_by_key.get((
                lvl.key_attribute_source or "physical_column", str(lvl.key_attribute_id),
            ))

        suggestions: list[GrainSuggestion] = []
        seen: set[str] = set()

        for miss in misses:
            miss_dim_ids = {
                d.id for name in (miss.requested_grain or [])
                if (d := dim_by_name.get(name)) is not None
            }
            if not miss_dim_ids:
                continue
            for h in hierarchies:
                levels = getattr(h, "_loaded_levels", [])
                matched_ordinal = 0
                for lvl in levels:
                    key_dim = _level_dimension(lvl)
                    if key_dim is not None and key_dim.id in miss_dim_ids:
                        matched_ordinal = max(matched_ordinal, lvl.ordinal)
                if matched_ordinal == 0:
                    continue
                for lvl in levels:
                    if lvl.ordinal >= matched_ordinal:
                        continue
                    key_dim = _level_dimension(lvl)
                    if key_dim is None:
                        continue
                    key = f"{h.id}:{lvl.ordinal}"
                    if key not in seen:
                        seen.add(key)
                        suggestions.append(GrainSuggestion(
                            label=f"{lvl.name} (hierarchy rollup)",
                            grain=[key_dim.name],
                            source="hierarchy_advisor",
                            hierarchy_id=str(h.id),
                        ))
        return suggestions
    return []
