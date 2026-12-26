"""Transport model-persona choices to their authority; no consumer policy copy."""
from __future__ import annotations

import asyncio
from itertools import batched
from uuid import UUID

import httpx
from fastapi import HTTPException

from shared.config.bootstrap import system_snapshot_get
from shared.config.settings import get_settings
from shared.middleware.internal_bypass import internal_request_headers


def selected_model_personas(body, *, existing=None, pinned_model_id=None) -> dict[str, str]:
    """Normalize explicit choices; an omitted model retains its default."""
    provided = getattr(body, 'model_personas', None)
    choices = dict(existing or {}) if provided is None else {
        str(model): str(persona) for model, persona in provided.items()
    }
    if 'persona_id' in body.model_fields_set:
        model = (body.pinned_model_id if 'pinned_model_id' in body.model_fields_set
                 else pinned_model_id)
        if model is None and body.persona_id is not None:
            raise HTTPException(422, 'Select a model before selecting its persona.')
        if model is not None:
            if body.persona_id is None:
                choices.pop(str(model), None)
            else:
                choices[str(model)] = str(body.persona_id)
    return choices


async def validate_model_personas(project_id: UUID, choices: dict[str, str], token: str) -> None:
    """Model-service decides model ownership, persona eligibility and CLS.

    Read the existing consumption endpoint under the original caller bearer.
    No field allow-lists, persona assignment rules or mappings live here.
    """
    if not choices:
        return
    if not token:
        raise HTTPException(401, 'Authentication is required to select a model persona.')
    headers = {'Authorization': f'Bearer {token}', **internal_request_headers()}
    settings = get_settings()
    # Each independent lookup takes a tenant metadata session downstream.
    batch_size = max(1, settings.TENANT_DB_POOL_SIZE)
    timeout = system_snapshot_get("metadata.field_surface_timeout_seconds")
    async with httpx.AsyncClient(timeout=timeout) as client:
        async def verify(model_id: str, persona_id: str) -> None:
            path = f'{settings.MODEL_SERVICE_URL}/api/v1/projects/{project_id}/models/{model_id}/measures'
            try:
                response = await client.get(path, headers=headers, params={
                    'persona_id': persona_id, 'deployed_only': 'true',
                })
            except httpx.HTTPError as exc:
                raise HTTPException(503, 'Model persona verification is unavailable.') from exc
            if response.status_code >= 400:
                code = response.status_code if response.status_code < 500 else 503
                raise HTTPException(code, 'The selected model persona is unavailable or not authorized.')
            try:
                payload = response.json()
            except ValueError as exc:
                raise HTTPException(503, 'Model persona verification returned an invalid response.') from exc
            if not isinstance(payload, list):
                raise HTTPException(503, 'Model persona verification returned an invalid response.')

        for batch in batched(choices.items(), batch_size):
            # Keep refusals in selection order and drain the current batch
            # before returning or starting any more requests.
            results = await asyncio.gather(
                *(verify(model_id, persona_id) for model_id, persona_id in batch),
                return_exceptions=True,
            )
            for result in results:
                if isinstance(result, BaseException):
                    raise result


def require_model_persona_conversation(conversation, current_user=None) -> None:
    """Never reinterpret a legacy project restriction as unrestricted access."""
    if (getattr(conversation, 'requires_persona_reselection', False)
            or getattr(conversation, 'legacy_project_persona_id', None) is not None):
        raise HTTPException(409, 'This conversation uses a retired project persona. Start a new conversation using model personas.')
    if current_user is not None and getattr(current_user, 'project_persona_id', None):
        raise HTTPException(403, 'This credential uses a retired project persona. Obtain a credential with model-persona scope.')
