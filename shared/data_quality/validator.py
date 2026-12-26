"""Evaluate a newly added DQ rule through the governed Technical model query."""
from __future__ import annotations

import logging
import re
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Optional
from uuid import UUID

import httpx
from sqlalchemy import select
from sqlglot import Dialect, exp
from sqlglot.errors import TokenError

from shared.auth.service_principal import SCOPE_DATA_QUALITY, create_service_access_token
from shared.connector_qualify import quote_identifier
from shared.data_quality.model_query import (
    CheckUnavailable, ModelQueryTarget, execute_model_check, load_query_target,
    model_check_http_failure_reason,
)
from shared.db.models import DataQualityRule, DataQualityViolation, ModelAlert
from shared.schemas.domains.governance_advanced import _DQ_RULE_TYPES
from shared.security.execute_contract import RowSecurityDeniedError
from shared.semantic.model_alerts import CATEGORY_DATA_QUALITY, OBJECT_DATA_QUALITY_RULE, record_alert, resolve_alert
from shared.type_family import NUMERIC, type_family

log = logging.getLogger(__name__)
_ALLOWED_RULE_TYPES = _DQ_RULE_TYPES
CHECK_FAILURE_FALLBACK = "The Technical persona model query could not be evaluated."
# A custom SQL rule may name its model and target field by placeholder; the
# check replaces each with the quoted name before the query runs.
_CUSTOM_SQL_PLACEHOLDER = re.compile(r"\{\{\s*([A-Za-z_][A-Za-z0-9_]*)\s*\}\}")
CUSTOM_SQL_PLACEHOLDERS = ("model", "field")


def exact_range_bound(value: Any) -> Decimal:
    """Validate a finite numeric threshold without binary64 conversion."""
    if isinstance(value, bool) or not isinstance(value, (str, int, float, Decimal)):
        raise ValueError("Range bounds must be finite numbers")
    try:
        result = Decimal(str(value))
    except InvalidOperation as exc:
        raise ValueError("Range bounds must be finite numbers") from exc
    if not result.is_finite():
        raise ValueError("Range bounds must be finite numbers")
    return result


def validate_rule_config(rule_type: str, config: dict | None, *, data_type: str | None = None) -> None:
    """The same side-effect-free rule constraints apply at save and scan."""
    if rule_type not in _ALLOWED_RULE_TYPES:
        raise ValueError("Unsupported data-quality rule type")
    cfg = {} if config is None else config
    if not isinstance(cfg, dict):
        raise ValueError("Rule configuration must be an object")
    if rule_type == "range":
        bounds = [exact_range_bound(cfg[key]) for key in ("min", "max") if cfg.get(key) is not None]
        if not bounds:
            raise ValueError("Range rule requires at least one bound")
        if len(bounds) == 2 and bounds[0] > bounds[1]:
            raise ValueError("Range minimum must not exceed maximum")
        if data_type is not None and type_family(data_type) != NUMERIC:
            raise ValueError("Range rules require a numeric field")
    elif rule_type == "regex":
        if not isinstance(cfg.get("pattern"), str) or not cfg["pattern"].strip():
            raise ValueError("Regex rule requires a nonempty pattern")
    elif rule_type == "custom_sql":
        if not isinstance(cfg.get("sql"), str) or not cfg["sql"].strip():
            raise ValueError("Custom SQL rule requires a nonempty query")
        _custom_sql_placeholders(cfg["sql"])


def _custom_sql_placeholders(sql: str) -> list[re.Match[str]]:
    """Match at PostgreSQL token starts, excluding quoted text and comments."""
    if "{{" not in sql:
        return []
    try:
        tokens = Dialect.get_or_raise("postgres").tokenize(sql)
    except TokenError as exc:
        raise ValueError("Unable to tokenize custom SQL. Check quotes and comments.") from exc
    matches = []
    for token in tokens:
        if matches and token.start < matches[-1].end():
            continue
        match = _CUSTOM_SQL_PLACEHOLDER.match(sql, token.start)
        if match:
            matches.append(match)
    unknown = sorted({m[1] for m in matches if m[1] not in CUSTOM_SQL_PLACEHOLDERS})
    if unknown:
        raise ValueError(
            "Custom SQL supports only the {{model}} and {{field}} placeholders; "
            f"replace {', '.join('{{' + name + '}}' for name in unknown)}"
        )
    return matches


def render_custom_sql(sql: str, target: ModelQueryTarget) -> str:
    """Replace executable placeholders with the target's quoted names."""
    refs = {"model": target.model_ref, "field": target.field_ref}
    parts = []
    cursor = 0
    for match in _custom_sql_placeholders(sql):
        parts.extend((sql[cursor:match.start()], refs[match[1]]))
        cursor = match.end()
    return "".join(parts) + sql[cursor:]


def _mint_service_token(tenant_id: str) -> str:
    return create_service_access_token(principal="data-quality-validator", tenant_id=tenant_id,
                                      role="system_admin", ttl_minutes=5, scopes=[SCOPE_DATA_QUALITY])


def _escape_sql_string(value: str) -> str:
    return value.replace("'", "''")


async def _count_violations(rule: DataQualityRule, bearer: str, target: ModelQueryTarget) -> tuple[int, Optional[list]]:
    cfg = rule.rule_config if rule.rule_config is not None else {}
    validate_rule_config(rule.rule_type, cfg, data_type=target.data_type)
    qt = target.relation
    qc = quote_identifier("postgresql", "dq_value")

    async def _run(sql: str) -> list[dict[str, Any]]:
        return await execute_model_check(str(rule.model_id), sql, bearer, target)

    if rule.rule_type == "not_null":
        rows = await _run(f"SELECT COUNT(*) AS n FROM {qt} WHERE {qc} IS NULL")
        return int(rows[0]["n"]), None

    if rule.rule_type == "unique":
        rows = await _run(
            f"SELECT COUNT(*) AS n FROM (SELECT {qc} FROM {qt} GROUP BY {qc} HAVING COUNT(*) > 1) sub",
        )
        n = int(rows[0]["n"])
        sample = None
        if n > 0:
            sample_rows = await _run(
                f"SELECT CAST({qc} AS TEXT) AS v FROM {qt} GROUP BY {qc} HAVING COUNT(*) > 1 LIMIT 10",
            )
            sample = [r["v"] for r in sample_rows]
        return n, sample

    if rule.rule_type == "range":
        min_val = cfg.get("min")
        max_val = cfg.get("max")
        conditions = []
        for value, operator in ((min_val, "<"), (max_val, ">")):
            if value is None:
                continue
            numeric = exp.Literal.number(str(exact_range_bound(value))).sql(dialect="postgres")
            conditions.append(f"{qc} {operator} {numeric}")
        where = " OR ".join(conditions)
        rows = await _run(f"SELECT COUNT(*) AS n FROM {qt} WHERE {where}")
        return int(rows[0]["n"]), None

    if rule.rule_type == "regex":
        pattern = cfg.get("pattern", "")
        safe_pattern = _escape_sql_string(pattern)
        rows = await _run(
            f"SELECT COUNT(*) AS n FROM {qt} WHERE {qc} !~ '{safe_pattern}'",
        )
        return int(rows[0]["n"]), None

    if rule.rule_type == "custom_sql":
        rows = await _run(render_custom_sql(cfg["sql"], target))
        if len(rows) == 1 and len(rows[0]) == 1:
            val = next(iter(rows[0].values()))
            if val is not None:
                count = int(val)
                if not isinstance(val, bool) and count >= 0 and Decimal(str(val)) == count:
                    return count, None
        raise CheckUnavailable("Custom SQL rule must return one nonnegative validation count.")

    raise ValueError(f"Unsupported rule type: {rule.rule_type}")


async def check_new_rule(rule: DataQualityRule, db, *, tenant_id: str) -> str | None:
    """Check only this addition; keep failed/incomplete checks in Model Health."""
    now = datetime.now(timezone.utc)
    try:
        # A failed metadata/query operation must not discard the new rule or
        # leave the outer authoring transaction unusable for its health issue.
        async with db.begin_nested():
            bearer = _mint_service_token(tenant_id)
            target = await load_query_target(rule, db)
            count, sample = await _count_violations(rule, bearer, target)
    except Exception as exc:
        rule.last_checked_at = now
        rule.last_violation_count = None
        failure_kind = type(exc).__name__
        if isinstance(exc, CheckUnavailable):
            reason = str(exc)
        elif isinstance(exc, RowSecurityDeniedError):
            reason = "Row security denied every row of the Technical persona's check."
        elif isinstance(exc, httpx.HTTPStatusError):
            reason = model_check_http_failure_reason(exc.response) or CHECK_FAILURE_FALLBACK
            failure_kind += f" {exc.response.status_code}"
        elif isinstance(exc, httpx.RequestError):
            reason = "The query service could not be reached."
        else:
            reason = CHECK_FAILURE_FALLBACK
        log.error("Data-quality rule %s could not be checked (%s): %s", rule.id, failure_kind, reason)
        await sync_rule_health(rule, db, new_failure=reason)
        return reason
    rule.last_checked_at = now
    rule.last_violation_count = count
    if count > 0:
        db.add(DataQualityViolation(rule_id=rule.id, detected_at=now,
                                   violation_count=count, sample_values={"values": sample} if sample else None))
    await sync_rule_health(rule, db)
    await db.flush()
    return None


async def check_failure_reasons(db, model_id: UUID, rule_ids: list[UUID]) -> dict[UUID, str]:
    """Read the original safe alert detail for each current failed check."""
    if not rule_ids:
        return {}
    result = await db.execute(
        select(ModelAlert.related_object_id, ModelAlert.detail)
        .join(DataQualityRule, DataQualityRule.id == ModelAlert.related_object_id)
        .where(
            ModelAlert.model_id == model_id,
            DataQualityRule.model_id == model_id,
            ModelAlert.category == CATEGORY_DATA_QUALITY,
            ModelAlert.related_object_type == OBJECT_DATA_QUALITY_RULE,
            ModelAlert.related_object_id.in_(rule_ids),
            ModelAlert.first_seen_at >= DataQualityRule.last_checked_at,
            ModelAlert.detail.is_not(None),
        )
        .distinct(ModelAlert.related_object_id)
        .order_by(ModelAlert.related_object_id, ModelAlert.first_seen_at, ModelAlert.id)
    )
    return dict(result.tuples().all())


async def sync_rule_health(rule: DataQualityRule, db, *, new_failure: str | None = None) -> str | None:
    """Reflect the saved check result; edits never execute the check again."""
    alert_scope = dict(model_id=rule.model_id, category=CATEGORY_DATA_QUALITY,
                       related_object_type=OBJECT_DATA_QUALITY_RULE, related_object_id=rule.id)
    await resolve_alert(db, **alert_scope)
    unchecked = rule.last_checked_at is None
    incomplete = rule.last_violation_count is None
    reason = new_failure
    if incomplete and not unchecked and reason is None:
        reasons = await check_failure_reasons(db, rule.model_id, [rule.id])
        reason = reasons.get(rule.id, CHECK_FAILURE_FALLBACK)
    if rule.last_violation_count == 0 or (not rule.is_enabled and new_failure is None):
        return reason
    await record_alert(
        db, **alert_scope,
        severity="error" if (incomplete and not unchecked) or rule.block_on_failure or rule.severity == "error" else
                 "warning" if unchecked or rule.severity == "warn" else "info",
        title=f"Data quality rule '{rule.name}' " + (
            "has not been checked" if unchecked else "could not be checked" if incomplete else "failed"),
        detail=("The current rule condition has not been checked. Delete and add the rule to run its check." if unchecked else
                reason if incomplete
                else f"The model query returned {rule.last_violation_count} violation(s)."),
    )
    if not rule.is_enabled:
        # A rule added disabled retains its failed check reason without an open finding.
        await resolve_alert(db, **alert_scope)
    return reason
