from copy import deepcopy
from datetime import datetime, timedelta, timezone

from shared.pocket.demand import merge_predicate_variant, window_demand


def test_windowed_counts_do_not_borrow_legacy_demand_or_mutate_input():
    now = datetime(2026, 10, 29, 13, 30, tzinfo=timezone.utc)
    predicates = [{"column_name": "country", "operator": "eq", "value": "GB"}]
    old = merge_predicate_variant(None, predicates, now - timedelta(days=10))
    old[0]["occurrence_count"] = 1000
    before = deepcopy(old)
    merged = merge_predicate_variant(old, predicates, now, window_hours=24)
    assert old == before
    assert merged[0]["occurrence_count"] == 1001
    assert window_demand(merged[0], now - timedelta(hours=24), now) == 1


def test_partially_overlapping_bucket_uses_only_timestamped_boundary_observations():
    now = datetime(2026, 10, 29, 13, 30, tzinfo=timezone.utc)
    predicates = [{"column_name": "country", "operator": "eq", "value": "GB"}]
    variants = merge_predicate_variant(None, predicates, now - timedelta(hours=24, minutes=10))
    variants = merge_predicate_variant(variants, predicates, now - timedelta(hours=23, minutes=50))
    variants = merge_predicate_variant(variants, predicates, now)
    assert window_demand(variants[0], now - timedelta(hours=24), now, boundary_count=1) == 2
    assert window_demand({"occurrence_count": 999}, now - timedelta(hours=24), now) == 0


def test_high_cardinality_overflow_stays_bounded_and_preserves_demand():
    now = datetime(2026, 10, 29, 13, tzinfo=timezone.utc)
    variants = None
    for customer in range(75):
        variants = merge_predicate_variant(variants, [
            {"column_name": "country", "operator": "eq", "value": "GB"},
            {"column_name": "customer", "operator": "eq", "value": customer},
        ], now + timedelta(seconds=customer))
    assert len(variants) == 50
    summary = next(v for v in variants if v.get("overflow"))
    assert summary["predicates"] == [{"column_name": "country", "operator": "eq", "value": "GB"}]
    assert sum(v["occurrence_count"] for v in variants) == 75
    assert sum(window_demand(v, now - timedelta(hours=24), now + timedelta(minutes=2))
               for v in variants) == 75


def test_expired_overflow_does_not_widen_new_recurring_demand():
    now = datetime(2026, 10, 29, 13, 30, tzinfo=timezone.utc)
    variants = None
    for customer in range(60):
        variants = merge_predicate_variant(variants, [
            {"column_name": "country", "operator": "eq", "value": "GB"},
            {"column_name": "customer", "operator": "eq", "value": customer},
        ], now - timedelta(hours=24, minutes=10), window_hours=24)
    common = [{"column_name": "country", "operator": "eq", "value": "FR"},
              {"column_name": "customer", "operator": "eq", "value": 7}]
    for ticket in range(60):
        variants = merge_predicate_variant(variants, common + [
            {"column_name": "ticket", "operator": "eq", "value": ticket}], now, window_hours=24)
    assert len(variants) == 50
    summary = next(v for v in variants if v.get("overflow"))
    assert summary["predicates"] == common
    assert sum(window_demand(v, now - timedelta(hours=24), now) for v in variants) == 60
