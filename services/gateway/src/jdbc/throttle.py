"""Local JDBC connection budgets and gateway sign-in failure backoff."""
from __future__ import annotations

import threading
import time
from collections import deque
from typing import Deque, Dict

from shared.config.settings import get_settings

settings = get_settings()

FailureKey = str | tuple[str, str]


class JdbcConnectionGovernor:
    """Gateway-owned state. Connection slots count all tenants together, with
    a secondary cap by peer address. Startup classification has a separate
    small pool so a full session pool can still receive cancel requests. Both
    pools release slots on exit and reset when the replica restarts.

    The local failure windows use protocol, address and account keys (including
    tenant in the opaque JDBC account key). Each window holds at most the
    failure threshold and the map holds at most the configured number of keys.
    Only the same key clears
    on success. Windows age out or are reclaimed under memory pressure. This
    backoff resets on restart and is supplemental to shared model-service
    password quotas, which apply across replicas.
    """

    def __init__(
        self,
        max_conn_per_ip: int | None = None,
        max_auth_failures: int | None = None,
        auth_failure_window_seconds: int | None = None,
        max_tracked_keys: int | None = None,
        *,
        max_connections: int | None = None,
        max_pending_startups: int | None = None,
        time_fn=time.monotonic,
    ) -> None:
        self._max_conn = (
            settings.GATEWAY_JDBC_MAX_CONN_PER_IP
            if max_conn_per_ip is None
            else max_conn_per_ip
        )
        self._max_failures = (
            settings.GATEWAY_JDBC_MAX_AUTH_FAILURES
            if max_auth_failures is None
            else max_auth_failures
        )
        self._window = (
            settings.GATEWAY_JDBC_AUTH_FAILURE_WINDOW_SECONDS
            if auth_failure_window_seconds is None
            else auth_failure_window_seconds
        )
        self._max_tracked_keys = (
            settings.GATEWAY_JDBC_MAX_TRACKED_FAILURE_KEYS
            if max_tracked_keys is None
            else max_tracked_keys
        )
        if self._max_tracked_keys <= 0:
            # Older deployments could set zero for unlimited retained keys.
            self._max_tracked_keys = type(settings).model_fields[
                "GATEWAY_JDBC_MAX_TRACKED_FAILURE_KEYS"
            ].default
        self._max_connections = (
            settings.GATEWAY_JDBC_MAX_CONNECTIONS if max_connections is None else max_connections
        )
        self._max_pending_startups = (
            settings.GATEWAY_JDBC_MAX_PENDING_STARTUPS
            if max_pending_startups is None else max_pending_startups
        )
        self._time = time_fn
        self._lock = threading.Lock()
        self._active: Dict[str, int] = {}
        self._pending_startups = 0
        self._failures: Dict[FailureKey, Deque[float]] = {}

    # ------------------------------------------------------------------
    # Connection admission
    # ------------------------------------------------------------------

    def try_acquire_startup(self) -> bool:
        with self._lock:
            if self._pending_startups >= self._max_pending_startups:
                return False
            self._pending_startups += 1
            return True

    def release_startup(self) -> None:
        with self._lock:
            self._pending_startups -= 1

    def try_acquire(self, ip: str) -> tuple[bool, str | None]:
        """Reserve a session slot after classifying the startup request."""
        key = ip or "unknown"
        with self._lock:
            if sum(self._active.values()) >= self._max_connections:
                return False, "too many concurrent connections"
            if self._max_conn > 0 and self._active.get(key, 0) >= self._max_conn:
                return False, "too many concurrent connections from this address"
            self._active[key] = self._active.get(key, 0) + 1
            return True, None

    def release(self, ip: str) -> None:
        """Release a connection slot previously reserved by :meth:`try_acquire`."""
        key = ip or "unknown"
        with self._lock:
            current = self._active.get(key, 0)
            if current <= 1:
                self._active.pop(key, None)
            else:
                self._active[key] = current - 1

    def active_connection_total(self) -> int:
        """Total admitted JDBC connections currently held, across all peers.

        This snapshot excludes sockets still classifying their startup packet.

        Bug-9834: the liveness watchdog reports this in the structured event it
        emits immediately before killing a wedged gateway. The exit destroys
        that state, and how many sessions were held at the moment the accept
        loop stopped answering is one of the few facts that distinguishes a
        resource-exhaustion wedge from an idle one — so it has to be captured
        before the process goes, not inferred afterwards.
        """
        with self._lock:
            return sum(self._active.values())

    # ------------------------------------------------------------------
    # Auth-failure accounting
    # ------------------------------------------------------------------

    def record_auth_failure(self, key: FailureKey) -> None:
        """Record an authentication failure for an address/account key."""
        if self._max_failures <= 0:
            return
        now = self._time()
        with self._lock:
            window = self._failures.setdefault(key, deque(maxlen=self._max_failures))
            window.append(now)
            self._evict_locked(window, now)
            if len(self._failures) > self._max_tracked_keys:
                self._enforce_capacity_locked(now)

    def record_auth_success(self, key: FailureKey) -> None:
        """Clear only the supplied address/account key after successful auth."""
        with self._lock:
            self._failures.pop(key, None)

    def is_throttled(self, key: FailureKey) -> bool:
        with self._lock:
            return self._is_throttled_locked(key)

    # ------------------------------------------------------------------
    # Internals (caller holds the lock)
    # ------------------------------------------------------------------

    def _is_throttled_locked(self, key: FailureKey) -> bool:
        if self._max_failures <= 0:
            return False
        window = self._failures.get(key)
        if not window:
            return False
        self._evict_locked(window, self._time())
        if not window:
            self._failures.pop(key, None)
            return False
        return len(window) >= self._max_failures

    def _evict_locked(self, window: Deque[float], now: float) -> None:
        cutoff = now - self._window
        while window and window[0] < cutoff:
            window.popleft()

    def _enforce_capacity_locked(self, now: float) -> None:
        """Bound the failure map's size (caller holds the lock).

        Both JDBC and XMLA keys include a client-supplied identity. Reclaiming
        entries prevents one bucket per fabricated name from exhausting memory.

        Step 1 reclaims fully-expired windows — semantically free, because an
        empty/expired window never throttles. Step 2, reached only under a
        deliberate high-cardinality flood, evicts down to a low-water mark —
        sub-threshold buckets before at-threshold ones (least-recently-active
        within a tier) so an actively-throttling bucket is not flushed — so this
        O(n) sweep amortises (it leaves headroom before it can run again)
        instead of firing on every subsequent call.
        """
        for key in list(self._failures.keys()):
            window = self._failures[key]
            self._evict_locked(window, now)
            if not window:
                del self._failures[key]
        if len(self._failures) <= self._max_tracked_keys:
            return
        low_water = max(1, (self._max_tracked_keys * 9) // 10)
        # Eviction order (every remaining window is non-empty here, so
        # ``window[-1]`` is a safe recency key):
        #   1. sub-threshold buckets before at-threshold ones, so a
        #      high-cardinality flood of single-failure fabricated keys is
        #      reclaimed FIRST and an already-throttling bucket (a real account
        #      under active attack) is not silently flushed and un-blocked by
        #      the flood;
        #   2. within a tier, least-recently-active first.
        # Memory stays bounded regardless: filling the cap with at-threshold
        # buckets would cost the attacker ``cap * max_failures`` real rejected
        # logins, and even then at-threshold buckets are evicted oldest-first.
        def _rank(item):
            window = item[1]
            at_threshold = len(window) >= self._max_failures
            return (1 if at_threshold else 0, window[-1])

        victims = sorted(self._failures.items(), key=_rank)
        for key, _ in victims[: len(self._failures) - low_water]:
            del self._failures[key]


# Process-wide singleton used by the wire server.
_governor = JdbcConnectionGovernor()


def get_governor() -> JdbcConnectionGovernor:
    return _governor


def _reset_for_tests() -> None:
    """Test helper: rebuild the singleton from current settings."""
    global _governor
    _governor = JdbcConnectionGovernor()
