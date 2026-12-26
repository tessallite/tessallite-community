"""Render a complete LookML project from one selected model snapshot."""
from __future__ import annotations

import hashlib
import json
from copy import deepcopy
from dataclasses import dataclass

from .common import lookml_identifier, lookml_string
from .model import ModelEmissionError, emit_model
from .snapshot import ModelSnapshot
from .suggest import suggestion_hints
from .views import ViewEmissionError, emit_view


class EmissionError(ValueError):
    """Raised when generation cannot preserve the semantic model contract."""


@dataclass(frozen=True)
class EmittedProject:
    files: dict[str, str]
    model_hash: str
    warnings: tuple[str, ...]


def _model_hash(snapshot: dict) -> str:
    semantic_snapshot = deepcopy(snapshot)
    semantic_snapshot.pop("exported_at", None)
    canonical = json.dumps(
        semantic_snapshot, sort_keys=True, separators=(",", ":"), ensure_ascii=True
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _manifest(model: ModelSnapshot, *, project_name: str, model_hash: str) -> str:
    return "\n".join(
        [
            f"project_name: {lookml_string(project_name)}",
            "",
            "constant: tessallite_model_id {",
            f"  value: {lookml_string(model.model_key)}",
            "  export: none",
            "}",
            "",
            "constant: tessallite_model_version {",
            f"  value: {lookml_string(model.version_id)}",
            "  export: none",
            "}",
            "",
            "constant: tessallite_model_sha256 {",
            f"  value: {lookml_string(model_hash)}",
            "  export: none",
            "}",
            "",
        ]
    )


def emit_project(
    model: ModelSnapshot, *, connection: str, measure_drift: dict[str, str] | None = None,
) -> EmittedProject:
    project_name = lookml_identifier(model.project_name)
    warnings: list[str] = []
    hints = suggestion_hints(model.snapshot)
    files: dict[str, str] = {}
    emitted_names: set[str] = set()
    try:
        for table in sorted(
            model.snapshot["tables"], key=lambda item: lookml_identifier(str(item["alias"]))
        ):
            view = emit_view(
                model.snapshot,
                table,
                model_slug=model.model_slug,
                suggestions=hints,
                measure_drift=measure_drift,
                warnings=warnings,
            )
            if view.name in emitted_names:
                raise EmissionError(f"Two table aliases map to LookML view {view.name!r}")
            emitted_names.add(view.name)
            files[f"views/{view.name}.view.lkml"] = view.content
        files[f"models/{project_name}.model.lkml"] = emit_model(
            model.snapshot,
            project_name=project_name,
            connection=connection,
            warnings=warnings,
        )
    except (ModelEmissionError, ViewEmissionError, ValueError) as exc:
        raise EmissionError(str(exc)) from exc
    model_hash = _model_hash(model.snapshot)
    files["manifest.lkml"] = _manifest(
        model, project_name=project_name, model_hash=model_hash
    )
    return EmittedProject(files=files, model_hash=model_hash, warnings=tuple(dict.fromkeys(warnings)))
