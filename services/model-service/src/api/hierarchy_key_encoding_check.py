"""Declared period-key encoding check (Bug-10719).

Part of the modeller's live hierarchy-health run (``probe_members=true``). For
each level that declares a key encoding it reads the distinct (key, date)
pairs of the CALLER'S persona model query through the query router, with the
caller's own bearer, and compares every key with the encoding of its date.

A finding is scoped to the user and persona that ran the check and to the
level definition it checked. A clean check covers only that population at
that moment: it is not proof for another persona, another user or a future
load, and it is never recorded as a validated flag.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any
from uuid import UUID

from fastapi import HTTPException

from shared.config.settings import get_settings
from shared.connector_qualify import safe_ident
from shared.security.execute_contract import RowSecurityDeniedError
from shared.semantic.period_key_encoding import (
    ENCODINGS,
    compatibility_error,
    month_value,
    year_value,
)

MISMATCH = "key_encoding_mismatch"
UNCHECKED = "key_encoding_unchecked"
_SAMPLE = 5
_DECIMAL = re.compile(r"\A-?\d+(\.\d+)?\Z")


def definition_key(
    level_id: object, key_attribute_id: object, key_encoding: object, *basis: object,
) -> str:
    """Identity of the declaration that was checked.

    Extra parts (the period date and the level's time unit) keep a later edit
    from being treated as the same check. Callers that stored the three-part
    key still match a three-part lookup.
    """
    return json.dumps([
        str(level_id), str(key_attribute_id), str(key_encoding), *(str(part) for part in basis),
    ])


def scope_key(detail: dict[str, Any] | None) -> str:
    """The checked definition plus the principal and persona that checked it."""
    d = detail or {}
    parts = [
        str(d.get("level_id")), str(d.get("key_attribute_id")), str(d.get("key_encoding")),
        str(d.get("scope_user")), str(d.get("scope_persona")),
    ]
    if "date_source_id" in d or "time_unit" in d:
        parts.extend([str(d.get("date_source_id")), str(d.get("time_unit"))])
    if "deployed_version_id" in d or "deploy_epoch" in d:
        parts.extend([str(d.get("deployed_version_id")), str(d.get("deploy_epoch"))])
    return json.dumps(parts)


def principal_scope_key(detail: dict[str, Any] | None) -> str:
    """``scope_key`` without the deployment: the declaration and who checked it.

    A check always runs on the current deployment, so this is what links a
    finding recorded on an earlier deployment to a later check of the same
    declaration by the same user and persona (Bug-10857).
    """
    return scope_key({
        key: value for key, value in (detail or {}).items()
        if key not in ("deployed_version_id", "deploy_epoch")
    })


@dataclass
class EncodingCheck:
    issues: list[dict[str, Any]] = field(default_factory=list)
    # Scope keys of checks that read the whole population and found nothing.
    clean_scopes: set[str] = field(default_factory=set)
    # The same checks without their deployment (see ``principal_scope_key``).
    clean_principal_scopes: set[str] = field(default_factory=set)
    # Definition keys of every level that currently declares an encoding.
    definitions: set[str] = field(default_factory=set)


@dataclass(frozen=True)
class DeployedLevelBasis:
    basis: tuple
    version_id: str
    epoch: int
    key_dimension: str | None
    date_dimension: str | None
    calculated_dependencies: tuple | None = ()
    # The deployed level declares how its members correspond across parents:
    # a comparison value, or a key format that names the month.
    declares_identity: bool = False
    # The deployed level's key is a date or timestamp.
    key_is_date: bool = False


def _calculated_dependencies(roots: list[object], udas: list[Any], columns: list[Any], tables: list[Any]) -> tuple:
    """Compare definitions resolved by the same owner that renders UDA SQL."""
    from shared.semantic.uda_expansion import expand_uda_expression, UdaReferenceError

    def value(row: Any, field: str) -> Any:
        return row.get(field) if isinstance(row, dict) else getattr(row, field, None)

    by_id = {str(value(row, "id")): row for row in udas}
    table_by_id = {str(value(row, "id")): row for row in tables}
    dependencies: set[tuple[str, str]] = set()
    for root in roots:
        uda = by_id.get(str(root))
        if uda is None:
            raise UdaReferenceError("The calculated root definition is missing")
        table = table_by_id.get(str(value(uda, "table_id")))
        if table is None:
            raise UdaReferenceError("The calculated root table is missing")
        expand_uda_expression(uda, udas, columns, owner_table=table, dependencies=dependencies)
    definitions = []
    column_by_id = {str(value(row, "id")): row for row in columns}
    for kind, identity in sorted(dependencies):
        row = by_id[identity] if kind == "user_defined_attribute" else column_by_id[identity]
        fields = ("table_id", "name", "expression", "output_data_type") if kind == "user_defined_attribute" else ("model_table_id", "column_name", "data_type")
        table_id = value(row, fields[0])
        table = table_by_id.get(str(table_id))
        if table is None:
            raise UdaReferenceError("The dependency table is missing")
        definitions.append((kind, identity, *(str(value(row, field) or "") for field in fields),
                            *(str(value(table, field) or "") for field in ("id", "alias", "physical_name"))))
    return tuple(definitions)


def _calculated_roots(key_id: object, key_source: object, config: dict) -> list[object]:
    roots = [key_id] if key_source == "user_defined_attribute" else []
    if config.get("source_attribute_source") == "user_defined_attribute":
        roots.append(config.get("source_attribute_id"))
    return roots


async def _live_calculated_dependencies(db: Any, model_id: object, roots: list[object]) -> tuple:
    from sqlalchemy import select
    from shared.db.models import ModelTable, ModelColumn, UserDefinedAttribute
    tables = (await db.execute(select(ModelTable).where(ModelTable.model_id == model_id))).scalars().all()
    columns = (await db.execute(select(ModelColumn).where(ModelColumn.model_table_id.in_([table.id for table in tables])))).scalars().all()
    udas = (await db.execute(select(UserDefinedAttribute).where(UserDefinedAttribute.model_id == model_id))).scalars().all()
    return _calculated_dependencies(roots, list(udas), list(columns), list(tables))


def _row_date(value: object) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if not isinstance(value, str) or len(value) < 10:
        raise ValueError(f"not a date: {value!r}")
    return date.fromisoformat(value[:10])


def _expected(encoding: str, day: date) -> object:
    if ENCODINGS[encoding].unit == "year":
        return year_value(encoding, day.year)
    return month_value(encoding, day.year, day.month)


def _matches(encoding: str, key: object, expected: object) -> bool:
    if ENCODINGS[encoding].value_type == "integer":
        if isinstance(key, bool):
            return False
        if isinstance(key, float) and key.is_integer():
            key = int(key)
        # /execute serialises NUMERIC (e.g. a bare EXTRACT) as a decimal string.
        # An integer encoding is declared only on an integer-typed key.
        if isinstance(key, str) and _DECIMAL.match(key):
            whole, _, fraction = key.partition(".")
            if fraction.strip("0"):
                return False
            key = int(whole)
        return isinstance(key, int) and key == expected
    return isinstance(key, str) and key == expected


def compare_rows(
    encoding: str, rows: list[dict[str, Any]], key_dim: str, date_dim: str,
) -> list[str]:
    """Distinct pairs whose key is not the encoding of its date, as samples.

    A key with no date, or a date with no key, is a mismatch: the row cannot
    be found by its period. Raises ValueError on a value that is not a date.
    """
    bad: list[str] = []
    for row in rows:
        key, raw_date = row.get(key_dim), row.get(date_dim)
        if key is None and raw_date is None:
            continue
        if key is None or raw_date is None:
            bad.append(f"{key!r} / {raw_date!r}")
            continue
        if not _matches(encoding, key, _expected(encoding, _row_date(raw_date))):
            bad.append(f"{key!r} / {str(raw_date)[:10]}")
    return bad


def _basis(
    encoding: object, key_attribute_id: object, time_unit: object,
    date_source_id: object, date_source_kind: object, expression: object,
) -> tuple:
    return (
        str(encoding or ""), str(key_attribute_id or ""), str(time_unit or ""),
        str(date_source_id or ""), str(date_source_kind or ""), str(expression or ""),
    )


async def deployed_level_basis(db: Any, hier: Any, level: Any) -> DeployedLevelBasis | tuple | None:
    """The deployed copy of this level's encoding basis, or None if unreadable.

    An empty tuple means the model or this level is not in the deployed
    snapshot. A failure to read the snapshot is None, so the caller does not
    invent a mismatch from a missing version row.
    """
    from src.deployed_metadata import deployed_family, snapshot_dimension_name

    try:
        family = await deployed_family(db, model_id=hier.model_id, family="hierarchies")
    except HTTPException as exc:
        detail = exc.detail if isinstance(exc.detail, dict) else {}
        return () if detail.get("code") == "MODEL_NOT_DEPLOYED" else None
    except Exception:
        return None
    snapshot = getattr(family, "snapshot", None)
    if not isinstance(snapshot, dict):
        return None
    version_id = getattr(family, "deployed_version_id", None)
    epoch = getattr(family, "deploy_epoch", None)
    if version_id is None or epoch is None:
        return None
    hierarchy = next(
        (
            row for row in snapshot.get("hierarchies") or []
            if isinstance(row, dict) and str(row.get("id")) == str(hier.id)
        ),
        None,
    )
    if hierarchy is None:
        return ()
    level_row = next(
        (
            row for row in hierarchy.get("levels") or []
            if isinstance(row, dict) and str(row.get("id")) == str(level.id)
        ),
        None,
    )
    if level_row is None:
        return ()
    config = hierarchy.get("date_config") if isinstance(hierarchy.get("date_config"), dict) else {}
    expression = ""
    if level_row.get("key_attribute_source") == "user_defined_attribute":
        uda = next(
            (
                row for row in snapshot.get("user_defined_attributes") or []
                if isinstance(row, dict)
                and str(row.get("id")) == str(level_row.get("key_attribute_id"))
            ),
            {},
        )
        expression = uda.get("expression") or ""
    roots = _calculated_roots(level_row.get("key_attribute_id"), level_row.get("key_attribute_source"), config)
    try:
        dependencies = _calculated_dependencies(roots, snapshot.get("user_defined_attributes") or [], snapshot.get("columns") or [], snapshot.get("tables") or [])
    except Exception:
        dependencies = None
    from shared.connector_qualify import is_date_anchor_type
    from shared.schemas.domains.hierarchies import COMPARISON_ROLE
    from shared.semantic.period_key_encoding import month_identity_sql

    key_rows = (
        snapshot.get("user_defined_attributes") if level_row.get("key_attribute_source") == "user_defined_attribute"
        else snapshot.get("columns")
    ) or []
    key_row = next((
        row for row in key_rows
        if isinstance(row, dict) and str(row.get("id")) == str(level_row.get("key_attribute_id"))
    ), {})
    key_type = key_row.get("output_data_type") or key_row.get("data_type")
    return DeployedLevelBasis(
        basis=_basis(
            level_row.get("key_encoding"), level_row.get("key_attribute_id"),
            level_row.get("time_unit"), config.get("source_attribute_id"),
            config.get("source_attribute_source"), expression,
        ),
        version_id=str(version_id), epoch=int(epoch),
        key_dimension=snapshot_dimension_name(
            snapshot, attribute_id=level_row.get("key_attribute_id"),
            source=level_row.get("key_attribute_source"),
        ),
        date_dimension=snapshot_dimension_name(
            snapshot, attribute_id=config.get("source_attribute_id"),
            source=config.get("source_attribute_source"),
        ),
        calculated_dependencies=dependencies,
        declares_identity=any(
            isinstance(item, dict) and item.get("role") == COMPARISON_ROLE
            for item in level_row.get("attributes") or []
        ) or month_identity_sql(level_row.get("key_encoding"), "k") is not None,
        key_is_date=isinstance(key_type, str) and is_date_anchor_type(key_type),
    )


async def check_key_encodings(
    db: Any,
    hier: Any,
    levels: list[Any],
    *,
    model_slug: str | None,
    bearer: str | None,
    persona_id: UUID | None,
    user_id: object,
    run: bool,
    project_id: UUID | None = None,
) -> EncodingCheck:
    """Record every declared level; when ``run``, check each one's population."""
    from src.api.hierarchies import (
        _execute_via_router,
        _resolve_attribute,
    )

    result = EncodingCheck()
    declared = [lvl for lvl in levels if getattr(lvl, "key_encoding", None)]
    config = hier.date_config if isinstance(getattr(hier, "date_config", None), dict) else {}
    date_source_id = str(config.get("source_attribute_id") or "")
    from shared.db.models import Model
    model = await db.get(Model, hier.model_id)
    current_version = getattr(model, "deployed_version_id", None)
    current_epoch = getattr(model, "deploy_epoch", None)
    deployment = (
        [str(current_version), str(current_epoch)]
        if current_version is not None and current_epoch is not None else []
    )
    for lvl in declared:
        # Bug-10857: a declaration is the level, its key, its format, the
        # period date and the unit. The deployment is part of the SCOPE of a
        # check (a clean check is tied to the version it ran on), not of the
        # declaration: a redeploy does not make a recorded mismatch go away.
        result.definitions.add(definition_key(
            lvl.id, lvl.key_attribute_id, lvl.key_encoding,
            date_source_id, str(getattr(lvl, "time_unit", None) or ""),
        ))
    if not run or not declared or not bearer or not model_slug:
        return result
    cap = int(get_settings().MEMBER_DISCOVERY_LIMIT)

    for lvl in declared:
        detail = {
            "level_name": lvl.name,
            "ordinal": lvl.ordinal,
            "level_id": str(lvl.id),
            "key_attribute_id": str(lvl.key_attribute_id),
            "key_encoding": lvl.key_encoding,
            "date_source_id": date_source_id,
            "time_unit": str(getattr(lvl, "time_unit", None) or ""),
            "scope_user": str(user_id),
            "scope_persona": str(persona_id) if persona_id is not None else None,
            **({
                "deployed_version_id": deployment[0],
                "deploy_epoch": deployment[1],
            } if deployment else {}),
        }

        def unchecked(cause: str, reason: str, **params: object) -> None:
            result.issues.append({
                "issue_type": UNCHECKED, "severity": "info",
                "detail": {
                    **detail,
                    "reason_key": f"hierarchies.healthIssue.keyEncodingUnchecked.{cause}",
                    "reason_params": {"level": lvl.name, **params},
                    "reason": reason,
                },
            })

        try:
            key_attr = await _resolve_attribute(
                db, project_id=project_id, model_id=hier.model_id, attribute_id=lvl.key_attribute_id,
                source=lvl.key_attribute_source, require_dimension_table=False,
            )
        except HTTPException:
            unchecked("missingKey", "The level's key attribute no longer exists.")
            continue
        if compatibility_error(
            lvl.key_encoding, time_unit=lvl.time_unit, key_data_type=key_attr.ref.data_type,
            hierarchy_kind=hier.dimension_kind, calendar_type=hier.calendar_type,
            date_config=hier.date_config,
        ):
            unchecked("incompatible", "The declared key format no longer fits this level, so it is not used.")
            continue
        # The query reads the deployed model. A draft edit that has not been
        # deployed must not be judged against the previous population.
        deployed = await deployed_level_basis(db, hier, lvl)
        if deployed is None:
            unchecked(
                "failed",
                "The deployed key definition could not be read, so it was not checked.",
                error="The deployed key definition could not be read.",
            )
            continue
        expression = ""
        if getattr(lvl, "key_attribute_source", None) == "user_defined_attribute":
            from shared.db.models import UserDefinedAttribute
            uda = await db.get(UserDefinedAttribute, lvl.key_attribute_id)
            expression = getattr(uda, "expression", None) or ""
        live = _basis(
            lvl.key_encoding, lvl.key_attribute_id, lvl.time_unit,
            date_source_id, config.get("source_attribute_source"), expression,
        )
        if (not isinstance(deployed, DeployedLevelBasis) or deployed.basis != live
                or [deployed.version_id, str(deployed.epoch)] != deployment):
            unchecked(
                "notDeployed",
                "This level's key format is not the one in the deployed model, so it was not checked.",
            )
            continue
        # Bug-10764: a draft dimension rename/remap must not select a different
        # field in the published model. Names and declaration share one snapshot.
        key_dim, date_dim = deployed.key_dimension, deployed.date_dimension
        if key_dim is None or date_dim is None or key_dim == date_dim:
            unchecked("notPublished", "The level key and the hierarchy date must both be published as dimensions.")
            continue
        if (config.get("source_attribute_source") == "user_defined_attribute"
                or getattr(lvl, "key_attribute_source", None) == "user_defined_attribute"):
            explanation = "A calculated key or date has dependencies this check cannot compare with the executed definition."
            try:
                dependencies = await _live_calculated_dependencies(db, hier.model_id, _calculated_roots(lvl.key_attribute_id, lvl.key_attribute_source, config))
            except Exception:
                dependencies = None
            if dependencies is None or deployed.calculated_dependencies is None:
                unchecked("failed", explanation, error=explanation)
                continue
            if dependencies != deployed.calculated_dependencies:
                unchecked("notDeployed", "The calculated dependency definitions differ from the deployed model, so they were not checked.")
                continue
        sql = (
            f"SELECT DISTINCT {safe_ident(key_dim)}, {safe_ident(date_dim)} "
            f"FROM {safe_ident(model_slug)} ORDER BY 1, 2 LIMIT {cap + 1}"
        )
        try:
            rows, executed_binding = await _execute_via_router(
                str(hier.model_id), sql, bearer,
                persona_id=str(persona_id) if persona_id is not None else None,
                with_binding=True,
            )
        except RowSecurityDeniedError:
            unchecked("denied", "Row security denies every row to you, so no key could be checked.")
            continue
        except HTTPException as exc:
            unchecked("failed", f"The check query failed: {exc.detail}", error=str(exc.detail))
            continue
        # The deployed version and epoch prove which definition answered. The
        # receipt identifier is an internal log reference and is not a
        # condition of this check (Bug-11321).
        executed_version, executed_epoch, _receipt_id = executed_binding
        if (str(executed_version) != deployed.version_id
                or executed_epoch != deployed.epoch):
            unchecked(
                "notDeployed",
                "The query ran against a different or unverified deployed definition.",
            )
            continue
        if len(rows) > cap:
            unchecked("capped", f"More than {cap} key and date pairs; the check did not read them all.", cap=cap)
            continue
        try:
            bad = compare_rows(lvl.key_encoding, rows, key_dim, date_dim)
        except ValueError:
            unchecked("notDate", "The hierarchy date returned a value that is not a date.")
            continue
        if not bad:
            result.clean_scopes.add(scope_key(detail))
            result.clean_principal_scopes.add(principal_scope_key(detail))
            continue
        result.issues.append({
            "issue_type": MISMATCH, "severity": "error",
            "detail": {
                **detail,
                "sampled": len(bad),
                "sample_keys": bad[:_SAMPLE],
                "truncated": len(bad) > _SAMPLE,
                "reason_key": "hierarchies.healthIssue.keyEncodingMismatchReason",
                "reason_params": {"level": lvl.name, "count": len(bad)},
                "reason": (
                    f"{len(bad)} key and date pair(s) of level '{lvl.name}' do not "
                    "match its declared key format. Whole-month answers that use "
                    "this level miss or misplace those rows. Fix the data or the "
                    "declaration."
                ),
            },
        })
    return result
