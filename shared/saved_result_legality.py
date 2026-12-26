"""P4.1 — one legality surface for saved-result freshness and identity.

Authority: ``work/tessallite-2-0-migration-plan.md`` P4.1 / ``work/action-plan.md``.

Fingerprint and grain discover candidates; this module decides whether a
candidate is legal to *use* under the request's freshness mode and basic
identity/scope/physical-identity facts. It does not invent a second matcher or
planner.

Freshness modes
---------------
* ``CURRENT`` — default when the request omits freshness. A valid generation
  with a successful refresh can serve. Schedule compliance is reported separately.
* ``MAX_AGE`` — require an explicit positive ``max_age_seconds``. Legal when the
  artifact's ``last_refreshed_at`` is within that window (and still servable /
  not stale). No invented default age.
* ``AS_OF`` — only when the caller supplies proof that the artifact generation
  covers the requested instant (``proven_as_of_watermark`` equals ``as_of``).
  ``last_refreshed_at`` alone is never historical proof.

Identity checks reuse ``artifact_built_for_current`` for deployed version/epoch
equality rather than restating that rule.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Optional


class FreshnessMode(str, Enum):
    CURRENT = "CURRENT"
    MAX_AGE = "MAX_AGE"
    AS_OF = "AS_OF"


class LegalityReason:
    """Stable refusal vocabulary for saved-result legality."""

    FRESHNESS = "freshness"
    STALE = "stale"
    MAX_AGE_EXCEEDED = "max_age_exceeded"
    MAX_AGE_UNSPECIFIED = "max_age_unspecified"
    AS_OF_UNPROVEN = "as_of_unproven"
    AS_OF_UNSPECIFIED = "as_of_unspecified"
    VERSION_MISMATCH = "version_mismatch"
    PERSONA_SCOPE = "persona_scope"
    PHYSICAL_IDENTITY_MISSING = "physical_identity_missing"
    PHYSICAL_SCHEMA_MISMATCH = "physical_schema_mismatch"
    PHYSICAL_SCHEMA_UNPROVEN = "physical_schema_unproven"


@dataclass(frozen=True)
class RequestedFreshness:
    mode: FreshnessMode = FreshnessMode.CURRENT
    max_age_seconds: Optional[int] = None
    as_of: Optional[datetime] = None


@dataclass(frozen=True)
class SavedResultLegalityVerdict:
    ok: bool
    reason: Optional[str] = None

    @classmethod
    def allow(cls) -> "SavedResultLegalityVerdict":
        return cls(ok=True, reason=None)

    @classmethod
    def refuse(cls, reason: str) -> "SavedResultLegalityVerdict":
        return cls(ok=False, reason=reason)


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def normalize_as_of_watermark(value: datetime | str | None) -> Optional[str]:
    """Public comparable form of an AS_OF watermark (ISO UTC or opaque token)."""
    return _normalize_watermark(value)


def _normalize_watermark(value: datetime | str | None) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, datetime):
        return _as_utc(value).isoformat()
    text = str(value).strip()
    if not text:
        return None
    # Accept ISO datetimes as comparable watermarks.
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        return _as_utc(parsed).isoformat()
    except ValueError:
        return text


def default_requested_freshness() -> RequestedFreshness:
    return RequestedFreshness(mode=FreshnessMode.CURRENT)


def parse_requested_freshness(raw: Any) -> RequestedFreshness:
    """Parse a request payload into RequestedFreshness.

    ``None`` / omitted -> CURRENT. Invalid shapes raise ``ValueError`` so the
    HTTP boundary can map to 422 without inventing defaults.
    """
    if raw is None:
        return default_requested_freshness()
    if isinstance(raw, RequestedFreshness):
        return raw
    if not isinstance(raw, dict):
        raise ValueError("requested_freshness must be an object")

    mode_raw = raw.get("mode", FreshnessMode.CURRENT.value)
    if mode_raw is None or str(mode_raw).strip() == "":
        mode_raw = FreshnessMode.CURRENT.value
    try:
        mode = FreshnessMode(str(mode_raw).strip().upper())
    except ValueError as exc:
        raise ValueError(
            "requested_freshness.mode must be one of "
            f"{[m.value for m in FreshnessMode]}"
        ) from exc

    max_age = raw.get("max_age_seconds")
    if max_age is not None:
        try:
            max_age = int(max_age)
        except (TypeError, ValueError) as exc:
            raise ValueError(
                "requested_freshness.max_age_seconds must be an integer"
            ) from exc

    as_of_raw = raw.get("as_of")
    as_of: Optional[datetime] = None
    if as_of_raw is not None and str(as_of_raw).strip() != "":
        if isinstance(as_of_raw, datetime):
            as_of = _as_utc(as_of_raw)
        else:
            try:
                as_of = _as_utc(
                    datetime.fromisoformat(str(as_of_raw).replace("Z", "+00:00"))
                )
            except ValueError as exc:
                raise ValueError(
                    "requested_freshness.as_of must be an ISO-8601 datetime"
                ) from exc

    if mode is FreshnessMode.MAX_AGE and (max_age is None or max_age <= 0):
        raise ValueError(
            "requested_freshness.MAX_AGE requires a positive max_age_seconds"
        )
    if mode is FreshnessMode.AS_OF and as_of is None:
        raise ValueError("requested_freshness.AS_OF requires as_of")

    return RequestedFreshness(mode=mode, max_age_seconds=max_age, as_of=as_of)


def evaluate_requested_freshness(
    *,
    requested: RequestedFreshness | None,
    last_refreshed_at: datetime | None,
    now: datetime,
    is_stale: bool = False,
    status_servable: bool = True,
    proven_as_of_watermark: datetime | str | None = None,
) -> SavedResultLegalityVerdict:
    """Decide whether artifact freshness satisfies the request mode."""
    req = requested or default_requested_freshness()
    now_utc = _as_utc(now)

    if not status_servable or last_refreshed_at is None:
        return SavedResultLegalityVerdict.refuse(LegalityReason.FRESHNESS)
    if is_stale:
        return SavedResultLegalityVerdict.refuse(LegalityReason.STALE)

    last = _as_utc(last_refreshed_at)

    if req.mode is FreshnessMode.CURRENT:
        return SavedResultLegalityVerdict.allow()

    if req.mode is FreshnessMode.MAX_AGE:
        if req.max_age_seconds is None or req.max_age_seconds <= 0:
            return SavedResultLegalityVerdict.refuse(
                LegalityReason.MAX_AGE_UNSPECIFIED
            )
        age = (now_utc - last).total_seconds()
        if age > float(req.max_age_seconds):
            return SavedResultLegalityVerdict.refuse(LegalityReason.MAX_AGE_EXCEEDED)
        return SavedResultLegalityVerdict.allow()

    # AS_OF — only with explicit proof that equals the requested instant.
    if req.as_of is None:
        return SavedResultLegalityVerdict.refuse(LegalityReason.AS_OF_UNSPECIFIED)
    wanted = _normalize_watermark(req.as_of)
    proven = _normalize_watermark(proven_as_of_watermark)
    if proven is None or proven != wanted:
        return SavedResultLegalityVerdict.refuse(LegalityReason.AS_OF_UNPROVEN)
    return SavedResultLegalityVerdict.allow()


def evaluate_live_source_freshness(
    requested: RequestedFreshness | None,
    *,
    now: datetime | None = None,
) -> SavedResultLegalityVerdict:
    """Revival plan Lane 7: the source is judged by the same rule as every saved
    result. Its data is live (age zero, no stored watermark): CURRENT and MAX_AGE
    are met; AS_OF is not provable from a live read (Bug-10038) and is refused."""
    when = now or datetime.now(timezone.utc)
    return evaluate_requested_freshness(
        requested=requested, last_refreshed_at=when, now=when,
    )


def evaluate_identity_legality(
    *,
    deployed_version_id: Any = None,
    deploy_epoch: Any = None,
    built_for_version_id: Any = None,
    built_for_epoch: Any = None,
    request_persona_id: Any = None,
    artifact_persona_id: Any = None,
    physical_table_name: Any = None,
    target_id: Any = None,
) -> SavedResultLegalityVerdict:
    """Pure identity / scope / physical-identity legality for a candidate.

    Deployed-version equality uses ``artifact_built_for_current``. The
    admitted generation is bound by ``routing/artifact_generation_guard``.
    """
    from shared.artifact_version_gate import artifact_built_for_current

    if artifact_persona_id is not None and str(artifact_persona_id) != str(
        request_persona_id or ""
    ):
        return SavedResultLegalityVerdict.refuse(LegalityReason.PERSONA_SCOPE)

    if deployed_version_id is not None and not artifact_built_for_current(
        built_for_version_id,
        built_for_epoch,
        deployed_version_id,
        deploy_epoch,
    ):
        return SavedResultLegalityVerdict.refuse(LegalityReason.VERSION_MISMATCH)

    table = None if physical_table_name is None else str(physical_table_name).strip()
    if not table:
        return SavedResultLegalityVerdict.refuse(
            LegalityReason.PHYSICAL_IDENTITY_MISSING
        )
    # target_id may be absent on same-DB deployments; refuse only a present
    # but empty one.
    if target_id is not None and str(target_id).strip() == "":
        return SavedResultLegalityVerdict.refuse(
            LegalityReason.PHYSICAL_IDENTITY_MISSING
        )

    return SavedResultLegalityVerdict.allow()


def evaluate_physical_schema_legality(
    *,
    physical_table_name: Any,
    expected_columns: set[str] | frozenset[str] | None = None,
    actual_columns: set[str] | frozenset[str] | None = None,
) -> SavedResultLegalityVerdict:
    """Pre-select physical table/schema legality.

    Existence of the relation itself is still confirmed by the existing
    missing-relation fallback at scan time; this gate fails closed when the
    candidate has no physical name, or when the caller has an expected column
    set and either cannot prove the live schema or the live schema is missing
    required columns. Planning then treats the candidate as a missed saved
    result.
    """
    table = None if physical_table_name is None else str(physical_table_name).strip()
    if not table:
        return SavedResultLegalityVerdict.refuse(
            LegalityReason.PHYSICAL_IDENTITY_MISSING
        )
    if expected_columns is None:
        return SavedResultLegalityVerdict.allow()
    expected = {str(c).strip() for c in expected_columns if str(c).strip()}
    if not expected:
        return SavedResultLegalityVerdict.allow()
    if actual_columns is None:
        return SavedResultLegalityVerdict.refuse(
            LegalityReason.PHYSICAL_SCHEMA_UNPROVEN
        )
    actual = {str(c).strip() for c in actual_columns if str(c).strip()}
    missing = expected - actual
    if missing:
        return SavedResultLegalityVerdict.refuse(
            LegalityReason.PHYSICAL_SCHEMA_MISMATCH
        )
    return SavedResultLegalityVerdict.allow()

