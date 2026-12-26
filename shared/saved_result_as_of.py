"""P4.1 — proven AS_OF watermark producers for saved-result artifacts.

Authority: ``work/tessallite-2-0-migration-plan.md`` P4.1.

``AS_OF`` is legal only when an artifact carries explicit coverage proof that
equals the requested instant. ``last_refreshed_at`` alone is never proof.

Producers stamp ``proven_as_of_watermark`` only when the caller supplies a
connector/source watermark (or other explicit coverage evidence). A successful
refresh without proof clears any prior stamp so stale proof cannot outlive the
generation that earned it.
"""
from __future__ import annotations

from datetime import datetime
from typing import Any, Optional

from shared.saved_result_legality import normalize_as_of_watermark


def normalize_proven_as_of_watermark(
    value: datetime | str | None,
) -> Optional[str]:
    """Canonical comparable watermark string, or None when unproven."""
    return normalize_as_of_watermark(value)


def read_proven_as_of_watermark(artifact: Any) -> Optional[str]:
    """Read stamped proof from an aggregate / pocket / named-query / evidence row.

    Prefers ``proven_as_of_watermark``; falls back to ``source_data_version`` for
    derived-relationship evidence rows that already store connector versions.
    """
    if artifact is None:
        return None
    for attr in ("proven_as_of_watermark", "source_data_version"):
        if hasattr(artifact, attr):
            normalized = normalize_proven_as_of_watermark(getattr(artifact, attr))
            if normalized is not None:
                return normalized
    return None


def apply_proven_as_of_watermark(
    artifact: Any,
    watermark: datetime | str | None,
    *,
    clear_when_unproven: bool = True,
) -> Optional[str]:
    """Stamp or clear proven AS_OF coverage on a live artifact row.

    Returns the stamped value (or None when cleared / unproven). Never invents a
    watermark from ``last_refreshed_at`` / refresh-run id.
    """
    if artifact is None:
        raise TypeError("artifact is required")
    proven = normalize_proven_as_of_watermark(watermark)
    if proven is None and not clear_when_unproven:
        return read_proven_as_of_watermark(artifact)
    if hasattr(artifact, "proven_as_of_watermark"):
        artifact.proven_as_of_watermark = proven
    elif hasattr(artifact, "source_data_version"):
        # Evidence / legacy rows that only expose source_data_version.
        artifact.source_data_version = proven
    else:
        raise AttributeError(
            "artifact has neither proven_as_of_watermark nor source_data_version"
        )
    return proven


__all__ = [
    "apply_proven_as_of_watermark",
    "normalize_proven_as_of_watermark",
    "read_proven_as_of_watermark",
]
