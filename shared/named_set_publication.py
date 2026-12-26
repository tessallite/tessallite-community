"""Deployed-snapshot authority for named-set serving and publication eligibility.

The deployed model snapshot is the single serving authority for a named set's
definition on every consumer surface: MDX discovery and inlining, previews and
SQL ``@Name`` expansion. An undeployed draft edit must never change what a
consumer computes.

Certification starts with the deployed definition. Explicit governance changes
can update it immediately. Definition edits only demote the draft. Other
governance and audit fields come from the live row. A consumer is served only
an eligible publication; a modeller of the model may also use a deployed draft.

The model service and the query router both resolve served named sets here, so
the catalogue and SQL execution apply one rule.

Fail-closed contract, shared with ``kpi_deploy_resolver`` via
``deploy_resolver_core``:
- deployed pointer set but the version row / snapshot is missing, empty or
  malformed -> ``NamedSetSnapshotInvalidError``; never fall back to live drafts.
- snapshot present but the named-set id is absent -> withheld. The set was
  created after the last deploy, so no deployed definition exists for it and it
  must not reach a consumer.
- undeployed model -> no serving authority; every set is withheld from consumer
  surfaces. The model builder does not use this resolver and keeps showing
  the live draft.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, get_args
from uuid import UUID

from sqlalchemy import case, or_, select, true
from sqlalchemy.ext.asyncio import AsyncSession

from shared.db.models import Model, ModelVersion, NamedSet, NamedSetVersion
from shared.schemas.domains.governance_advanced import CertificationStatus
from shared.semantic.named_set_binding import NamedSetSurface
from shared.model_snapshot.governance_fields import NAMED_SET_GOVERNANCE_FIELDS
from shared.model_snapshot.import_contracts import (
    NamedSetPublication, SnapshotSchemaError, named_set_revert_publication,
)
from shared.deploy_resolver_core import (
    SnapshotValueError,
    build_served_row,
    index_snapshot_rows,
    load_deployed_snapshot,
    malformed_snapshot_families,
)

SNAPSHOT_FAMILY = "named_sets"
CERTIFICATION_STATUSES = get_args(CertificationStatus)
CERTIFICATION_VERSION_KEY = "certification_after_model_version"
CERTIFICATION_EVENT_KEY = "is_certification_change"
PUBLISHED_CERTIFICATION_KEY = "published_certification_status"
CERTIFICATION_REPLAY_KEY = "certification_history_version"
CERTIFICATION_DEPLOYMENT_KEY = "certification_deployed_version_id"
DYNAMIC_BUILDER_TYPES = {"topN", "filter", "sql_query"}
_GENERATED_BUILDER_FIELDS = {"members", "refresh_context", "last_refreshed_at", "saved_query"}

# Serving resolves certification against the deployment and its governance history.
_LIVE_GOVERNANCE_FIELDS: tuple[str, ...] = tuple(
    field for field in NAMED_SET_GOVERNANCE_FIELDS if field != "certification_status"
) + (
    "created_at",
    "updated_at",
)

# Identity columns always come from the live row: a snapshot row carries the
# same id/model_id, but anchoring on the live row means a re-keyed import can
# never mis-bind a definition onto the wrong set.
_IDENTITY_FIELDS: tuple[str, ...] = ("id", "model_id")


class NamedSetSnapshotInvalidError(Exception):
    """Raised when a DEPLOYED model's snapshot cannot authorise named-set serving.

    Distinguishes DEPLOYED_SNAPSHOT_INVALID from UNDEPLOYED (F-013-05): a serving
    surface must fail closed rather than fall back to live drafts.
    """

    error_code = "DEPLOYED_SNAPSHOT_INVALID"


@dataclass(frozen=True)
class ResolvedNamedSet:
    """A named set resolved from the deployed snapshot for serving."""

    named_set: NamedSet   # detached ORM instance: snapshot def + live governance
    deployed_version_id: UUID
    deploy_epoch: int
    surface: NamedSetSurface
    eligible: bool


def build_served_named_set(
    snapshot_named_set: dict[str, Any], live_named_set: NamedSet
) -> NamedSet:
    """Build a detached NamedSet: snapshot definition + live governance overlay."""
    try:
        served = build_served_row(
            NamedSet,
            snapshot_named_set,
            live_named_set,
            governance_fields=_LIVE_GOVERNANCE_FIELDS,
            identity_fields=_IDENTITY_FIELDS,
        )
    except SnapshotValueError as exc:
        raise NamedSetSnapshotInvalidError(str(exc)) from exc
    if served.certification_status not in CERTIFICATION_STATUSES:
        raise NamedSetSnapshotInvalidError("The deployed named set has invalid certification.")
    return served


def _certification_history_filter(named_set_ids: list[UUID]):
    history = NamedSetVersion.snapshot
    summary = NamedSetVersion.change_summary
    return (
        NamedSetVersion.named_set_id.in_(named_set_ids),
        or_(
            history.has_key(CERTIFICATION_VERSION_KEY),
            history.has_key(CERTIFICATION_EVENT_KEY),
            history.has_key(PUBLISHED_CERTIFICATION_KEY),
            history.has_key(CERTIFICATION_REPLAY_KEY),
            summary == "Certified",
            summary.like("Certification: % -> %"),
            _deprecation_event_filter(),
        ),
    )


def _deprecation_event_filter():
    summary = NamedSetVersion.change_summary
    return or_(summary == "Deprecated", summary.like("Deprecated (replacement: %"))


async def named_set_replacement_revision(db: AsyncSession, named_set_id: UUID) -> str | None:
    """The latest action that explicitly set or cleared the replacement link."""
    event_id = await db.scalar(
        select(NamedSetVersion.id)
        .where(NamedSetVersion.named_set_id == named_set_id, _deprecation_event_filter())
        .order_by(NamedSetVersion.version_number.desc())
        .limit(1)
    )
    return str(event_id) if event_id is not None else None


def named_set_certification_history(named_set_id: UUID):
    return (
        select(NamedSetVersion)
        .where(*_certification_history_filter([named_set_id]))
        .order_by(NamedSetVersion.version_number.desc())
    )


async def certification_replay_matches(
    db: AsyncSession, named_set_id: UUID, *, expected: int, target: int,
) -> bool:
    snapshot = NamedSetVersion.snapshot
    history = await db.execute(named_set_certification_history(named_set_id).with_only_columns(
        NamedSetVersion.version_number,
        snapshot.has_key(CERTIFICATION_REPLAY_KEY),
        snapshot[CERTIFICATION_REPLAY_KEY],
    ))
    positions: dict[int, int | None] = {0: 0}
    rows = history.all()
    for version, replayed, cutoff in reversed(rows):
        # A replay writes a new history row but restores an earlier position.
        # Follow that position so repeated and consecutive undo/redo still work.
        if not replayed:
            positions[version] = version
        elif type(cutoff) is int and 0 <= cutoff < version:
            positions[version] = positions.get(cutoff)
    latest = rows[0][0] if rows else 0
    expected_position = positions.get(expected)
    return (
        expected_position is not None
        and expected_position == positions.get(latest)
        and positions.get(target) is not None
    )


async def _publication_certification(
    db: AsyncSession, model_id: UUID, version_id: UUID, baselines: dict[UUID, NamedSetPublication],
    *, grant_definitions: dict[UUID, tuple[Any, ...]],
) -> dict[UUID, NamedSetPublication]:
    if not baselines:
        return baselines
    deployed = select(ModelVersion.version_number).where(
        ModelVersion.id == version_id, ModelVersion.model_id == model_id,
    ).subquery()
    history = NamedSetVersion.snapshot
    replayed_publication = history.has_key(PUBLISHED_CERTIFICATION_KEY)
    publication = history[CERTIFICATION_DEPLOYMENT_KEY].astext
    event_status = case(
        (replayed_publication, history[PUBLISHED_CERTIFICATION_KEY].astext),
        else_=history["certification_status"].astext,
    )
    approval_statuses = ("certified", "shared")
    result = await db.execute(
        select(
            NamedSetVersion.named_set_id,
            NamedSetVersion.version_number,
            event_status,
            replayed_publication,
            history[CERTIFICATION_VERSION_KEY],
            history.has_key(CERTIFICATION_REPLAY_KEY),
            history[CERTIFICATION_REPLAY_KEY],
            publication,
            deployed.c.version_number,
            case((event_status.in_(approval_statuses) & publication.is_distinct_from(str(version_id)), history)),
        )
        .join(deployed, true())
        .where(*_certification_history_filter(list(baselines)))
        .order_by(NamedSetVersion.named_set_id, NamedSetVersion.version_number.desc())
    )
    publications: dict[UUID, NamedSetPublication] = {}
    latest_status: dict[UUID, str] = {}
    cutoffs: dict[UUID, int] = {}
    for (
        named_set_id, event_version, certification, replayed, marker,
        has_cutoff, cutoff, publication_id, version, definition,
    ) in result:
        if named_set_id in cutoffs and event_version > cutoffs[named_set_id]:
            continue
        if has_cutoff:
            # Rewind the original events, preserving each one's applicability
            # even when another saved model version subsequently deploys.
            if type(cutoff) is not int or not 0 <= cutoff < event_version:
                raise NamedSetSnapshotInvalidError("The named set has an invalid certification history position.")
            cutoffs[named_set_id] = cutoff
            applies = publication_id == str(version_id)
        else:
            # Zero represents a decision before the first Save.
            if type(marker) is not int or not 0 <= marker <= 2_147_483_647:
                raise NamedSetSnapshotInvalidError(
                    "The published named set has an invalid certification version marker."
                )
            applies = marker >= version
            if replayed and publication_id:
                # A backfilled publication is known for its original deployment.
                try:
                    applies = UUID(publication_id) == version_id
                except ValueError as exc:
                    raise NamedSetSnapshotInvalidError(
                        "The named set has an invalid certification deployment."
                    ) from exc
        if not applies or named_set_id in publications:
            continue
        if certification not in CERTIFICATION_STATUSES:
            raise NamedSetSnapshotInvalidError("The published named set has an invalid certification event.")
        if (
            certification in approval_statuses
            and publication_id != str(version_id)
            and definition_values(definition) != grant_definitions[named_set_id]
        ):
            # An approval covers its recorded publication and the reviewed
            # definition. Deploying another version does not extend that grant.
            continue
        effective = latest_status.setdefault(named_set_id, certification)
        # Read backwards through repeated deprecations to the decision that
        # granted or withdrew access to this publication.
        if certification != "deprecated":
            publications[named_set_id] = NamedSetPublication(effective, certification != "draft")

    return {
        set_id: publications.get(set_id, NamedSetPublication.from_status(
            latest_status.get(set_id, baseline.status), previously_eligible=baseline.eligible,
        ))
        for set_id, baseline in baselines.items()
    }


async def snapshot_publications(
    db: AsyncSession, model_id: UUID, version_id: UUID,
    snapshot: dict[str, Any], pinned: list[NamedSet],
) -> dict[UUID, NamedSetPublication]:
    try:
        baseline = named_set_revert_publication(snapshot)
    except SnapshotSchemaError as exc:
        raise NamedSetSnapshotInvalidError(str(exc)) from exc
    return await _publication_certification(
        db, model_id, version_id, {
            row.id: baseline[str(row.id)] if baseline is not None
            else NamedSetPublication.from_status(row.certification_status)
            for row in pinned
        },
        grant_definitions={row.id: definition_values(row) for row in pinned},
    )


async def resolve_served_named_sets(
    db: AsyncSession, model: Model, live_named_sets: list[NamedSet], *,
    allow_draft: bool = False,
) -> tuple[list[ResolvedNamedSet], list[UUID]]:
    """Resolve the served named sets for a model against the deployed snapshot.

    This resolver owns DEFINITION, not MEMBERSHIP. It iterates the live rows and
    replaces each one's definition fields with the deployed snapshot's:
    - live row present in the snapshot -> snapshot definition + live governance;
    - live row absent from the snapshot (created since the last deploy) ->
      withheld, and reported in ``withheld_ids``, because no deployed definition
      exists for it.

    MEMBERSHIP IS DELIBERATELY LEFT LIVE-DRIVEN, and that is a known gap rather
    than an oversight — see Bug-8753, which now covers both families. Deleting a
    deployed named set without deploying still removes it from BI immediately.
    Serving "snapshot orphans" (a row the deployed version still pins but which
    no longer exists live) was implemented and then deliberately REVERTED,
    because membership turns out to be a product decision, not a bug:
    - an orphan has no live governance row, so its certification would have to
      come from the snapshot — which makes DELETING a set an admin had already
      DEPRECATED silently un-deprecate it and put it back in the BI catalogue
      badged as certified. Fixing that properly needs a governance tombstone
      retained at delete time (a migration), not a resolver tweak.
    - the sibling ``kpi_deploy_resolver`` cannot adopt orphan-serving at all
      without a decision first: ``list_kpis`` pre-filters live rows by
      ``KPI.is_deployed`` and by certification BEFORE calling its resolver, so
      driving that loop from the snapshot would resurrect KPIs an admin had
      un-deployed or drafts a viewer must not see.
    Shipping orphan-serving for named sets alone would therefore have made the
    two families disagree about the same question while leaving a governance
    hole in the one that changed. Both halves are one decision; Bug-8753 holds
    it.

    For an undeployed model ``resolved`` is empty and every live id is withheld:
    a BI surface has no serving authority to read from. Raises
    ``NamedSetSnapshotInvalidError`` for a deployed model with an invalid
    snapshot. With ``allow_draft=False``, only eligible publications are returned.
    """
    snapshot = await load_deployed_snapshot(
        db, model, family=SNAPSHOT_FAMILY, error_cls=NamedSetSnapshotInvalidError,
    )
    if snapshot is None:
        return [], [ns.id for ns in live_named_sets]
    if malformed_snapshot_families(snapshot, ("dimensions", "measures", "hierarchies")):
        raise NamedSetSnapshotInvalidError("The deployed model field surface is malformed.")
    indexed = index_snapshot_rows(snapshot, SNAPSHOT_FAMILY)
    surface = NamedSetSurface.from_objects(
        snapshot.get("dimensions"), snapshot.get("measures"), snapshot.get("hierarchies"),
    )
    version_id = model.deployed_version_id
    epoch = int(getattr(model, "deploy_epoch", 0) or 0)
    pinned: list[NamedSet] = []
    withheld: list[UUID] = []
    for live in live_named_sets:
        snap_row = indexed.get(str(live.id))
        if snap_row is None:
            withheld.append(live.id)
            continue
        pinned.append(build_served_named_set(snap_row, live))

    publications = await snapshot_publications(db, model.id, version_id, snapshot, pinned)
    resolved: list[ResolvedNamedSet] = []
    for served in pinned:
        publication = publications[served.id]
        if not allow_draft and not publication.eligible:
            continue
        served.certification_status = publication.status
        resolved.append(
            ResolvedNamedSet(
                named_set=served,
                deployed_version_id=version_id,
                deploy_epoch=epoch,
                surface=surface,
                eligible=publication.eligible,
            )
        )
    # Ordering is part of the served definition contract. A live draft rename
    # must not alter the gateway's substitution sequence before deployment.
    resolved.sort(
        key=lambda row: (
            (row.named_set.name or "").lower(),
            str(row.named_set.id),
        )
    )
    return resolved, withheld


_DEFINITION_FIELDS = tuple(
    column.name for column in NamedSet.__table__.columns
    if column.name not in (*NAMED_SET_GOVERNANCE_FIELDS, *_LIVE_GOVERNANCE_FIELDS, *_IDENTITY_FIELDS)
)


def calculated_definition(definition: dict | None) -> dict | None:
    """Return the authored rule without the generated query or refresh result."""
    if not isinstance(definition, dict) or definition.get("type") not in DYNAMIC_BUILDER_TYPES:
        return None
    return {key: value for key, value in definition.items() if key not in _GENERATED_BUILDER_FIELDS}


def definition_snapshot(row: NamedSet | dict[str, Any]) -> dict[str, Any]:
    return {
        field: row.get(field) if isinstance(row, dict) else getattr(row, field)
        for field in _DEFINITION_FIELDS
    }


def definition_values(row: NamedSet | dict[str, Any]) -> tuple[Any, ...]:
    definition = definition_snapshot(row)
    authored = calculated_definition(definition["builder_definition"])
    if authored is not None:
        definition["builder_definition"] = authored
    return tuple(definition.values())
