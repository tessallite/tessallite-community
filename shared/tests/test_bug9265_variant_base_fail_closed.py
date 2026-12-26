"""Column-security checks for time variants."""
from __future__ import annotations

from types import SimpleNamespace

from shared.security.restricted_column_closure import ScopedColumns

RESTRICTED_COL = "col-restricted"
CLEAN_COL = "col-clean"


def _measure(**kw):
    base = dict(
        id="m1", name="m1", source_column_id=None, display_column_id=None,
        user_defined_attribute_id=None, variant_of_measure_id=None,
        measure_type="base", expression=None, calc_expression=None,
    )
    base.update(kw)
    return SimpleNamespace(**base)


def _scoped(measures):
    return ScopedColumns([RESTRICTED_COL], measures, calculated_field_columns={}, columns=())


def test_missing_variant_base_is_restricted():
    """THE fix. An absent base is unverifiable, so the variant is restricted."""
    variant = _measure(id="v1", name="v1", variant_of_measure_id="missing-base")
    measures = {}
    assert not _scoped(measures.values()).allows(variant)


def test_present_clean_base_is_not_restricted():
    """The fix must not over-block a base that IS resolvable and clean."""
    base = _measure(id="b1", name="b1", source_column_id=CLEAN_COL)
    variant = _measure(id="v1", name="v1", variant_of_measure_id="b1")
    measures = {"b1": base}
    assert _scoped(measures.values()).allows(variant)


def test_present_restricted_base_is_restricted():
    base = _measure(id="b1", name="b1", source_column_id=RESTRICTED_COL)
    variant = _measure(id="v1", name="v1", variant_of_measure_id="b1")
    measures = {"b1": base}
    assert not _scoped(measures.values()).allows(variant)


def test_variant_chain_resolves_through_two_levels():
    root = _measure(id="b0", name="b0", source_column_id=RESTRICTED_COL)
    mid = _measure(id="b1", name="b1", variant_of_measure_id="b0")
    top = _measure(id="v1", name="v1", variant_of_measure_id="b1")
    measures = {"b0": root, "b1": mid}
    assert not _scoped(measures.values()).allows(top)


def test_broken_chain_midway_is_restricted():
    """A chain that cannot be walked to the end is unverifiable."""
    mid = _measure(id="b1", name="b1", variant_of_measure_id="b0-missing")
    top = _measure(id="v1", name="v1", variant_of_measure_id="b1")
    measures = {"b1": mid}
    assert not _scoped(measures.values()).allows(top)


def test_self_referential_variant_terminates():
    """The cycle guard must still stop, and must not be defeated by the fix."""
    loop = _measure(id="v1", name="v1", variant_of_measure_id="v1")
    measures = {"v1": loop}
    assert _scoped(measures.values()).allows(loop)


def test_a_plain_measure_needs_no_universe():
    """No dependency, no requirement — the common path stays cheap."""
    plain = _measure(id="p1", name="p1", source_column_id=RESTRICTED_COL)
    assert not _scoped(()).allows(plain)
