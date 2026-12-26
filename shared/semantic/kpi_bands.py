"""Threshold-band configuration validation.

Pure rules for a KPI's custom threshold bands, shared by the model service
(authoring, revert, evaluation) and the model snapshot preflight so that no
write boundary admits a configuration the others refuse.
"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation

from shared.semantic.pg_numeric import NumericError, numeric_checked


class BandValidationError(ValueError):
    """Raised when a band configuration is invalid."""


# A target-derived boundary can gain one carry digit and four decimal places.
BAND_CARRY_DIGITS = 1
BAND_OFFSET_SCALE = 4


def check_comparison_number(number: Decimal) -> None:
    numeric_checked(number, extra_integer_digits=BAND_CARRY_DIGITS, extra_scale_digits=BAND_OFFSET_SCALE)


def parse_band_boundary(value: object) -> Decimal | None:
    if value is None:
        return None
    try:
        number = Decimal(str(value))
    except InvalidOperation as exc:
        raise BandValidationError("boundaries must be finite numbers.") from exc
    if not number.is_finite():
        raise BandValidationError("boundaries must be finite numbers.")
    try:
        check_comparison_number(number)
    except NumericError as exc:
        raise BandValidationError("boundaries are outside the supported numeric range.") from exc
    # Zero can carry an arbitrary exponent even within the numeric range.
    return number if number else Decimal(0)


def parse_band_status(band: dict) -> int | None:
    """The status the band declares, or None when it declares none."""
    status = band.get("status")
    if status is None:
        return None
    if type(status) is not int or status not in (-1, 0, 1):
        raise BandValidationError("status must be -1, 0 or 1.")
    return status


def validate_bands(bands: object) -> list[str]:
    """Validate a band configuration and return a list of error messages.

    Rules:
    - An empty list selects the default bands. Custom configurations have 2-5 bands.
    - Boundaries must be monotonically increasing.
    - The first and last bounds may be finite or open (None).
    - Bands must not overlap or leave gaps.
    - Every band must have a label and a color.
    - A band may declare a status of -1, 0 or 1. Without one it reports only
      its label and colour.
    - Finite boundaries must fit the supported comparison range.

    Returns an empty list if valid.
    """
    if not isinstance(bands, list) or any(not isinstance(band, dict) for band in bands):
        return ["Bands must be a list of band objects."]
    if not bands:
        return []

    errors: list[str] = []
    if len(bands) < 2:
        errors.append("Minimum 2 bands required.")
    if len(bands) > 5:
        errors.append("Maximum 5 bands allowed.")

    # Note: first min and last max may be explicit values (absolute_value mode)
    # or null (ratio/percentage modes). Both are valid.

    # Check labels and colors
    for i, band in enumerate(bands):
        if not band.get("label"):
            errors.append(f"Band {i} is missing a label.")
        if not band.get("color"):
            errors.append(f"Band {i} is missing a color.")
        try:
            parse_band_status(band)
        except BandValidationError as exc:
            errors.append(f"Band {i} {exc}")

    # Check monotonically increasing boundaries and continuity
    bounds: list[tuple[Decimal | None, Decimal | None] | None] = []
    for i, band in enumerate(bands):
        try:
            bounds.append((parse_band_boundary(band.get("min")), parse_band_boundary(band.get("max"))))
        except BandValidationError as exc:
            errors.append(f"Band {i} {exc}")
            bounds.append(None)

    overlapping = set(overlapping_band_indexes(bounds))
    for i, bound in enumerate(bounds):
        if bound is None:
            continue
        band_min, band_max = bound
        previous = bounds[i - 1] if i > 0 else None
        if i in overlapping:
            errors.append(
                f"Band {i} overlaps band {i - 1}. Only the first band may start "
                "without a minimum and only the last band may end without a maximum."
            )
        elif previous is not None and band_min != previous[1]:
            errors.append(
                f"Band {i} min ({band_min}) does not match "
                f"band {i - 1} max ({previous[1]}). "
                "Bands must be contiguous."
            )

        # Check that min < max within the band
        if band_min is not None and band_max is not None:
            if band_min >= band_max:
                errors.append(
                    f"Band {i} min ({band_min}) must be less than "
                    f"max ({band_max})."
                )

    return errors


def overlapping_band_indexes(
    bounds: list[tuple[Decimal | int | float | None, Decimal | int | float | None] | None],
) -> list[int]:
    """Indexes of bands whose range overlaps the band before them.

    Bands run from the lowest to the highest score and the first match wins,
    so an open (None) boundary between two bands, or a band starting below
    its predecessor's end, lets two bands claim the same score.
    """
    overlapping = []
    for i in range(1, len(bounds)):
        lower, upper = bounds[i - 1], bounds[i]
        if lower is None or upper is None:
            continue
        if upper[0] is None or lower[1] is None or Decimal(str(upper[0])) < Decimal(str(lower[1])):
            overlapping.append(i)
    return overlapping
