"""Pool behaviour for Tessallite's own databases (system, tenant, runtime).

Owner decision 2026-09-30 ("fix pools, maybe try TTL for open connections"):

* ``pool_size=0`` has meant "unlimited" since Bug-10098 (owner decision
  2026-09-17: a two-connection pool let one long transaction starve every
  other caller). SQLAlchemy implements that as a pool that RETAINS every
  connection it ever opened, so bursts (BI metadata storms, parallel test
  runs) left 90+ idle connections holding PostgreSQL's ``max_connections``
  and source queries on the same server were refused. Unlimited now means:
  keep ``DB_POOL_RETAINED`` connections ready and open any number more on
  demand; the extras close when they are returned. Concurrency is still
  unlimited, so the Bug-10098 starvation cannot return.
* A positive size keeps its meaning: an explicit cap with no overflow.
* Every internal connection carries ``idle_session_timeout``
  (``DB_POOL_IDLE_TTL_SECONDS``, PostgreSQL 14+), so a retained connection
  idle longer than the TTL is closed by the server; ``pool_pre_ping``
  replaces it transparently on the next checkout. 0 turns the TTL off (an
  older external metadata database).
* Checkout is last-in-first-out (Bug-10917). The TTL closes a connection only
  when it sits idle, and a pool's default first-in-first-out order hands out
  the connection that has been idle longest, so any steady trickle of work
  (readiness checks, scheduler ticks) touched every retained connection in
  turn and none ever went idle: a pool that once grew in a burst never shrank,
  and the pools of every service and tenant together filled the server. Reusing
  the most recently returned connection leaves the surplus idle for the TTL.

* Every tenant has its own pool. ``TENANT_DB_POOL_TOTAL`` (0 = off) bounds how
  many connections the tenant pools of one service process keep in total. It
  is enforced through the tenant-engine cache: the per-tenant kept size is
  clamped to the total, and the cache holds at most ``total // kept size``
  tenant engines (never more than ``TENANT_ENGINE_CACHE_MAX``); the least
  recently used engine is disposed when another tenant needs the room. With a
  positive per-tenant size that is also the most connections the cached pools
  can have open. With the unlimited size it bounds the retained set only:
  on-demand extras stay unlimited and close when returned. The bound covers
  the cached pools: work in flight on an engine at the moment it is evicted
  keeps its connection until it ends, and that connection is then closed when
  the discarded pool is reclaimed, at the latest by the idle timeout above.

Source connections are NOT governed here (``shared/source_pool.py``).
"""
from __future__ import annotations

from typing import Any


def internal_pool_kwargs(
    pool_size: int, settings: Any, *, total: int = 0,
) -> dict[str, Any]:
    """``create_async_engine`` pool arguments for a configured pool size.

    ``total`` (tenant pools only, 0 = off) clamps the number of connections
    this one pool keeps so a single tenant can never hold more than the
    service's whole tenant budget.
    """
    if pool_size <= 0:
        kwargs = {
            "pool_size": max(1, int(getattr(settings, "DB_POOL_RETAINED", 2))),
            "max_overflow": -1,
            "pool_use_lifo": True,
        }
    else:
        kwargs = {"pool_size": pool_size, "max_overflow": 0, "pool_use_lifo": True}
    if total > 0:
        kwargs["pool_size"] = min(kwargs["pool_size"], total)
    return kwargs


def tenant_engine_cache_limit(settings: Any) -> int:
    """How many tenant engines one process may cache.

    ``TENANT_ENGINE_CACHE_MAX``, lowered when ``TENANT_DB_POOL_TOTAL`` is set
    so that cached engines times the per-tenant kept size stays within it.
    """
    cache_max = int(settings.TENANT_ENGINE_CACHE_MAX)
    total = int(getattr(settings, "TENANT_DB_POOL_TOTAL", 0))
    if total <= 0:
        return cache_max
    kept = internal_pool_kwargs(
        int(settings.TENANT_DB_POOL_SIZE), settings, total=total,
    )["pool_size"]
    return max(1, min(cache_max, total // kept))


_IDLE_IN_TRANSACTION_MARGIN_SECONDS = 300


def idle_in_transaction_timeout_seconds(settings: Any) -> int:
    """Seconds an internal connection may sit idle inside a transaction (0 = off).

    Bug-13236: ``-1`` derives the bound from the source DDL timeout, the
    longest single source wait a metadata transaction may legitimately make,
    plus a margin; with unbounded DDL there is no safe value, so it is off.
    """
    from shared.config.ddl_timeout import get_ddl_timeout

    configured = int(getattr(settings, "DB_IDLE_IN_TRANSACTION_TIMEOUT_SECONDS", -1))
    if configured >= 0:
        return configured
    ddl = get_ddl_timeout()
    return ddl + _IDLE_IN_TRANSACTION_MARGIN_SECONDS if ddl > 0 else 0


def internal_server_settings(settings: Any, extra: dict[str, str] | None = None) -> dict[str, str]:
    """PostgreSQL session settings for an internal-database connection."""
    server_settings = dict(extra or {})
    ttl = int(getattr(settings, "DB_POOL_IDLE_TTL_SECONDS", 300))
    if ttl > 0:
        server_settings["idle_session_timeout"] = str(ttl * 1000)
    idle_in_transaction = idle_in_transaction_timeout_seconds(settings)
    if idle_in_transaction > 0:
        server_settings["idle_in_transaction_session_timeout"] = str(idle_in_transaction * 1000)
    return server_settings
