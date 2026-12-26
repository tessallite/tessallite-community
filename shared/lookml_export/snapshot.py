"""Read the deployed model version from an exported file for LookML generation.

LookML describes what the gateway serves, which is the deployed version of a
model, never its draft (constitution 1.21, 1.22). Two exported files carry a
deployed version: the model version read
(``GET /projects/{p}/models/{m}/versions/{deployed_version_id}``) and the
project export, whose models carry their saved versions and deploy pointer.
The single-model snapshot export holds the draft and is refused.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any


class SnapshotInputError(ValueError):
    """Raised when an input is not an identifiable deployed Tessallite model."""


@dataclass(frozen=True)
class ModelSnapshot:
    project_key: str
    project_name: str
    model_key: str
    model_slug: str
    model_display_name: str
    snapshot: dict[str, Any]
    # Id of the deployed model version the snapshot is.
    version_id: str


_DRAFT_EXPORT_REFUSAL = (
    "A model snapshot export holds the model's draft, not its deployed version. "
    "Read the deployed version with GET /api/v1/projects/{project_id}/models/"
    "{model_id}/versions/{deployed_version_id} or export the project, and run "
    "the command on that file."
)


def _require_snapshot_shape(snapshot: dict[str, Any]) -> None:
    for name in ("model", "tables", "columns", "dimensions", "measures", "joins"):
        if name not in snapshot:
            raise SnapshotInputError(f"Model snapshot is missing {name!r}")
    if not isinstance(snapshot["model"], dict):
        raise SnapshotInputError("Model snapshot 'model' must be an object")
    for name in ("tables", "columns", "dimensions", "measures", "joins"):
        if not isinstance(snapshot[name], list):
            raise SnapshotInputError(f"Model snapshot {name!r} must be a list")


def _load_version(payload: dict[str, Any], project: str, model: str) -> ModelSnapshot:
    if payload.get("is_deployed") is not True:
        raise SnapshotInputError(
            f"Model version {payload.get('version_number')!r} is not the deployed version; "
            "read the version the model has deployed."
        )
    if payload.get("snapshot_unavailable") or not isinstance(payload.get("snapshot"), dict):
        raise SnapshotInputError("The deployed model version has no stored snapshot.")
    return _selected(payload["snapshot"], project, model, payload.get("id"))


def _selected(snapshot: dict, project: str, model: str, version_id: object) -> ModelSnapshot:
    _require_snapshot_shape(snapshot)
    row = snapshot["model"]
    if not isinstance(version_id, str) or not version_id.strip():
        raise SnapshotInputError("Missing deployed version ID")
    if not project or row.get("project_id") != project:
        raise SnapshotInputError(f"Project {project!r} does not match model version")
    if not all(isinstance(row.get(k), str) and row[k].strip() for k in ("id", "slug")):
        raise SnapshotInputError("Missing deployed model ID or slug")
    if model not in (row["id"], row["slug"]):
        raise SnapshotInputError(f"Model {model!r} does not match model version")
    return ModelSnapshot(
        project_key=project, project_name=row["slug"], model_key=row["id"],
        model_slug=row["slug"], model_display_name=row.get("display_name") or row["slug"],
        snapshot=snapshot, version_id=version_id,
    )


def _objects(payload: dict, name: str) -> list[dict]:
    rows = payload.get(name)
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise SnapshotInputError(f"Expected a list of objects in {name!r}")
    return rows


def _load_project_export(payload: dict[str, Any], project: str, model: str) -> ModelSnapshot:
    origin, project_row = payload.get("exported_from"), payload.get("project")
    if not isinstance(origin, dict) or not isinstance(project_row, dict):
        raise SnapshotInputError("Missing project export identity")
    project_id = origin.get("project_id")
    if (
        not isinstance(project_id, str) or not project_id.strip()
        or not project or project not in (project_id, project_row.get("slug"))
        or project_row.get("id", project_id) != project_id
    ):
        raise SnapshotInputError(f"Project {project!r} does not match project export")

    matches = []
    for item in _objects(payload, "models"):
        row = item.get("model")
        if not isinstance(row, dict):
            raise SnapshotInputError("Missing model identity in project export")
        if model in (row.get("id"), row.get("slug")):
            matches.append(item)
    if len(matches) != 1:
        raise SnapshotInputError(f"Expected exactly one model matching {model!r} in project export")
    item = matches[0]
    row = item["model"]
    version_id = item.get("exported_deployed_version_id")
    if not version_id:
        raise SnapshotInputError(f"Model {model!r} has no deployed version in the project export")
    versions = [v for v in _objects(item, "model_versions") if v.get("id") == version_id]
    if len(versions) != 1:
        raise SnapshotInputError(f"Missing or ambiguous deployed version for model {model!r}")
    version = versions[0]
    snapshot = version.get("snapshot_json")
    if version.get("snapshot_unavailable") or not isinstance(snapshot, dict) or not snapshot:
        raise SnapshotInputError(f"No stored snapshot for deployed model {model!r}")
    selected = _selected(snapshot, project_id, model, version_id)
    if (
        row.get("project_id") != project_id or row.get("id") != selected.model_key
        or row.get("slug") != selected.model_slug or version.get("model_id") != selected.model_key
    ):
        raise SnapshotInputError(f"Contradictory project or model identity for {model!r}")
    return selected


def load_snapshot(path: Path, *, project: str, model: str) -> ModelSnapshot:
    """Load the deployed version from a model version read or a project export."""
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise SnapshotInputError(f"Cannot read snapshot file {path}: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise SnapshotInputError(f"Snapshot file is not valid JSON: {exc}") from exc
    if not isinstance(payload, dict):
        raise SnapshotInputError("Snapshot file root must be a JSON object")
    if isinstance(payload.get("bundle"), dict):
        payload = payload["bundle"]
    export_format = payload.get("export_format")
    if export_format == "tessallite-model/v1":
        raise SnapshotInputError(_DRAFT_EXPORT_REFUSAL)
    if export_format == "tessallite-project/v1":
        return _load_project_export(payload, project, model)
    if export_format is None and "is_deployed" in payload and "snapshot" in payload:
        return _load_version(payload, project, model)
    raise SnapshotInputError(
        "Unsupported snapshot file; expected a model version read or a "
        "tessallite-project/v1 project export"
    )
