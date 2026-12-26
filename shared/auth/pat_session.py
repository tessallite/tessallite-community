"""Directory grants resolved by model-service for a PAT session."""
from __future__ import annotations

import hashlib
import json
from uuid import UUID

import httpx
from pydantic import BaseModel

from shared.config.settings import get_settings
from shared.middleware.internal_bypass import internal_request_headers

PAT_ACCESS_REVISION_HEADER = "X-Tessallite-PAT-Access-Revision"


class PatAccess(BaseModel):
    role: str
    groups: list[str]
    claims: dict
    project_roles: dict[UUID, str]

    def revision(self) -> str:
        data = self.model_dump(mode="json")
        data["groups"] = sorted(set(self.groups))
        return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


async def resolve_pat_access_upstream(token: str) -> PatAccess:
    url = f"{get_settings().MODEL_SERVICE_URL}/internal/auth/pat-session"
    headers = {"Authorization": f"Bearer {token}", **internal_request_headers()}
    async with httpx.AsyncClient(timeout=5.0) as client:
        response = await client.get(url, headers=headers)
    response.raise_for_status()
    return PatAccess.model_validate(response.json())
