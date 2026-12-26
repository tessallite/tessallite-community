"""KPI threshold evaluation (RAG status).

Implements Section 6 of the KPI requirements specification:
- 3 direction modes (higher_is_better, lower_is_better, closer_is_better)
- 6 evaluation types (percentage_of_target, absolute_value, absolute_variance,
  percentage_variance, z_score, percentile_rank)
- Band matching with [min, max) interval convention
- Band presets (Standard 3/4-band, Tight tolerance, Centred)
- Colour-blind-safe palette variants (blue/orange)
- Band validation (2-5 bands, monotonically increasing boundaries)

All ratio computations normalise so that higher ratio = better performance,
regardless of direction. A band reports the label, colour and status its author
gave it. A status is never derived from a colour, a label or a position.
"""
from __future__ import annotations

import math
from bisect import bisect_right
from dataclasses import asdict, dataclass, replace
from decimal import Decimal, localcontext
from fractions import Fraction
from typing import Literal, Optional

from shared.semantic.kpi_rowset import calculate_kpi_decimal
from shared.semantic.kpi_bands import (
    BAND_CARRY_DIGITS,
    BAND_OFFSET_SCALE,
    BandValidationError,
    check_comparison_number,
    overlapping_band_indexes,
    parse_band_boundary,
    parse_band_status,
    validate_bands,  # noqa: F401 - the model service's band validation entry point
)
from shared.semantic.pg_numeric import NumericError, numeric_checked


# ---------------------------------------------------------------------------
# Data structures
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Band:
    """A single threshold band."""
    label: str
    color: str
    min: Optional[Decimal | int | float]  # inclusive lower bound; None = -infinity
    max: Optional[Decimal | int | float]  # exclusive upper bound; None = +infinity
    status: Optional[int]  # 1=good, 0=warning, -1=bad, None=the band declares none


@dataclass(frozen=True)
class PlotBand(Band):
    """A chart interval and its original, exact boundary readings."""
    min_text: str | None
    max_text: str | None


def serialize_bands(bands: list[Band] | list[PlotBand] | None) -> list[dict] | None:
    return [asdict(band) for band in bands] if bands else None


@dataclass(frozen=True)
class ThresholdResult:
    """Result of threshold evaluation."""
    status: Optional[int]       # 1=good, 0=warning, -1=bad, None=no data or a band without a status
    status_label: Optional[str]
    status_color: Optional[str]
    ratio: Optional[Decimal | float]      # band-consistent plotting coordinate
    band_index: Optional[int]   # index into bands list; None if no match
    # Plotting coordinates for the bands used for exact classification.
    bands_used: Optional[list[PlotBand]] = None
    scale_exponent: int | None = None
    score_text: str | None = None
    saturation: Literal["below", "above"] | None = None


NO_DATA_RESULT = ThresholdResult(
    status=None,
    status_label="No Data",
    status_color="#9E9E9E",  # gray
    ratio=None,
    band_index=None,
)


# ---------------------------------------------------------------------------
# Direction-specific ratio computation
# ---------------------------------------------------------------------------

def _compute_ratio(
    value: Decimal | int | float,
    target: Decimal | int | float,
    direction: str,
    evaluation_type: str,
) -> Optional[Decimal | Fraction]:
    """Compute the ratio/variance value for band matching.

    Returns None if the computation is undefined (e.g., division by zero).
    """
    value, target = Decimal(str(value)), Decimal(str(target))
    if evaluation_type in ("absolute_variance", "percentage_variance"):
        variance = calculate_kpi_decimal("sub", value, target)
        if direction == "lower_is_better":
            variance = variance.copy_negate()
        elif direction == "closer_is_better":
            variance = variance.copy_abs()
        if evaluation_type == "percentage_variance":
            return Fraction(variance) / Fraction(target.copy_abs()) if target else None
        return variance

    # percentage_of_target is the default
    if direction == "lower_is_better":
        return lower_is_better_ratio(value, target)

    if direction == "closer_is_better":
        if target == 0:
            return None
        deviation = calculate_kpi_decimal("sub", value, target).copy_abs()
        return 1 - Fraction(deviation) / Fraction(target.copy_abs())

    if target == 0:
        return None
    if target < 0:
        return higher_is_better_negative_target_ratio(value, target)
    return Fraction(value) / Fraction(target)


# The score of a lower-is-better value at or below zero against a target at or
# above zero: the best possible outcome (zero errors, a credit against a cost).
# It is finite so it passes the finiteness guard, and it caps every other
# score for that target so a better value never scores lower.
_LOWER_IS_BETTER_BEST = Decimal("1e6")


def lower_is_better_ratio(value: Decimal, target: Decimal) -> Decimal | Fraction:
    """Score a lower-is-better value so the score never rises as the value rises.

    A negative target scores ``value / target`` for every value: a deeper
    negative beats the target and any positive value scores below zero. A zero
    or positive target scores ``target / value`` for a positive value, capped at
    the score of a value at or below zero. Zero against a zero target is on
    target.
    """
    if target < 0:
        return Fraction(value) / Fraction(target)
    if value == 0 and target == 0:
        return Decimal(1)
    ratio = Fraction(target) / Fraction(value) if value > 0 else None
    if ratio is None or ratio >= Fraction(_LOWER_IS_BETTER_BEST):
        return _LOWER_IS_BETTER_BEST
    return ratio


def higher_is_better_negative_target_ratio(value: Decimal, target: Decimal) -> Fraction:
    """Add favorable relative variance to 1 so a smaller loss scores higher."""
    return 2 + Fraction(value) / Fraction(target.copy_abs())


def _compute_z_score(
    value: float,
    historical_values: list[float],
) -> Optional[float]:
    """Compute z-score from historical values.

    z = (value - mean) / stddev
    Returns None if insufficient data or zero standard deviation.
    """
    if len(historical_values) < 2:
        return None
    mean = sum(historical_values) / len(historical_values)
    variance = sum((x - mean) ** 2 for x in historical_values) / len(historical_values)
    stddev = math.sqrt(variance)
    if stddev == 0:
        return None
    return (value - mean) / stddev


def _compute_percentile_rank(
    value: float,
    peer_values: list[float],
) -> Optional[float]:
    """Compute percentile rank within a peer group.

    Returns a value from 0 to 100. Higher = better rank.
    Returns None if peer group is empty.
    """
    if not peer_values:
        return None
    count = len(peer_values)
    rank = sum(1 for v in peer_values if v <= value)
    return (rank / count) * 100


# ---------------------------------------------------------------------------
# Band matching
# ---------------------------------------------------------------------------

def _matching_boundary(
    ratio: Decimal | Fraction | float, edge: Decimal | int | float | str,
) -> Decimal | int | float:
    if isinstance(ratio, (Decimal, Fraction)) or isinstance(edge, str):
        return Decimal(str(edge))
    return edge


def _match_band(ratio: Decimal | Fraction | float, bands: list[Band]) -> Optional[int]:
    """Match a ratio value to a band using [min, max) convention.

    Returns the index of the matching band, or None if no match.
    """
    for i, band in enumerate(bands):
        lower_ok = band.min is None or ratio >= _matching_boundary(ratio, band.min)
        upper_ok = band.max is None or ratio < _matching_boundary(ratio, band.max)
        if lower_ok and upper_ok:
            return i
    return None


def _presentation_scale(
    ratio: Decimal | Fraction | float, bands: list[Band], band_idx: Optional[int],
) -> tuple[Decimal | float, list[PlotBand], int | None, str, Literal["below", "above"] | None]:
    """Project the exact assessment onto a finite chart scale."""
    edges = sorted({Decimal(str(edge)) for band in bands for edge in (band.min, band.max) if edge is not None})
    # Use the bands' magnitude so padding works at either extreme and an
    # outlying score cannot shrink the bands.
    max_edge = max((edge.copy_abs() for edge in edges), default=Decimal(0))
    exponent = max_edge.adjusted() if max_edge and (
        max_edge < Decimal("1e-6") or max_edge >= Decimal("1e300")
    ) else None
    limit = 10 ** 300

    def bounded(value: Decimal | Fraction | float) -> float:
        return float(max(-limit, min(limit, value)))

    def scaled(value: Decimal | Fraction | float) -> Decimal | Fraction | float:
        if exponent is not None:
            if isinstance(value, Fraction):
                return value / Fraction(Decimal((0, (1,), exponent)))
            parts = Decimal(str(value)).as_tuple()
            value = Decimal((parts.sign, parts.digits, parts.exponent - exponent))
        return value

    positions = [bounded(scaled(edge)) for edge in edges]
    if len(set(positions)) < len(edges):
        # A shared exponent cannot distinguish every set of edges. Give
        # each interval room on the track and interpolate within it.
        positions = [float(index) for index in range(len(edges))]
        exponent = None
        exact = Fraction(Decimal(str(ratio))) if isinstance(ratio, float) else Fraction(ratio)
        index = max(0, min(len(edges) - 2, bisect_right(edges, exact) - 1))
        lower, upper = map(Fraction, edges[index:index + 2])
        coordinate = index + (exact - lower) / (upper - lower)
    else:
        coordinate = scaled(ratio)
    saturation = "below" if coordinate < -limit else "above" if coordinate > limit else None
    position = bounded(coordinate)

    coordinates = dict(zip(edges, positions))
    plotted = []
    for band in bands:
        lower = Decimal(str(band.min)) if band.min is not None else None
        upper = Decimal(str(band.max)) if band.max is not None else None
        plotted.append(PlotBand(
            label=band.label, color=band.color, status=band.status,
            min=coordinates.get(lower), max=coordinates.get(upper),
            min_text=str(lower) if lower is not None else None,
            max_text=str(upper) if upper is not None else None,
        ))

    # A rounded score can land exactly on the wrong side of a boundary.
    # Only move the score in that case. The plotted boundaries stay fixed.
    if band_idx is not None:
        band = plotted[band_idx]
        if band.min is not None and position < band.min:
            position = band.min
        if band.max is not None and position >= band.max:
            position = math.nextafter(band.max, -math.inf)
    else:
        lower, upper = bands[0].min, bands[-1].max
        if lower is not None and ratio < _matching_boundary(ratio, lower):
            edge = coordinates[Decimal(str(lower))]
            position = min(position, math.nextafter(edge, -math.inf))
        elif upper is not None and ratio >= (upper_bound := _matching_boundary(ratio, upper)):
            edge = coordinates[Decimal(str(upper))]
            # The exact maximum is itself unclassified on a half-open scale.
            position = max(position, math.nextafter(edge, math.inf) if ratio > upper_bound else edge)
    presentation_ratio = ratio
    score_text = str(ratio) if not isinstance(ratio, Fraction) else ""
    if isinstance(ratio, Fraction):
        numerator, denominator = Decimal(ratio.numerator), Decimal(ratio.denominator)
        if ratio.denominator == 1:
            presentation_ratio = numerator
        elif abs(ratio) <= limit:
            presentation_ratio = calculate_kpi_decimal("div", numerator, denominator)
        score_text = str(presentation_ratio) if presentation_ratio == ratio and not isinstance(
            presentation_ratio, Fraction
        ) else f"{numerator}/{denominator}"
    if not isinstance(presentation_ratio, Fraction) and exponent is None and position == float(presentation_ratio):
        return presentation_ratio, plotted, exponent, score_text, saturation
    return position, plotted, exponent, score_text, saturation


# ---------------------------------------------------------------------------
# Main evaluation entry point
# ---------------------------------------------------------------------------

def evaluate_threshold(
    value: Optional[Decimal | int | float],
    target: Optional[Decimal | int | float],
    direction: str = "higher_is_better",
    evaluation_type: str = "percentage_of_target",
    bands: Optional[list[dict]] = None,
    historical_values: Optional[list[float]] = None,
    peer_values: Optional[list[float]] = None,
    colorblind: bool = False,
    *,
    target_configured: bool = False,
) -> ThresholdResult:
    """Evaluate a KPI value against threshold bands.

    Parameters
    ----------
    value : float | None
        The current KPI value.
    target : float | None
        The target value (required for most evaluation types).
    direction : str
        One of: higher_is_better, lower_is_better, closer_is_better.
    evaluation_type : str
        One of: percentage_of_target, absolute_value, absolute_variance,
        percentage_variance, z_score, percentile_rank.
    bands : list[dict] | None
        List of band dicts with keys: label, color, min, max and an
        optional status. A matched band without one reports its label and
        colour with a null status.
        If None, a default 3-band preset is used based on direction.
    historical_values : list[float] | None
        Historical values for z_score computation.
    peer_values : list[float] | None
        Peer values for percentile_rank computation.

    Returns
    -------
    ThresholdResult
    """
    # Only statistical modes use double precision; ordinary bands compare the
    # same exact operands returned to numeric consumers.
    if evaluation_type in ("z_score", "percentile_rank"):
        value = float(value) if value is not None else None
        target = float(target) if target is not None else None
    else:
        value = Decimal(str(value)) if value is not None else None
        target = Decimal(str(target)) if target is not None else None

    # NULL handling: value is NULL -> No Data
    if value is None:
        return NO_DATA_RESULT

    if target is None:
        if evaluation_type == "absolute_value":
            # Fixed raw-value bands are independent of the target. Implicit
            # bands only use the targetless preset for targetless definitions.
            if target_configured and not bands:
                return NO_DATA_RESULT
        elif evaluation_type not in ("z_score", "percentile_rank"):
            return NO_DATA_RESULT

    # Handle special float values defensively
    if not (value.is_finite() if isinstance(value, Decimal) else math.isfinite(value)):
        return NO_DATA_RESULT

    if target is not None and not (target.is_finite() if isinstance(target, Decimal) else math.isfinite(target)):
        return NO_DATA_RESULT

    if isinstance(value, Decimal):
        try:
            check_comparison_number(value)
            numeric_checked(target)
        except NumericError:
            return replace(NO_DATA_RESULT, status_label="Threshold inputs are outside the supported numeric range")
        if value.is_zero():
            value = Decimal(0)
        if target is not None and target.is_zero():
            target = Decimal(0)

    if bands is not None and (not isinstance(bands, list) or any(not isinstance(band, dict) for band in bands)):
        return replace(NO_DATA_RESULT, status_label="Invalid threshold band configuration")

    # Use default bands if none provided
    # Bug-7240: when colorblind mode is active, use the colorblind-safe
    # preset so the rendered band colours actually change.
    if not bands:
        bands_list = _get_default_bands(
            direction, evaluation_type, target=target, colorblind=colorblind
        )
    else:
        bands_list = []
        try:
            for band in bands:
                lower, upper = band.get("min"), band.get("max")
                exact_lower, exact_upper = parse_band_boundary(lower), parse_band_boundary(upper)
                bands_list.append(Band(
                    label=band.get("label", ""),
                    color=band.get("color", "#9E9E9E"),
                    status=parse_band_status(band),
                    # Keep the existing double precision comparison in statistical modes.
                    min=lower if isinstance(lower, float) else exact_lower,
                    max=upper if isinstance(upper, float) else exact_upper,
                ))
        except BandValidationError:
            return replace(NO_DATA_RESULT, status_label="Invalid threshold band configuration")
        # Bands saved before overlap was refused would let the first match win.
        if overlapping_band_indexes([(band.min, band.max) for band in bands_list]):
            return replace(NO_DATA_RESULT, status_label="Invalid threshold band configuration")

    # Compute ratio based on evaluation type
    ratio: Optional[Decimal | Fraction | float] = None

    if evaluation_type == "absolute_value":
        ratio = value
    elif evaluation_type == "z_score":
        ratio = _compute_z_score(value, historical_values or [])
        if ratio is not None:
            if direction == "lower_is_better":
                # For lower_is_better, a negative z-score means below mean (good).
                # Negate so that "good" maps to higher ratio matching standard bands.
                ratio = -ratio
            elif direction == "closer_is_better":
                # Bug-7224: for closer_is_better, deviation in EITHER direction
                # is bad.  A far outlier (|z| large) should classify as worst,
                # not best.  Use -abs(z) so that values near the mean (z~0)
                # score highest and far outliers score lowest.
                ratio = -abs(ratio)
    elif evaluation_type == "percentile_rank":
        ratio = _compute_percentile_rank(value, peer_values or [])
        if ratio is not None:
            if direction == "lower_is_better":
                # F-017-03: _compute_percentile_rank always treats a high value as a
                # high (good) rank. For lower_is_better (e.g. a cost KPI ranked against
                # peers) a low value is good, so invert the percentile to the
                # complement (100 - p) — mirrors the z_score negation above so standard
                # bands classify a low-cost leader as "good".
                ratio = 100.0 - ratio
            elif direction == "closer_is_better":
                # Bug-7224: for closer_is_better, rank by closeness to the
                # median (50th percentile).  Deviation from the median in
                # either direction is worse.  Transform so that the 50th
                # percentile scores highest (100) and the extremes score
                # lowest (0).  Linearly maps: p=50 -> 100, p=0 -> 0, p=100 -> 0.
                ratio = (1.0 - abs(ratio - 50.0) / 50.0) * 100.0
    else:
        ratio = _compute_ratio(value, target, direction, evaluation_type)  # type: ignore[arg-type]

    if ratio is None or (not isinstance(ratio, Fraction) and not (ratio.is_finite() if isinstance(ratio, Decimal) else math.isfinite(ratio))):
        return NO_DATA_RESULT

    # Match against bands
    # Ratios compare exactly to decimal boundaries before the coordinate is
    # rounded for transport. Even a NUMERIC division can round a value just
    # below a band edge onto that edge (for example (10^28 - 1) / 10^28).
    band_idx = _match_band(ratio, bands_list)
    # Convert only after matching. A rounded division can land on the other
    # side of an edge; the plotting coordinate must retain the exact decision.
    position, plotted_bands, scale_exponent, score_text, saturation = _presentation_scale(ratio, bands_list, band_idx)
    if band_idx is None:
        return ThresholdResult(
            status=0,
            status_label="Unclassified",
            status_color="#9E9E9E",
            ratio=position,
            band_index=None,
            bands_used=plotted_bands,
            scale_exponent=scale_exponent,
            score_text=score_text,
            saturation=saturation,
        )

    matched = bands_list[band_idx]

    return ThresholdResult(
        status=matched.status,
        status_label=matched.label,
        status_color=matched.color,
        ratio=position,
        band_index=band_idx,
        bands_used=plotted_bands,
        scale_exponent=scale_exponent,
        score_text=score_text,
        saturation=saturation,
    )


# ---------------------------------------------------------------------------
# Band presets
# ---------------------------------------------------------------------------

def _get_default_bands(
    direction: str,
    evaluation_type: str,
    target: Optional[Decimal | int | float] = None,
    colorblind: bool = False,
) -> list[Band]:
    """Return default bands based on direction and evaluation type.

    Because ``_compute_ratio`` already normalises all directions so that
    higher ratio = better performance, the standard "low-is-bad /
    high-is-good" band order works for every direction.

    Variance evaluation types use direction-specific presets: a directional
    (higher/lower) variance is signed favourable (positive = beating), so the
    favourable-ordered ``variance_directional`` preset applies; closer-is-better
    variance is unsigned deviation (0 = best), so the deviation-ordered
    ``variance`` preset applies. Absolute-variance bands are further scaled into
    the measure's own units from ``|target|`` (F-017-01 / F-103-06).
    """
    if evaluation_type == "absolute_value":
        return absolute_value_default_bands(direction, target, colorblind=colorblind)

    if evaluation_type in ("absolute_variance", "percentage_variance"):
        # F-017-01 / F-103-06: signed favourable variance (higher/lower) needs
        # favourable-ordered bands (missing = red, at/above target = green);
        # closer-is-better keeps the deviation-ordered "variance" preset
        # (0 = perfect green, badness increasing upward).
        if direction in ("higher_is_better", "lower_is_better"):
            preset = get_preset_bands("variance_directional", colorblind=colorblind)
        else:
            preset = get_preset_bands("variance", colorblind=colorblind)
        if evaluation_type == "absolute_variance":
            # The preset boundaries are authored on a fraction-of-target scale
            # (e.g. 0.20 = 20% of target). absolute_variance ratios are in the
            # measure's raw units, so scale the finite boundaries by |target|.
            # Without this a currency deviation of 20,000 is compared against a
            # 0.20 band edge and every currency KPI paints red (the F-017-01 bug).
            if target in (None, 0):
                scale = 1
            else:
                scale = target.copy_abs() if isinstance(target, Decimal) else abs(target)

            def scaled(boundary):
                if boundary is None:
                    return None
                if isinstance(scale, Decimal):
                    return calculate_kpi_decimal("mul", boundary, scale)
                return boundary * scale
            preset = [
                replace(
                    b,
                    min=scaled(b.min),
                    max=scaled(b.max),
                )
                for b in preset
            ]
        return preset

    if evaluation_type == "z_score":
        # Bug-6249: a z-score ranges roughly -3..+3 centred on 0, not around
        # 1.0. The standard 0.80/1.00 band scale mis-classifies every z-score
        # (a value one stddev above the mean lands in "Off Target"). Use a
        # sigma-scaled preset. _compute_z_score already negates for
        # lower_is_better, so higher ratio = better here for every direction.
        # Bug-7224 R1: closer_is_better uses -abs(z) which outputs (-inf, 0].
        # The standard z_score preset (On Track >= 1.0) is unreachable, so use
        # a dedicated closer-deviation preset calibrated for that range.
        if direction == "closer_is_better":
            return get_preset_bands("z_score_closer", colorblind=colorblind)
        return get_preset_bands("z_score", colorblind=colorblind)

    if evaluation_type == "percentile_rank":
        # Bug-6249: a percentile rank ranges 0..100. On the 0.80/1.00 scale
        # every rank >= 1 lands in "On Track", so the badge is meaningless.
        # _compute_percentile_rank (and the lower_is_better complement) keeps
        # higher = better, so a 0..100 preset with 25/50 breakpoints applies.
        # Bug-7224 R1: closer_is_better uses closeness-to-median transform
        # which outputs [0, 100], so the standard percentile_rank preset works.
        return get_preset_bands("percentile_rank", colorblind=colorblind)

    if direction == "closer_is_better":
        return get_preset_bands("centred", colorblind=colorblind)

    # higher_is_better and lower_is_better both use the same bands
    # because _compute_ratio already inverts the ratio for lower_is_better.
    return get_preset_bands("standard_3_band", colorblind=colorblind)


def absolute_value_default_bands(
    direction: str,
    target: Optional[Decimal | int | float],
    *,
    colorblind: bool = False,
) -> list[Band]:
    """Resolve the raw-value limits used by the editor and the scorer."""
    goal = Decimal(str(target)) if target is not None else Decimal(1)
    if goal.is_zero():
        goal = Decimal(0)
    scale = goal.copy_abs() or Decimal(1)
    preset = get_preset_bands("standard_3_band", colorblind=colorblind)
    if direction == "lower_is_better":
        preset.reverse()
        offsets = ("-0.10", "0.0001")
    else:
        offsets = ("-0.20", "-0.10" if direction == "closer_is_better" else "0")
    with localcontext() as context:
        # Boundaries are comparison metadata and can carry more decimal places
        # than a source value. Allow four offset digits and one carry digit.
        context.prec = len(goal.as_tuple().digits) + BAND_OFFSET_SCALE + BAND_CARRY_DIGITS
        lower, upper = ((goal + scale * Decimal(offset)).normalize() for offset in offsets)
    edges = [None, lower, upper, None]
    return [
        replace(band, min=edges[index], max=edges[index + 1])
        for index, band in enumerate(preset)
    ]


# ---------------------------------------------------------------------------
# Band presets
# ---------------------------------------------------------------------------

# Standard palette (red / orange / green / blue)
BAND_PRESETS: dict[str, list[Band]] = {
    "standard_3_band": [
        Band(label="Off Target", status=-1, color="#D32F2F", min=None, max=0.80),
        Band(label="Near Target", status=0, color="#F57C00", min=0.80, max=1.00),
        Band(label="On Track", status=1, color="#388E3C", min=1.00, max=None),
    ],
    "standard_4_band": [
        Band(label="Critical", status=-1, color="#D32F2F", min=None, max=0.70),
        Band(label="Warning", status=0, color="#F57C00", min=0.70, max=0.90),
        Band(label="On Track", status=1, color="#388E3C", min=0.90, max=1.10),
        Band(label="Exceeding", status=1, color="#1565C0", min=1.10, max=None),
    ],
    "tight_tolerance": [
        Band(label="Off Target", status=-1, color="#D32F2F", min=None, max=0.95),
        Band(label="Near Target", status=0, color="#F57C00", min=0.95, max=1.00),
        Band(label="On Track", status=1, color="#388E3C", min=1.00, max=None),
    ],
    "centred": [
        Band(label="Off Target", status=-1, color="#D32F2F", min=None, max=0.80),
        Band(label="Near Target", status=0, color="#F57C00", min=0.80, max=0.90),
        Band(label="On Track", status=1, color="#388E3C", min=0.90, max=None),
    ],
    # F-017-02: deviation-ordered preset for absolute_variance /
    # percentage_variance. The ratio is raw deviation (0 = perfect), so the
    # green "On Track" band sits at the low end and badness increases upward.
    # For percentage_variance the boundaries read as 10% / 20% deviation; for
    # absolute_variance they are raw units (use custom bands for absolute).
    "variance": [
        Band(label="On Track", status=1, color="#388E3C", min=None, max=0.10),
        Band(label="Near Target", status=0, color="#F57C00", min=0.10, max=0.20),
        Band(label="Off Target", status=-1, color="#D32F2F", min=0.20, max=None),
    ],
    # F-017-01 / F-103-06: directional (higher/lower) variance is SIGNED
    # favourable — positive = beating the goal. Bands are favourable-ordered
    # around zero: missing by more than 20% is red, missing up to 20% is amber,
    # at or above target (variance >= 0) is green. For absolute_variance the
    # finite boundaries are scaled by |target| in _get_default_bands.
    "variance_directional": [
        Band(label="Off Target", status=-1, color="#D32F2F", min=None, max=-0.20),
        Band(label="Near Target", status=0, color="#F57C00", min=-0.20, max=0.0),
        Band(label="On Track", status=1, color="#388E3C", min=0.0,   max=None),
    ],
    # Bug-6249: sigma-scaled preset for z_score. Ratio is a z-score (higher =
    # better after direction normalisation). Below one stddev under the mean is
    # off target; the mean band is amber; at or above one stddev over is good.
    "z_score": [
        Band(label="Off Target", status=-1, color="#D32F2F", min=None, max=-1.0),
        Band(label="Near Target", status=0, color="#F57C00", min=-1.0, max=1.0),
        Band(label="On Track", status=1, color="#388E3C", min=1.0, max=None),
    ],
    # Bug-6249: 0..100 preset for percentile_rank (higher = better after the
    # lower_is_better complement). Below the 25th percentile is off target,
    # 25th-50th is amber, at or above the median is on track.
    "percentile_rank": [
        Band(label="Off Target", status=-1, color="#D32F2F", min=None, max=25.0),
        Band(label="Near Target", status=0, color="#F57C00", min=25.0, max=50.0),
        Band(label="On Track", status=1, color="#388E3C", min=50.0, max=None),
    ],
    # Bug-7224 R1: closer_is_better + z_score preset. The -abs(z) transform
    # outputs (-inf, 0] where 0 is best (value at the mean). Within half a
    # sigma is on track; between 0.5 and 1.0 sigma deviation is amber; beyond
    # 1.0 sigma is off target.
    "z_score_closer": [
        Band(label="Off Target", status=-1, color="#D32F2F", min=None, max=-1.0),
        Band(label="Near Target", status=0, color="#F57C00", min=-1.0, max=-0.5),
        Band(label="On Track", status=1, color="#388E3C", min=-0.5, max=None),
    ],
}

# Colour-blind-safe palette (blue / orange / gray).
# Same boundary values as the standard palette; only colours differ.
BAND_PRESETS_COLORBLIND: dict[str, list[Band]] = {
    "standard_3_band": [
        Band(label="Off Target", status=-1, color="#757575", min=None, max=0.80),
        Band(label="Near Target", status=0, color="#E65100", min=0.80, max=1.00),
        Band(label="On Track", status=1, color="#1565C0", min=1.00, max=None),
    ],
    "standard_4_band": [
        Band(label="Critical", status=-1, color="#757575", min=None, max=0.70),
        Band(label="Warning", status=0, color="#E65100", min=0.70, max=0.90),
        Band(label="On Track", status=1, color="#1565C0", min=0.90, max=1.10),
        Band(label="Exceeding", status=1, color="#0D47A1", min=1.10, max=None),
    ],
    "tight_tolerance": [
        Band(label="Off Target", status=-1, color="#757575", min=None, max=0.95),
        Band(label="Near Target", status=0, color="#E65100", min=0.95, max=1.00),
        Band(label="On Track", status=1, color="#1565C0", min=1.00, max=None),
    ],
    "centred": [
        Band(label="Off Target", status=-1, color="#757575", min=None, max=0.80),
        Band(label="Near Target", status=0, color="#E65100", min=0.80, max=0.90),
        Band(label="On Track", status=1, color="#1565C0", min=0.90, max=None),
    ],
    "variance": [
        Band(label="On Track", status=1, color="#1565C0", min=None, max=0.10),
        Band(label="Near Target", status=0, color="#E65100", min=0.10, max=0.20),
        Band(label="Off Target", status=-1, color="#757575", min=0.20, max=None),
    ],
    # F-017-01 / F-103-06: colour-blind variant of the directional variance
    # preset. Same boundaries as the standard palette; only colours differ.
    "variance_directional": [
        Band(label="Off Target", status=-1, color="#757575", min=None, max=-0.20),
        Band(label="Near Target", status=0, color="#E65100", min=-0.20, max=0.0),
        Band(label="On Track", status=1, color="#1565C0", min=0.0,   max=None),
    ],
    # Bug-6249: colour-blind variants of the z_score / percentile_rank presets.
    # Same boundaries as the standard palette; only colours differ.
    "z_score": [
        Band(label="Off Target", status=-1, color="#757575", min=None, max=-1.0),
        Band(label="Near Target", status=0, color="#E65100", min=-1.0, max=1.0),
        Band(label="On Track", status=1, color="#1565C0", min=1.0, max=None),
    ],
    "percentile_rank": [
        Band(label="Off Target", status=-1, color="#757575", min=None, max=25.0),
        Band(label="Near Target", status=0, color="#E65100", min=25.0, max=50.0),
        Band(label="On Track", status=1, color="#1565C0", min=50.0, max=None),
    ],
    # Bug-7224 R1: colour-blind variant of the z_score_closer preset.
    "z_score_closer": [
        Band(label="Off Target", status=-1, color="#757575", min=None, max=-1.0),
        Band(label="Near Target", status=0, color="#E65100", min=-1.0, max=-0.5),
        Band(label="On Track", status=1, color="#1565C0", min=-0.5, max=None),
    ],
}


def get_preset_bands(
    preset_name: str,
    colorblind: bool = False,
) -> list[Band]:
    """Return bands for a named preset.

    Parameters
    ----------
    preset_name : str
        One of the preset names (standard_3_band, standard_4_band,
        tight_tolerance, centred).
    colorblind : bool
        If True, return the colour-blind-safe variant (blue/orange/gray).
    """
    source = BAND_PRESETS_COLORBLIND if colorblind else BAND_PRESETS
    fallback = BAND_PRESETS_COLORBLIND if colorblind else BAND_PRESETS
    return list(source.get(preset_name, fallback["standard_3_band"]))


def list_presets() -> list[str]:
    """Return the list of available preset names."""
    return list(BAND_PRESETS.keys())
