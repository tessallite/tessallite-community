"""Collibra client with an explicit disposable test-double transport.

The real Collibra API contract is tenant-specific (operating model,
asset types, relation types vary by installation). Ordinary URLs retain
simulated validation and refuse writes; approved test-double URLs use HTTP
in enabled test deployments.

Real vendor API acceptance still requires a tenant contract.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from .governance_test_double import DoubleTransport


@dataclass
class CollibraConnectionStatus:
    # Tri-state: True = verified live, False = verified failed,
    # None = not contacted (simulated) for ordinary vendor URLs.
    ok: bool | None
    base_url: str
    simulated: bool = False
    community_found: bool | None = None
    domain_found: bool | None = None
    missing_asset_types: list[str] = field(default_factory=list)
    missing_relation_types: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


@dataclass
class CollibraUpsertResult:
    created: int = 0
    updated: int = 0
    skipped: int = 0
    object_mappings: dict[str, str] = field(default_factory=dict)


class CollibraPushNotImplementedError(NotImplementedError):
    """Raised when non-dry-run Collibra push is attempted without a real client."""


class CollibraClient:
    """Test-double HTTP client with a refusal for unverified vendor writes."""

    def __init__(
        self,
        base_url: str,
        token: str,
        timeout_seconds: int = 30,
        *,
        community_id: str = "",
        domain_id: str = "",
        asset_type_mapping: dict[str, str] | None = None,
        relation_type_mapping: dict[str, str] | None = None,
        responsibility_mapping: dict[str, str] | None = None,
    ):
        # Bug-7718: accept connection config for validate contract.
        self._base_url = base_url
        self._token = token
        self._timeout = timeout_seconds
        self._community_id = community_id
        self._domain_id = domain_id
        self._asset_type_mapping = asset_type_mapping or {}
        self._relation_type_mapping = relation_type_mapping or {}
        self._responsibility_mapping = responsibility_mapping or {}
        self._double = DoubleTransport.for_connection(base_url, "collibra", timeout_seconds, domain_id)

    async def validate_connection(self) -> CollibraConnectionStatus:
        if self._double:
            ok = await self._double.health()
            return CollibraConnectionStatus(ok=ok, base_url=self._base_url, community_found=ok, domain_found=ok,
                                            warnings=[] if ok else ["Collibra test double is unavailable or returned an invalid identity."])
        # No real HTTP client yet: do not assert a pass we cannot prove.
        # ok=None + simulated=True tells the caller the connector was never
        # contacted, so a wrong URL / expired token cannot read as success.
        return CollibraConnectionStatus(
            ok=None,
            base_url=self._base_url,
            simulated=True,
            community_found=None,
            domain_found=None,
            missing_asset_types=[],
            missing_relation_types=[],
            warnings=[
                "Validation simulated — the Collibra connector is not yet "
                "contacted. Configuration was saved but has not been verified "
                "against a live Collibra instance.",
            ],
        )

    async def upsert_assets(
        self, assets: list, domain_id: str = ""
    ) -> CollibraUpsertResult:
        """Upsert assets into Collibra."""
        if self._double:
            result = await self._double.post("import", "assets", items=assets)
            return CollibraUpsertResult(**result)
        raise CollibraPushNotImplementedError(
            "Collibra non-dry-run sync is not implemented for this deployment; "
            "configure a real Collibra client before running push mode."
        )

    async def upsert_relations(
        self, relations: list
    ) -> CollibraUpsertResult:
        """Upsert relations into Collibra."""
        if self._double:
            result = await self._double.post("import", "relations", items=relations)
            return CollibraUpsertResult(**result)
        raise CollibraPushNotImplementedError(
            "Collibra non-dry-run sync is not implemented for this deployment; "
            "configure a real Collibra client before running push mode."
        )

    async def upsert_responsibilities(
        self, responsibilities: list
    ) -> CollibraUpsertResult:
        """Upsert responsibilities into Collibra."""
        if self._double:
            result = await self._double.post("import", "responsibilities", items=responsibilities)
            return CollibraUpsertResult(**result)
        raise CollibraPushNotImplementedError(
            "Collibra non-dry-run sync is not implemented for this deployment; "
            "configure a real Collibra client before running push mode."
        )

    async def deprecate_assets(self, external_ids: list[str]) -> int:
        """Deprecate assets in the explicit test double only."""
        if self._double:
            return (await self._double.post("deprecate", "assets", external_ids=external_ids))["deprecated"]
        raise CollibraPushNotImplementedError(
            "Remote Collibra deprecation is not implemented for this deployment."
        )

    async def deprecate_relations(self, external_ids: list[str]) -> int:
        """Deprecate relations in the explicit test double only."""
        if self._double:
            return (await self._double.post("deprecate", "relations", external_ids=external_ids))["deprecated"]
        raise CollibraPushNotImplementedError(
            "Remote Collibra deprecation is not implemented for this deployment."
        )

    async def deprecate_responsibilities(self, external_ids: list[str]) -> int:
        """Deprecate responsibilities in the explicit test double only."""
        if self._double:
            result = await self._double.post("deprecate", "responsibilities", external_ids=external_ids)
            return result["deprecated"]
        raise CollibraPushNotImplementedError(
            "Remote Collibra deprecation is not implemented for this deployment."
        )
