"""Common ordering for physical-artifact retirement completion."""
from __future__ import annotations

from collections.abc import Awaitable, Callable


DeletePhysicalArtifact = Callable[[], Awaitable[bool | None]]
RetirementSuccess = Callable[[], Awaitable[None]]
RetirementFailure = Callable[[Exception | None], Awaitable[None]]


async def complete_physical_retirement(
    delete: DeletePhysicalArtifact,
    *,
    on_success: RetirementSuccess | None = None,
    on_failure: RetirementFailure | None = None,
) -> bool:
    """Complete an already-claimed retirement after physical deletion.

    A deletion returning ``False`` is an explicit failure; a ``None`` result is
    the normal return from deletion functions that signal success by completing
    without a value. Failure bookkeeping runs for both failure forms. A
    deletion exception is re-raised after its failure callback, while callback
    exceptions are allowed to surface unchanged.
    """
    try:
        deleted = await delete()
    except Exception as exc:
        if on_failure is not None:
            await on_failure(exc)
        raise

    if deleted is False:
        if on_failure is not None:
            await on_failure(None)
        return False

    if on_success is not None:
        await on_success()
    return True


__all__ = ["complete_physical_retirement"]
