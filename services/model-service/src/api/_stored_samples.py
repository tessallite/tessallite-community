"""Read admission for source values stored in governance metadata."""

from __future__ import annotations

import logging
from uuid import UUID

from shared.db.models import Model
from src.api._field_surface import bound_field_surface, require_target_surface
from src.api._persona_scope import resolve_effective_persona
from src.api._population_scope import effective_row_security_narrows

log = logging.getLogger(__name__)


async def visible_stored_sample_targets(
    db, model_id: UUID, current_user, *, surface: dict | None = None,
) -> set[tuple[str, str]]:
    """Return currently bindable targets only for the stored full-population scope.

    A field bind alone cannot authorize old examples when the caller's rows are
    narrowed. Uncertain scope withholds the examples without hiding metadata.
    """
    try:
        model = await db.get(Model, model_id)
        if model is None or model.deployed_version_id is None:
            return set()
        persona = await resolve_effective_persona(
            db, current_user=current_user, model_id=model_id,
            requested_persona_id=UUID(surface["persona_id"]) if surface and surface["persona_id"] else None,
        )
        if persona is not None and persona.default_filters:
            return set()
        if await effective_row_security_narrows(
            db, model_id=model_id, current_user=current_user,
            bypasses_rls=bool(persona is not None and persona.bypass_row_security),
        ):
            return set()
        version = str(model.deployed_version_id)
        if surface is None:
            surface = require_target_surface(await bound_field_surface(
                str(model_id), current_user,
                persona_id=str(persona.id) if persona is not None else None,
                expected_deployed_version_id=version,
                include_target_availability=True,
            ), model_id=str(model_id), version_id=version)
        return {(row["kind"], row["id"]) for row in surface["targets"]
                if row["status"] == "available"}
    except Exception as exc:
        log.warning("Stored sample scope unavailable for model %s: %s", model_id, exc)
        return set()


def entry_samples_visible(entry, targets: set[tuple[str, str]]) -> bool:
    """A stored glossary example needs one proven source attachment."""
    attachments = list(entry.attachments or [])
    return len(attachments) == 1 and (
        attachments[0].target_type, str(attachments[0].target_id)
    ) in targets
