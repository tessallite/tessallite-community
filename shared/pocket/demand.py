"""Bounded literal-variant demand, shared by its logger and optimizer reader.

Hourly buckets hold exact counts. The one partially overlapping oldest bucket
is read from the timestamped bind observations rather than counted wholesale.
Evicted literal variants become one conservative predicate-relaxation summary.
"""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timedelta, timezone
from functools import lru_cache
import json
from uuid import uuid4
from pathlib import Path

from shared.config.registry import get_def
from shared.pocket.fingerprint import predicate_set_hash


@lru_cache(maxsize=1)
def demand_config() -> dict:
    return json.loads(Path(__file__).with_name("demand_config.json").read_text())


def bucket_start(at: datetime) -> datetime:
    seconds = demand_config()["bucket_seconds"]
    return datetime.fromtimestamp(int(at.timestamp()) // seconds * seconds, timezone.utc)


def parse_time(value: object) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(value))
        return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed
    except (TypeError, ValueError):
        return None


def merge_predicate_variant(existing, predicates, now, *, window_hours=None):
    """Append one source observation without borrowing legacy cumulative counts."""
    hours = window_hours if window_hours is not None else get_def(
        "ai_scheduler.lookback_hours", "model"
    ).default
    cutoff = now - timedelta(hours=hours)
    start = bucket_start(now).isoformat()
    variants = deepcopy(existing or [])
    for variant in variants:
        variant["demand_buckets"] = [
            b for b in variant.get("demand_buckets", [])
            if (at := parse_time(b.get("window_start"))) is not None
            and at + timedelta(seconds=demand_config()["bucket_seconds"]) > cutoff
        ]
    # An expired summary carries neither current demand nor current evidence
    # that a predicate varies. Do not intersect fresh overflow with its hull.
    def active(entry):
        last_seen = parse_time(entry.get("last_seen_at"))
        return bool(entry.get("demand_buckets")) and last_seen is not None and last_seen >= cutoff

    variants = [v for v in variants if not v.get("overflow") or active(v)]
    identity = predicate_set_hash(predicates)
    variant = next((v for v in variants if not v.get("overflow")
                    and v.get("predicate_set_hash") == identity), None)
    if variant is None:
        variant = {"predicate_set_hash": identity, "predicates": predicates,
                   # A reappearing literal starts a new residence. Older bind
                   # observations must remain attributed to the overflow summary.
                   "observation_group": str(uuid4()),
                   "occurrence_count": 0, "demand_buckets": []}
        variants.append(variant)
    variant["occurrence_count"] = int(variant.get("occurrence_count", 0)) + 1
    variant["last_seen_at"] = max(variant.get("last_seen_at") or "", now.isoformat())
    variant["predicates"] = deepcopy(predicates)
    counts = {b["window_start"]: int(b["count"]) for b in variant["demand_buckets"]}
    counts[start] = counts.get(start, 0) + 1
    variant["demand_buckets"] = [
        {"window_start": at, "count": count} for at, count in sorted(counts.items())
    ]
    limit = demand_config()["variant_limit"]
    if len(variants) <= limit:
        return variants

    summary = next((v for v in variants if v.get("overflow")), None)
    normal = sorted((v for v in variants if not v.get("overflow")),
                    key=lambda v: v.get("last_seen_at", ""), reverse=True)
    displaced = normal[limit - 1:]
    current = [v for v in displaced if active(v)]
    if summary is not None:
        displaced.append(summary)
        current.append(summary)
    common = deepcopy(current[0]["predicates"]) if current else []
    counts = {}
    for entry in current:
        keys = {json.dumps(p, sort_keys=True, default=str) for p in entry["predicates"]}
        common = [p for p in common if json.dumps(p, sort_keys=True, default=str) in keys]
        for bucket in entry.get("demand_buckets", []):
            at = bucket["window_start"]
            counts[at] = counts.get(at, 0) + int(bucket["count"])
    summary = {
        "overflow": True, "predicate_set_hash": predicate_set_hash(common),
        "predicates": common,
        "occurrence_count": sum(int(v.get("occurrence_count", 0)) for v in displaced),
        "last_seen_at": max(v.get("last_seen_at", "") for v in displaced),
        "demand_buckets": [{"window_start": at, "count": count}
                           for at, count in sorted(counts.items())],
    }
    return normal[:limit - 1] + [summary]


def window_demand(variant, since, now, *, boundary_count=0):
    """Never include observations before the configured rolling-window cutoff."""
    total = 0
    for bucket in variant.get("demand_buckets", []):
        start = parse_time(bucket.get("window_start"))
        if start is not None and since <= start <= now:
            total += max(int(bucket.get("count", 0)), 0)
    if bucket_start(since) != since:
        total += max(boundary_count, 0)
    return total
