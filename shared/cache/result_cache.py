"""In-memory query result cache with TTL and model-keyed eviction.

Thread-safe, single-process storage.

Cache key (Bug-7038 / Bug-7762 / Bug-8250):
    (model_id, tenant_id, principal_hash, query_hash, force_route,
     include_hidden, deployed_version_id, rls_policy_hash, row_limit,
     deploy_epoch, data_epoch, persona_id, security_epoch)

Live policy and cache invalidation
----------------------------------

Model-service advances the model's security_epoch in the same transaction
as persona, CLS/data-tag and row-security changes. The router reads the live
epoch for the key, so the next lookup on every replica misses older entries
without waiting for eviction, TTL expiry or model deployment. The compiled
row-security predicate contributes rls_policy_hash independently of the
epoch. Principal and persona identity also discriminate eligible results.

Mutation-type coverage:
  - **Row-security rules (RLS, user_mapping type):** Cache BYPASSED entirely.
    Mapping-table rows live on the source database and can be mutated
    out-of-band (no Tessallite API hook, no eviction signal). The
    ``policy_hash`` captures only rule IDs + compiled SQL template, NOT the
    mapping-table contents. A revoked mapping row would not change the hash,
    so caching would serve stale pre-revocation results -- a data leak.
    Bypass is the fail-closed choice, matching the persona pattern.
    Active when ``CompiledPredicate.mapping_source_ids`` is non-empty.
  - **Deployment:** A different deployed_version_id selects a new key.
  - **Same-version redeploy / revert (Bug-8250):** ``deployed_version_id`` is
    unchanged by a revert to the currently-deployed version or by a redeploy of
    the same version, so it cannot discriminate those. ``deploy_epoch`` (bumped
    on every deploy, undeploy, and revert -- Bug-7140) is in the key for exactly
    that case. It matters more here than anywhere else because the cache fast
    path returns BEFORE ``route_query``, so neither the aggregate nor the pocket
    ``built_for`` compatibility gate executes on a hit -- the key is the only
    check the result passes through.
  - **Personas:** Persona-scoped queries bypass the cache entirely
    while their dependencies cannot all be represented in one key. The key
    explicitly carries persona identity as well as the live security epoch;
    a model policy edit retires eligible entries on every replica.
  - **User principal changes:** ``principal_hash`` captures identity, roles,
    groups, and claims. A user re-authenticating with different IdP attributes
    produces a different hash and misses the cache.
  - **Completed data refresh (Bug-13052):** ``data_epoch`` is incremented by
    the existing aggregate, pocket and Named Query refresh owners in the same
    transaction as successful finalization. It is part of the key, so old rows
    cannot be replayed with the refreshed artifact's newer freshness stamp.
    The next request misses on every replica without a new invalidation path.

The TTL (``QUERY_CACHE_TTL_SECONDS``, default 60s) is the upper bound on
staleness for any mutation not covered by the above mechanisms.

All entries share a TTL, so insertion order is also expiry order. An insert
removes only the expired prefix and the oldest entries needed to satisfy the
count and byte bounds. Hits never extend the TTL. Byte-bounded callers admit
only entries within one quarter of the total budget so a single answer
cannot displace most of the cache.
"""
from __future__ import annotations

import hashlib
import json
import time
from collections import OrderedDict
from collections.abc import Iterator
from dataclasses import fields, is_dataclass
from itertools import chain
from sys import getsizeof
from threading import Lock
from typing import Any

from pydantic import BaseModel

CacheKey = tuple[str, ...]


def _retained_sizes(value: Any) -> Iterator[int]:
    """Measure the retained response, including its containers, without copying it."""
    yield getsizeof(value)
    if isinstance(value, dict):
        children = chain(value.keys(), value.values())
    elif isinstance(value, (list, tuple, set, frozenset)):
        children = iter(value)
    elif isinstance(value, BaseModel):
        children = (vars(value), value.__pydantic_fields_set__,
                    value.__pydantic_extra__, value.__pydantic_private__)
    elif is_dataclass(value) and not isinstance(value, type):
        children = (vars(value),) if hasattr(value, "__dict__") else (
            getattr(value, field.name) for field in fields(value)
        )
    elif isinstance(value, memoryview):
        children = (value.obj,)
    else:
        return
    for child in children:
        yield from _retained_sizes(child)


class ResultCache:
    def __init__(
        self,
        ttl_seconds: int = 60,
        max_entries: int = 10_000,
        *,
        max_bytes: int | None = None,
    ) -> None:
        self._lock = Lock()
        self._store: OrderedDict[CacheKey, tuple[float, Any, int]] = OrderedDict()
        self.configure(ttl_seconds, max_entries, max_bytes=max_bytes)

    def configure(
        self, ttl_seconds: int, max_entries: int, *, max_bytes: int | None = None,
    ) -> None:
        """Set the limits and empty the cache.

        A service binds its limits once system settings are loaded. It does so
        on this object rather than a new one, so every module and test that
        holds the cache keeps using the live one.
        """
        if (
            isinstance(max_entries, bool)
            or not isinstance(max_entries, int)
            or max_entries <= 0
        ):
            raise ValueError("max_entries must be a positive integer")
        if max_bytes is not None and (type(max_bytes) is not int or max_bytes <= 0):
            raise ValueError("max_bytes must be a positive integer")
        with self._lock:
            self._ttl = ttl_seconds
            self._max_entries = max_entries
            self._max_bytes = max_bytes
            self._store.clear()
            self._bytes_used = 0

    @staticmethod
    def make_query_hash(bound_query_dict: dict) -> str:
        canonical = json.dumps(bound_query_dict, sort_keys=True, default=str)
        return hashlib.sha256(canonical.encode()).hexdigest()[:16]

    @staticmethod
    def make_principal_hash(principal_dict: dict) -> str:
        canonical = json.dumps(principal_dict, sort_keys=True, default=str)
        return hashlib.sha256(canonical.encode()).hexdigest()[:16]

    @staticmethod
    def make_cache_key(
        *,
        model_id: Any,
        tenant_id: Any,
        principal_hash: Any,
        query_hash: Any,
        force_route: Any,
        include_hidden: Any,
        deployed_version_id: Any,
        rls_policy_hash: Any,
        row_limit: Any,
        deploy_epoch: Any,
        data_epoch: Any,
        persona_id: Any,
        security_epoch: Any,
    ) -> CacheKey:
        """Build the cache key from every component the contract above names.

        Bug-8250: the key was assembled inline at the single call site while its
        specification lived in this module's docstring. That is how it came to
        omit ``deploy_epoch`` — the component ``Model.deploy_epoch``'s own
        docstring says the router cache uses — without anything failing. Building
        it here puts the contract and its implementation in one place, so a
        missing component is a test failure rather than a documentation lie.

        ``model_id`` MUST stay first: ``evict_model`` matches on ``key[0]``.

        Every component is stringified so a caller passing a UUID and a caller
        passing its string form cannot mint two keys for the same query.
        """
        return (
            str(model_id),
            str(tenant_id),
            str(principal_hash),
            str(query_hash),
            str(force_route or ""),
            str(include_hidden),
            str(deployed_version_id or ""),
            str(rls_policy_hash or ""),
            "" if row_limit is None else str(row_limit),
            "" if deploy_epoch is None else str(deploy_epoch),
            "" if data_epoch is None else str(data_epoch),
            str(persona_id or ""),
            "" if security_epoch is None else str(security_epoch),
        )

    def get(self, key: CacheKey) -> Any | None:
        with self._lock:
            entry = self._store.get(key)
            if entry is None:
                return None
            expires_at, data, _ = entry
            if expires_at <= time.monotonic():
                self._remove(key)
                return None
            return data

    def _remove(self, key: CacheKey) -> None:
        entry = self._store.pop(key, None)
        if entry is not None:
            self._bytes_used -= entry[2]

    def _remove_oldest(self) -> None:
        _, (_, _, size) = self._store.popitem(last=False)
        self._bytes_used -= size

    def _entry_size(self, key: CacheKey, data: Any) -> int | None:
        if self._max_bytes is None:
            return 0
        limit = self._max_bytes // 4
        size = 0
        try:
            for part_size in _retained_sizes((key, data)):
                size += part_size
                if size > limit:
                    return None
        except (RecursionError, TypeError):
            # An unsupported object graph must not turn cache admission into
            # a failure of the already completed query.
            return None
        return size

    def set(self, key: CacheKey, data: Any) -> None:
        if self._ttl <= 0:
            return  # TTL=0 means caching disabled
        size = self._entry_size(key, data)
        with self._lock:
            now = time.monotonic()
            while self._store and next(iter(self._store.values()))[0] <= now:
                self._remove_oldest()
            self._remove(key)
            if size is None:
                return
            while len(self._store) >= self._max_entries or (
                self._max_bytes is not None and self._bytes_used + size > self._max_bytes
            ):
                self._remove_oldest()
            self._store[key] = (now + self._ttl, data, size)
            self._bytes_used += size

    def delete(self, key: CacheKey) -> None:
        with self._lock:
            self._remove(key)

    def evict_model(self, model_id: str) -> None:
        with self._lock:
            for key in [key for key in self._store if key[0] == model_id]:
                self._remove(key)

    def clear(self) -> None:
        with self._lock:
            self._store.clear()
            self._bytes_used = 0

    def __len__(self) -> int:
        with self._lock:
            return len(self._store)
