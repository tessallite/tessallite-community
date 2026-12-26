"""Transport for explicitly marked, disposable governance API doubles only."""

import os
from dataclasses import asdict
from urllib.parse import urlsplit

import httpx


def is_double_url(base_url: str) -> bool:
    """Identify requests for the reserved test-double routes."""
    try:
        return urlsplit(base_url).path.startswith("/__double/")
    except ValueError:
        return False


def approved_double_url(base_url: str, vendor: str) -> str | None:
    """Return the deployment-owned URL if it matches this connection exactly."""
    if os.environ.get("GOVERNANCE_TEST_DOUBLES_ENABLED") != "1":
        return None
    approved = os.environ.get(f"GOVERNANCE_TEST_{vendor.upper()}_URL", "").rstrip("/")
    if not approved or base_url.rstrip("/") != approved:
        return None
    try:
        parsed = urlsplit(approved)
        if (
            parsed.scheme in {"http", "https"}
            and parsed.hostname
            and parsed.username is None
            and (parsed.port is None or parsed.port > 0)
            and parsed.path == f"/__double/{vendor}"
            and "?" not in approved
            and "#" not in approved
            and not any(char.isspace() for char in approved)
        ):
            return approved
    except ValueError:
        pass
    return None


class DoubleTransport:
    @classmethod
    def for_connection(cls, base_url: str, vendor: str, timeout: int, scope: str) -> "DoubleTransport | None":
        approved = approved_double_url(base_url, vendor)
        return cls(approved, vendor, timeout, scope) if approved is not None else None

    def __init__(self, base_url: str, vendor: str, timeout: int, scope: str):
        self.base_url = base_url
        self.vendor = vendor
        self.timeout = timeout
        self.scope = scope

    async def health(self) -> bool:
        try:
            async with httpx.AsyncClient(timeout=self.timeout, trust_env=False, follow_redirects=False) as client:
                response = await client.get(self.base_url + "/health")
                response.raise_for_status()
                body = response.json()
            return body.get("kind") == "test-double" and body.get("vendor") == self.vendor and body.get("status") == "ok"
        except (httpx.HTTPError, ValueError, AttributeError):
            return False

    async def post(self, operation: str, bucket: str, *, items: list | None = None, external_ids: list[str] | None = None) -> dict:
        payload = {"scope": self.scope, "bucket": bucket}
        if items is not None:
            payload["items"] = [asdict(item) for item in items]
        if external_ids is not None:
            payload["external_ids"] = external_ids
        async with httpx.AsyncClient(timeout=self.timeout, trust_env=False, follow_redirects=False) as client:
            response = await client.post(self.base_url + "/" + operation, json=payload)
            response.raise_for_status()
            return response.json()
