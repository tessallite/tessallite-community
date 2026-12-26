"""Authenticated calls to the gateway using the deployment's TLS settings."""
import ssl

import httpx

from shared.config.settings import get_settings


async def gateway_post(path: str, bearer: str, payload: dict) -> httpx.Response:
    settings = get_settings()
    base = settings.SAVED_DAX_GATEWAY_URL or (
        settings.GATEWAY_XMLA_PUBLIC_URL if settings.GATEWAY_XMLA_TLS_ENABLED else "http://gateway:8080"
    )
    ca = settings.SAVED_DAX_GATEWAY_CA_FILE
    verify = ssl.create_default_context(cafile=ca) if ca else True
    async with httpx.AsyncClient(timeout=30, verify=verify) as client:
        return await client.post(
            f"{base.rstrip('/')}/api/v1/{path}",
            headers={"Authorization": f"Bearer {bearer}"},
            json=payload,
        )
