"""Describe what an aggregate or pocket build physically materialised.

Builds record aggregate grain keys in ``grain_keys`` and pocket output columns
in ``row_manifest``. The query router reads aggregate grain keys when proving
whether a built grain can answer a derived-grain query, and reads pocket
columns when checking the serving surface. Manifest hashes use build-time
metadata and stable identities. Retained attribute-edge and passenger fields
are written empty.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field
from typing import Any, Optional


# Manifest structural version. Bump when the manifest SHAPE changes in a way that
# should invalidate trust in older manifests (spec I8/I12): a router (Phase 4+)
# accepts only a manifest_version it understands.
# Bug-8813: bumped to 2 so every manifest written before the cross-project
# BigQuery guard landed (2026-08-05) is refused at serve time. Old manifests
# that were written in the ~7-day window between producer landing and the
# cross-project guard's deployment survive a simple version check (they still
# carry version 1) and would be admitted under RLS. A bump costs one refresh
# cycle to re-record and provides belt-and-suspenders defence alongside the
# serve-time project check.
MANIFEST_VERSION = 2


# Grain-key kinds (spec §5.2).
KIND_PHYSICAL_COLUMN = "PHYSICAL_COLUMN"
KIND_MODELLED_EXPRESSION = "MODELLED_EXPRESSION"
KIND_ARTIFACT_EXPRESSION = "ARTIFACT_EXPRESSION"

@dataclass
class MaterializedGrainKey:
    """One ordered grain key of a built aggregate (spec §5.2).

    ``key_id`` is ``dim:<uuid>`` for a physical/modelled key or ``expr:<sha256>``
    for an artifact-owned expression key. ``physical_column`` is the generated /
    bound physical name in the built table; the human expression stays metadata
    (a generated physical name never becomes a semantic guess — §5.2).
    """
    ordinal: int
    key_id: str
    kind: str
    physical_column: str
    logical_name: Optional[str] = None
    source_dimension_id: Optional[str] = None
    source_uda_id: Optional[str] = None
    canonical_expression: Optional[str] = None
    expression_fingerprint: Optional[str] = None
    input_column_ids: list[str] = field(default_factory=list)
    output_type: Optional[str] = None
    nullable: bool = True
    manifest_version: int = MANIFEST_VERSION

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class MaterializedRowColumn:
    """One materialised OUTPUT column of a built pocket table (spec §5.2).

    SECURITY-LOAD-BEARING (Bug-8393). ``logical_name`` and ``physical_column``
    both carry the identifier the pocket TABLE exposes VERBATIM — read back from
    the target catalogue by ``shared/pocket/row_manifest.py``, never parsed from
    the materialisation SELECT and never inferred from the model shape. The
    query-router's RLS gate (Bug-8018) resolves the exposed name as
    ``logical_name or physical_column`` and matches security dimension columns
    against it EXACTLY (case-sensitive), so a paraphrased or case-folded name
    makes the gate fall back to source rather than serve.
    ``source_column_id`` is additive build provenance from the governed bind;
    old manifests leave it absent and cannot resolve ambiguous source names.
    """
    ordinal: int
    logical_name: Optional[str] = None
    physical_column: Optional[str] = None
    output_type: Optional[str] = None
    source_column_id: Optional[str] = None
    nullable: bool = True
    manifest_version: int = MANIFEST_VERSION

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class RowManifest:
    """Versioned row-population manifest for a pocket (spec §5.2).

    Records the deployed model/version, exact row-population definition +
    fingerprint, ordered materialised column descriptors, source semantic
    context, build/refresh id, and manifest hash. ``attribute_edges`` is always
    empty (Bug-10631) and kept for manifest-shape stability.

    ``columns`` is NOT descriptive metadata (Bug-8393). It is the authoritative,
    branch-independent record of what the built pocket table exposes, and the
    query-router serves a pocket under active row-level security ONLY when every
    security column is present in it (Bug-8018). It is written by
    ``shared/pocket/row_manifest.write_pocket_row_manifest`` on every completed
    pocket refresh, in the same transaction as ``active_refresh_run_id``; the
    consumer trusts it only while ``build_refresh_run_id ==
    PocketDefinition.active_refresh_run_id`` and ``manifest_version ==
    MANIFEST_VERSION``.
    """
    deployed_version_id: Optional[str]
    row_definition_fingerprint: Optional[str]
    columns: list[dict[str, Any]] = field(default_factory=list)
    attribute_edges: list[dict[str, Any]] = field(default_factory=list)
    build_refresh_run_id: Optional[str] = None
    # Bug-8473: the routing identity of the storage this build wrote to —
    # ``{target_id, project_connection_id, routing_fingerprint}``. The column
    # names above identify a table only WITHIN a database; which database they
    # resolve to is decided by mutable control-plane state (a target's
    # connection and config). The query-router refuses to scan a pocket whose
    # recorded binding no longer matches live state, so a re-pointed target
    # cannot serve rows from a foreign same-named table.
    target_binding: Optional[dict[str, Any]] = None
    # Bug-8780: the routing identity of the SOURCE database this build read
    # from — ``{model_id, source_connection_id, source_connection_project_id,
    # routing_fingerprint}``. Pockets previously recorded only target binding;
    # adding source binding means the serve-time guard can detect a source
    # re-point (e.g. ``source_db.fallback_*`` changes) and refuse the pocket
    # rather than serving rows from the old database while the source route
    # reads the new one.
    source_binding: Optional[dict[str, Any]] = None
    fact_group_id: Optional[str] = None
    manifest_hash: Optional[str] = None
    manifest_version: int = MANIFEST_VERSION
    result_order: Optional[list[dict[str, Any]]] = None
    physical_table_name: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        result = asdict(self)
        # Preserve the immutable hash of existing unscoped builds.
        if self.fact_group_id is None:
            result.pop("fact_group_id")
        if self.result_order is None:
            result.pop("result_order")
        if self.physical_table_name is None:
            result.pop("physical_table_name")
        return result


def _stable_hash(payload: Any) -> str:
    """Deterministic sha256 over a JSON-canonical payload (spec I8/I12).

    ``sort_keys`` + ``default=str`` make the hash order-insensitive at the dict
    level and UUID/str tolerant, so the same build always hashes the same.
    """
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, default=str).encode()
    ).hexdigest()[:64]


def compute_row_manifest_hash(manifest: RowManifest) -> str:
    """Immutable build-truth hash over a pocket row manifest (spec §5.2)."""
    d = manifest.to_dict()
    d.pop("manifest_hash", None)
    d.pop("build_refresh_run_id", None)  # run id is a live binding, not identity
    return _stable_hash(d)


def record_aggregate_grain_manifest(
    *,
    artifact: Any,
    artifact_refresh_run_id: Any,
    grain_keys: Optional[list] = None,
) -> None:
    """Persist a built aggregate's ordered grain manifest (spec §3.6).

    Called inside the build/refresh transaction after the run completed. Writes
    the REAL ordered ``grain_keys`` (the shared build planner's output; when the
    caller supplies none, the existing manifest is kept so a grain list never
    regresses to ``[]``) and points ``active_refresh_run_id`` at this run: the
    build is the proof for a physical or expression grain. The completed run
    identifies the current generation even when the aggregate has no grain.
    ``attribute_edges`` and ``passenger_columns`` are written empty.
    """
    draft = grain_keys
    if draft is None:
        draft = list(getattr(artifact, "grain_keys", None) or [])
    grain_key_dicts = [
        gk.to_dict() if hasattr(gk, "to_dict") else dict(gk) for gk in draft
    ]
    artifact.grain_keys = grain_key_dicts
    artifact.attribute_edges = []
    artifact.passenger_columns = []
    artifact.active_refresh_run_id = artifact_refresh_run_id
