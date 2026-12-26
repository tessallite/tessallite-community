"""Persist hierarchy health findings for the alerts and revalidation readers.

Bug-8519 gave ``hierarchy_health_issues`` a producer; Bug-10207 (FMS-06) makes
it correct:

* Durable: the caller commits (``get_hierarchy_health``); this module only
  stages rows inside a SAVEPOINT, so a persistence failure rolls back the
  staged rows and leaves the request session usable.
* Coverage-aware: an unresolved row is resolved only when the check that
  produces its category actually ran. Metadata checks run on every call.
  Member-integrity findings (``member_*``) are resolved only by a probe that
  scanned every level pair; a metadata-only or partial run never clears them.
* Per occurrence: identity is the issue type plus the stable part of its
  detail (levels, ordinals, attribute ids), so two orphan findings on
  different level pairs are two rows, and a repeat check creates no duplicate.
* Serialised (Bug-10219): each hierarchy's read-compare-write runs under a
  transaction-scoped advisory lock, so two concurrent checks cannot both insert
  the same occurrence; copies already duplicated are all resolved together.
* No member values: sampled source member keys are not persisted; the table
  is read by consumers that do not apply the modeler-only boundary the live
  probe response has.
* Scoped encoding findings (Bug-10719): a ``key_encoding_*`` finding belongs to
  the user, persona and level definition that produced it. Only a clean check
  of that same scope resolves it, or the definition it describes no longer
  existing; a metadata-only run or another principal's run never does.
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from typing import Any
from uuid import UUID

from sqlalchemy import select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from shared.db.models import HierarchyHealthIssue
from src.api.hierarchy_key_encoding_check import (
    EncodingCheck, definition_key, principal_scope_key, scope_key,
)

log = logging.getLogger(__name__)

_PERSISTED_SEVERITIES = ("error", "warning")
_MEMBER_PREFIX = "member_"
_ENCODING_PREFIX = "key_encoding_"
# Detail keys that vary between runs of the same finding, or carry source data.
_VOLATILE_DETAIL_KEYS = frozenset({
    "sample_keys", "sampled", "truncated", "reason", "reason_key", "reason_params",
    "error",
})


def _occurrence_key(issue_type: str, detail: dict[str, Any] | None) -> str:
    stable = {
        k: v for k, v in (detail or {}).items() if k not in _VOLATILE_DETAIL_KEYS
    }
    return issue_type + "|" + json.dumps(stable, sort_keys=True, default=str)


def _persisted_detail(detail: dict[str, Any] | None) -> dict[str, Any]:
    return {k: v for k, v in (detail or {}).items() if k != "sample_keys"}


def _category_examined(issue_type: str, members_probed: bool) -> bool:
    return members_probed or not issue_type.startswith(_MEMBER_PREFIX)


def _encoding_finding_resolved(
    detail: dict[str, Any] | None, encoding: EncodingCheck | None,
    issue_type: str | None = None,
) -> bool:
    """Whether a stored key-format finding is settled by this run.

    Settled means: the declaration it describes is gone; or the same
    declaration was checked clean now by the same user and persona; or the
    same finding was recorded again for the current deployment (the newer row
    carries it). A run that did not check, including the first run after a
    redeploy, settles nothing (Bug-10857).
    """
    if encoding is None:
        return False
    d = detail or {}
    extra: list[object] = []
    if "date_source_id" in d or "time_unit" in d:
        extra = [d.get("date_source_id"), d.get("time_unit")]
    # Rows written before Bug-10857 carry the deployment in their detail; it
    # is not part of the declaration identity and is ignored here.
    identity = definition_key(
        d.get("level_id"), d.get("key_attribute_id"), d.get("key_encoding"), *extra,
    )
    if identity not in encoding.definitions:
        return True
    scope = principal_scope_key(d)
    if scope_key(d) in encoding.clean_scopes or scope in encoding.clean_principal_scopes:
        return True
    return issue_type is not None and any(
        issue.get("issue_type") == issue_type
        and issue.get("severity") in _PERSISTED_SEVERITIES
        and principal_scope_key(issue.get("detail")) == scope
        for issue in encoding.issues
    )


async def sync_hierarchy_health_issues(
    db: AsyncSession,
    model_id: UUID,
    hierarchy_id: UUID,
    issues: list[dict[str, Any]],
    *,
    members_probed: bool,
    encoding: EncodingCheck | None = None,
) -> None:
    """Stage the reconciliation of one hierarchy's findings; caller commits."""
    now = datetime.now(timezone.utc)
    try:
        async with db.begin_nested():
            # Released at the caller's commit/rollback (transaction-scoped).
            await db.execute(
                text("SELECT pg_advisory_xact_lock(hashtext(:k))"),
                {"k": f"hierarchy_health_issues:{hierarchy_id}"},
            )
            open_rows = (
                await db.execute(
                    select(HierarchyHealthIssue).where(
                        HierarchyHealthIssue.hierarchy_id == hierarchy_id,
                        HierarchyHealthIssue.model_id == model_id,
                        HierarchyHealthIssue.resolved_at.is_(None),
                    )
                )
            ).scalars().all()
            open_by_key: dict[str, list[HierarchyHealthIssue]] = {}
            for row in open_rows:
                open_by_key.setdefault(
                    _occurrence_key(row.issue_type, row.detail), [],
                ).append(row)
            current: set[str] = set()
            for issue in issues:
                if issue.get("severity") not in _PERSISTED_SEVERITIES:
                    continue
                itype = issue.get("issue_type", "")
                key = _occurrence_key(itype, issue.get("detail"))
                if key in current:
                    continue
                current.add(key)
                if key not in open_by_key:
                    db.add(HierarchyHealthIssue(
                        hierarchy_id=hierarchy_id,
                        model_id=model_id,
                        issue_type=itype,
                        severity=issue["severity"],
                        detail=_persisted_detail(issue.get("detail")),
                        detected_at=now,
                    ))
            for key, rows in open_by_key.items():
                if key in current:
                    # Still present: keep one open row, retire extra copies
                    # left by an earlier unserialised run.
                    for extra in rows[1:]:
                        extra.resolved_at = now
                elif rows[0].issue_type.startswith(_ENCODING_PREFIX):
                    if _encoding_finding_resolved(rows[0].detail, encoding, rows[0].issue_type):
                        for row in rows:
                            row.resolved_at = now
                elif _category_examined(rows[0].issue_type, members_probed):
                    for row in rows:
                        row.resolved_at = now
    except SQLAlchemyError:
        log.warning(
            "Bug-10207: hierarchy health issues for hierarchy %s were not "
            "persisted; the health response is unaffected.",
            hierarchy_id, exc_info=True,
        )
