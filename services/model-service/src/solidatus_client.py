"""Solidatus client with an explicit disposable test-double transport.

The real Solidatus API contract is tenant-specific and not yet available.
Ordinary URLs retain simulated validation and refuse writes; explicit
test-double URLs use HTTP in enabled test deployments.

Real vendor API acceptance still requires a tenant contract.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from .governance_test_double import DoubleTransport


@dataclass
class SolidatusConnectionStatus:
    # Tri-state: True = verified live, False = verified failed,
    # None = not contacted (simulated) for ordinary vendor URLs.
    ok: bool | None
    base_url: str
    simulated: bool = False
    workspace_found: bool | None = None
    model_ref_found: bool | None = None
    warnings: list[str] = field(default_factory=list)


@dataclass
class SolidatusUpsertResult:
    created: int = 0
    updated: int = 0
    skipped: int = 0
    object_mappings: dict[str, str] = field(default_factory=dict)


class SolidatusPushNotImplementedError(NotImplementedError):
    """Raised when non-dry-run Solidatus push is attempted without a real client."""


class SolidatusClient:
    """Test-double HTTP client with a refusal for unverified vendor writes."""

    def __init__(
        self,
        base_url: str,
        token: str,
        timeout_seconds: int = 30,
        *,
        workspace_id: str = "",
        model_ref: str = "",
    ):
        # Bug-7718: accept connection config for validate contract.
        self._base_url = base_url
        self._token = token
        self._timeout = timeout_seconds
        self._workspace_id = workspace_id
        self._model_ref = model_ref
        self._double = DoubleTransport.for_connection(base_url, "solidatus", timeout_seconds, model_ref)

    async def validate_connection(self) -> SolidatusConnectionStatus:
        if self._double:
            ok = await self._double.health()
            return SolidatusConnectionStatus(ok=ok, base_url=self._base_url, workspace_found=ok, model_ref_found=ok,
                                             warnings=[] if ok else ["Solidatus test double is unavailable or returned an invalid identity."])
        # No real HTTP client yet: do not assert a pass we cannot prove.
        # ok=None + simulated=True tells the caller the connector was never
        # contacted, so a wrong URL / expired token cannot read as success.
        return SolidatusConnectionStatus(
            ok=None,
            base_url=self._base_url,
            simulated=True,
            workspace_found=None,
            model_ref_found=None,
            warnings=[
                "Validation simulated — the Solidatus connector is not yet "
                "contacted. Configuration was saved but has not been verified "
                "against a live Solidatus instance.",
            ],
        )

    async def upsert_nodes(
        self, nodes: list, workspace_id: str = ""
    ) -> SolidatusUpsertResult:
        """Upsert nodes into Solidatus.

        In production this would POST to the Solidatus model import endpoint.
        """
        if self._double:
            return SolidatusUpsertResult(**await self._double.post("import", "nodes", items=nodes))
        raise SolidatusPushNotImplementedError(
            "Solidatus non-dry-run sync is not implemented for this deployment; "
            "configure a real Solidatus client before running push mode."
        )

    async def upsert_edges(
        self, edges: list, workspace_id: str = ""
    ) -> SolidatusUpsertResult:
        """Upsert edges into Solidatus."""
        if self._double:
            return SolidatusUpsertResult(**await self._double.post("import", "edges", items=edges))
        raise SolidatusPushNotImplementedError(
            "Solidatus non-dry-run sync is not implemented for this deployment; "
            "configure a real Solidatus client before running push mode."
        )

    async def deprecate_nodes(self, external_ids: list[str]) -> int:
        """Deprecate nodes in the explicit test double only."""
        if self._double:
            return (await self._double.post("deprecate", "nodes", external_ids=external_ids))["deprecated"]
        raise SolidatusPushNotImplementedError(
            "Remote Solidatus deprecation is not implemented for this deployment."
        )

    async def deprecate_edges(self, external_ids: list[str]) -> int:
        """Deprecate edges in the explicit test double only."""
        if self._double:
            return (await self._double.post("deprecate", "edges", external_ids=external_ids))["deprecated"]
        raise SolidatusPushNotImplementedError(
            "Remote Solidatus deprecation is not implemented for this deployment."
        )
