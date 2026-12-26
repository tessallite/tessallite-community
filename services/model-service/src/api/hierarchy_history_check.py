"""Period history checks for time hierarchies (Bug-11016, Bug-11255).

Both read the members of the level directly below the top, the same way the
key-format check does: one statement on the CALLER'S persona model query
through the query router, with the caller's own bearer, during the
modeller's live hierarchy-health run (``probe_members=true``). They read no
source table themselves and hold no calendar knowledge. The findings are
advisory: no answer waits for or reads them.

* Unmatched level. A comparison with the previous year matches a member by
  its identity (query router, ``rewrite/period_map.py``). A level that
  declares no comparison value and no month key format is identified by its
  key, and only once some key shows up under two top-level members. When at
  least two top-level members are seen and no key of the level is seen under
  two of them, prior-year figures at that level and below are empty: the
  modeller declares the identity.
* Short history. A comparison with the previous quarter, month or week reads
  the member at the same place inside the previous parent, and that place is
  learned from the model's own rows. A history that starts part-way through
  its first top-level member shows that member's children too early. Children
  also seen under a later top-level member are placed correctly from there;
  children seen ONLY under the first one keep a place that may be wrong. The
  finding marks a history that starts part-way through; the same condition
  for deeper levels needs each parent's position and is not examined here.
  Prior-year figures do not use places.

The date the members are ordered by is the hierarchy's period date. A
calendar-table hierarchy is built on the calendar table's date key, which is
not a field of the model; the model joins that key to a date of the fact, and
on the persona model query the two hold the same value on every row. The
check then orders the members by each published date the model joins to the
period date ("built on a date or a column joined to it" is the one rule of
``shared.semantic.variant_date``) and reports the longest list of members at
risk (Bug-11047).

The finding is scoped to what the caller's persona can read at the moment of
the check. Its detail carries level names and counts, never member values.
"""
from __future__ import annotations

from typing import Any
from uuid import UUID

from fastapi import HTTPException

from shared.connector_qualify import safe_ident
from shared.typed_member_ref import encode_jsonb_member_key_token
from shared.security.execute_contract import RowSecurityDeniedError

SHORT_HISTORY = "member_period_history_short"
UNMATCHED = "member_period_level_unmatched"
UNCHECKED = "period_history_unchecked"


def keys_never_shared(rows: list[tuple[Any, Any, Any]]) -> tuple[int, int] | None:
    """``(members of the level, top-level members)`` when at least two
    top-level members are seen and no key of the level is seen under two of
    them; otherwise None. ``rows`` are (top key, second key, first date)."""
    tops_by_key: dict[Any, set] = {}
    tops: set = set()
    for top, second, first in rows:
        if top is None or second is None or first is None:
            continue
        top = encode_jsonb_member_key_token(top)
        second = encode_jsonb_member_key_token(second)
        tops.add(top)
        tops_by_key.setdefault(second, set()).add(top)
    if len(tops) < 2 or any(len(seen) > 1 for seen in tops_by_key.values()):
        return None
    return len(tops_by_key), len(tops)


def members_placed_from_a_cut_parent(rows: list[tuple[Any, Any, Any]]) -> tuple[int, int] | None:
    """How many second-level members have a place learned only from a first
    top-level member that may be cut short.

    ``rows`` are (top key, second key, first date) per member. Returns
    ``(members at risk, top-level members seen)``, or None when there is
    nothing to report: only one top-level member is seen, the first is shown
    to be whole (a member it shares with a later one stands at the same place
    in both), or every member under it is also seen under a later one.
    """
    by_top: dict[Any, dict[Any, Any]] = {}
    for top, second, first in rows:
        if top is None or second is None or first is None:
            continue
        top = encode_jsonb_member_key_token(top)
        second = encode_jsonb_member_key_token(second)
        seen = by_top.setdefault(top, {})
        seen[second] = min(seen.get(second, first), first)
    if len(by_top) < 2:
        return None
    ordered = sorted(by_top, key=lambda top: min(by_top[top].values()))
    first_top, later = ordered[0], ordered[1:]

    def place(top: Any) -> dict[Any, int]:
        members = sorted(by_top[top], key=lambda member: by_top[top][member])
        return {member: index for index, member in enumerate(members)}

    first_places = place(first_top)
    # A member has a counterpart under another top-level member only where the
    # same member stands under both. While no member of the level has been
    # seen under two of them (its values never repeat, or the history is
    # shorter than one top-level member), comparisons with the previous one
    # are empty and a cut first member has nothing to misplace (Bug-11047).
    times_seen: dict[Any, int] = {}
    for members in by_top.values():
        for member in members:
            times_seen[member] = times_seen.get(member, 0) + 1
    if max(times_seen.values()) < 2:
        return None
    only_first = set(first_places)
    for top in later:
        places = place(top)
        if any(first_places[m] == places[m] for m in first_places.keys() & places.keys()):
            return None
        only_first -= set(places)
    return (len(only_first), len(ordered)) if only_first else None


async def _dates_joined_to_the_period_date(db: Any, hier: Any) -> list[str]:
    """Published fields that hold the hierarchy's period date through a join.

    Read from the deployed model, as the level keys are. Which column is the
    same date as the period date is the shared rule's answer (``same_date``):
    a column the model joins to it. Nothing is decided from a name or a type.
    """
    from shared.semantic.variant_date import date_joins, hierarchy_date_source, same_date
    from src.deployed_metadata import deployed_family

    try:
        family = await deployed_family(db, model_id=hier.model_id, family="hierarchies")
    except Exception:
        return []
    snapshot = getattr(family, "snapshot", None)
    if not isinstance(snapshot, dict):
        return []
    hierarchy = next(
        (
            row for row in snapshot.get("hierarchies") or []
            if isinstance(row, dict) and str(row.get("id")) == str(hier.id)
        ),
        None,
    )
    source = hierarchy_date_source(hierarchy) if hierarchy is not None else None
    if source is None:
        return []
    joins = date_joins(
        snapshot.get("joins") or [], snapshot.get("tables") or [],
        snapshot.get("columns") or [],
    )
    return sorted({
        row["name"] for row in snapshot.get("dimensions") or []
        if isinstance(row, dict)
        and row.get("is_invalid") is not True
        and isinstance(row.get("name"), str) and row["name"]
        and row.get("source_column_id") is not None
        and same_date(source, ("column", row["source_column_id"]), joins)
    })


_NOT_PUBLISHED = (
    "the level keys, and the hierarchy's period date or a date the model joins "
    "to it, must be published as fields of the deployed model."
)


async def check_period_history(
    db: Any,
    hier: Any,
    levels: list[Any],
    *,
    model_slug: str | None,
    bearer: str | None,
    persona_id: UUID | None,
    run: bool,
) -> list[dict[str, Any]]:
    """The short-history finding of one time hierarchy, when ``run``."""
    from src.api.hierarchies import _execute_via_router
    from src.api.hierarchy_key_encoding_check import DeployedLevelBasis, deployed_level_basis

    config = hier.date_config if isinstance(getattr(hier, "date_config", None), dict) else {}
    ordered = sorted(levels, key=lambda level: level.ordinal or 0)
    if (not run or not bearer or not model_slug or len(ordered) < 2
            or getattr(hier, "dimension_kind", None) != "time"
            or not config.get("source_attribute_id")):
        return []
    top, second = ordered[0], ordered[1]
    detail = {
        "level_name": second.name, "ordinal": second.ordinal,
        "parent_level_name": top.name, "hierarchy": getattr(hier, "name", None),
    }

    def unchecked(reason: str) -> list[dict[str, Any]]:
        return [{
            "issue_type": UNCHECKED, "severity": "info",
            "detail": {
                **detail,
                "reason_key": "hierarchies.healthIssue.periodHistoryUncheckedReason",
                "reason_params": {"level": second.name, "cause": reason},
                "reason": f"The history of level '{second.name}' was not checked: {reason}",
            },
        }]

    names = []
    date_names: list[str] = []
    second_basis = None
    for level in (top, second):
        deployed = await deployed_level_basis(db, hier, level)
        if not isinstance(deployed, DeployedLevelBasis) or not deployed.key_dimension:
            return unchecked(_NOT_PUBLISHED)
        names.append(deployed.key_dimension)
        date_names = [deployed.date_dimension] if deployed.date_dimension else []
        second_basis = deployed
    if not date_names:
        date_names = await _dates_joined_to_the_period_date(db, hier)
    if not date_names:
        return unchecked(_NOT_PUBLISHED)
    top_name, second_name = (safe_ident(name) for name in names)
    found = unmatched = None
    # A declared identity, or a full-date key (named by the metadata check),
    # needs no observation of shared keys.
    observe_keys = not (second_basis.declares_identity or second_basis.key_is_date)
    for date_name in date_names:
        if len({*names, date_name}) < 3:
            continue
        sql = (
            f"SELECT {top_name}, {second_name}, MIN({safe_ident(date_name)}) AS first_date "
            f"FROM {safe_ident(model_slug)} GROUP BY {top_name}, {second_name}"
        )
        try:
            rows = await _execute_via_router(
                str(hier.model_id), sql, bearer,
                persona_id=str(persona_id) if persona_id is not None else None,
            )
        except RowSecurityDeniedError:
            return unchecked("row security denies every row to you.")
        except HTTPException as exc:
            return unchecked(f"the check query failed ({exc.detail}).")
        members = [(row.get(names[0]), row.get(names[1]), row.get("first_date")) for row in rows]
        if observe_keys and unmatched is None:
            unmatched = keys_never_shared(members)
        by_this_date = members_placed_from_a_cut_parent(members)
        if by_this_date is not None and (found is None or by_this_date[0] > found[0]):
            found = by_this_date
    issues: list[dict[str, Any]] = []
    if unmatched is not None:
        level_members, parents = unmatched
        issues.append({
            "issue_type": UNMATCHED, "severity": "warning",
            "detail": {
                **detail, "members_seen": level_members, "parents_seen": parents,
                "reason_key": "hierarchies.healthIssue.periodLevelUnmatchedReason",
                "reason_params": {"level": second.name, "parent": top.name, "parents": parents},
                "reason": (
                    f"Level '{second.name}' never shows the same key under two "
                    f"'{top.name}' members, and it has no key format and no "
                    "comparison value, so a prior-year figure cannot tell which "
                    "member matches which. Prior-year figures at this level and "
                    "below are empty, with a note. Set the level's key format or "
                    "comparison value, then deploy."
                ),
            },
        })
    if found is not None:
        at_risk, parents = found
        issues.append({
            "issue_type": SHORT_HISTORY, "severity": "warning",
            "detail": {
                **detail, "members_at_risk": at_risk, "parents_seen": parents,
                "reason_key": "hierarchies.healthIssue.periodHistoryShortPlaceReason",
                "reason_params": {
                    "level": second.name, "parent": top.name, "count": at_risk, "parents": parents,
                },
                "reason": (
                    f"{at_risk} member(s) of level '{second.name}' have been seen only "
                    f"under the first '{top.name}' of the data, and that '{top.name}' "
                    f"does not start at its own first '{second.name}'. Prior-quarter, "
                    "prior-month and prior-week figures read the member at the same "
                    "place inside the previous parent, and places are learned from the "
                    "data, so those figures at this level and below can read the wrong "
                    f"member until more history is loaded under a later '{top.name}'. "
                    "Prior-year figures are not affected. Nothing needs to be changed "
                    "in the model."
                ),
            },
        })
    return issues
