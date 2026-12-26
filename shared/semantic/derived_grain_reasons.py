"""Stable reason codes for derived-grain aggregate routing.

Spec: ``docs/strategy/strategy_derived-grain-aggregate-routing.md`` §10.1.

Every fail-closed decision along the derived-grain path (bind, proof, trust,
rewrite, telemetry) emits one of these stable enum values. Callers MUST depend
on the enum member, never on log-message text (spec §18: "Use an enum for every
rejection reason. Do not depend on log-message text.").

This module is deliberately behaviour-free in Phase 0/1: it only defines the
vocabulary. The binder, router, and query logger consume it as the phases that
introduce diagnostics and (later) serving land.
"""
from __future__ import annotations

from enum import Enum


class DerivedReasonCode(str, Enum):
    """Stable fail-closed reason for a derived-grain routing decision.

    ``str`` mixin so the value serialises directly to JSON/telemetry as its
    name string and compares equal to that string in tests and logs.
    """

    # --- expression / function-semantics rejections (spec §10.1) ---
    DERIVED_EXACT_KEY_NOT_FOUND = "DERIVED_EXACT_KEY_NOT_FOUND"
    DERIVED_INPUT_KEY_MISSING = "DERIVED_INPUT_KEY_MISSING"
    DERIVED_FUNCTION_UNKNOWN = "DERIVED_FUNCTION_UNKNOWN"
    DERIVED_NONDETERMINISTIC = "DERIVED_NONDETERMINISTIC"
    DERIVED_MAY_ERROR = "DERIVED_MAY_ERROR"
    DERIVED_DIALECT_SEMANTICS_UNPROVEN = "DERIVED_DIALECT_SEMANTICS_UNPROVEN"
    DERIVED_TIMEZONE_UNPINNED = "DERIVED_TIMEZONE_UNPINNED"
    DERIVED_COLLATION_UNPINNED = "DERIVED_COLLATION_UNPINNED"
    DERIVED_PREDICATE_NOT_MOVABLE = "DERIVED_PREDICATE_NOT_MOVABLE"
    DERIVED_RLS_KEY_MISSING = "DERIVED_RLS_KEY_MISSING"
    DERIVED_MEASURE_NOT_ROLLUP_SAFE = "DERIVED_MEASURE_NOT_ROLLUP_SAFE"
    DERIVED_LEGACY_MANIFEST_UNPROVEN = "DERIVED_LEGACY_MANIFEST_UNPROVEN"

    # --- data-verified attribute-relationship rejections (spec §10.1) ---
    # Attribute relationships were removed (Bug-10631, 2026-10-02); only the
    # code the derived-expression proof still emits remains (Bug-10655).
    ATTRIBUTE_ACTIVE_REFRESH_MISMATCH = "ATTRIBUTE_ACTIVE_REFRESH_MISMATCH"

# The full stable vocabulary, useful for schema enums, telemetry validation,
# and coverage guards that assert every code is exercised by a test.
ALL_DERIVED_REASON_CODES: tuple[str, ...] = tuple(c.value for c in DerivedReasonCode)
