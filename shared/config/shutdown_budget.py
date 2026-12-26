"""Service shutdown timing: one grace period, then a forced close.

On the platform's stop signal every service:

1. stops accepting requests and lets in-flight ones finish for up to
   ``grace_seconds()`` (uvicorn ``--timeout-graceful-shutdown``), configured by
   ``TESSALLITE_SHUTDOWN_GRACE_SECONDS``;
2. flushes its source connection pools first (``shared.source_pool.close_all_pools``):
   idle connections close, and any still in use are force-terminated after
   ``POOL_FLUSH_SECONDS``;
3. runs its remaining cleanup best effort for at most ``CLEANUP_SECONDS``
   (``run_shutdown_cleanup``);
4. exits.

Steps 2 to 4 fit in ``AFTER_GRACE_SECONDS``. The platform must therefore wait at
least ``grace_seconds() + AFTER_GRACE_SECONDS`` before killing the process:
Docker Compose uses a fixed ``stop_grace_period`` above the largest allowed
grace. Cloud Run's stop window is fixed at about 10 s, so on Cloud Run (which
sets ``K_SERVICE`` in every service container) the largest accepted grace is
that window minus ``AFTER_GRACE_SECONDS``, whichever deploy path set it.

Stdlib only and silent at import: the Dockerfiles run this module as a
``python -m`` one-liner before anything else is configured.
"""
from __future__ import annotations

import asyncio
import os
import sys
from collections.abc import Awaitable, Callable

#: Operator setting: seconds in-flight requests may run after the stop signal.
GRACE_ENV_VAR = "TESSALLITE_SHUTDOWN_GRACE_SECONDS"
DEFAULT_GRACE_SECONDS = 30
MIN_GRACE_SECONDS = 1
#: Docker Compose's fixed ``stop_grace_period`` (120 s) minus AFTER_GRACE_SECONDS,
#: rounded down. A unit test pins the two together.
MAX_GRACE_SECONDS = 110
#: Pool flush, total: busy source connections get all but the last second,
#: then are terminated inside that second (``close_all_pools``).
POOL_FLUSH_SECONDS = 2
#: Remaining cleanup (JDBC listener, runtime database, DAX sessions).
CLEANUP_SECONDS = 2
#: Pool flush + cleanup + one second for process exit.
AFTER_GRACE_SECONDS = POOL_FLUSH_SECONDS + CLEANUP_SECONDS + 1
#: Cloud Run kills a container about 10 s after the stop signal; not configurable.
CLOUD_RUN_STOP_WINDOW_SECONDS = 10
#: Set by Cloud Run in every service container.
CLOUD_RUN_ENV_VAR = "K_SERVICE"


def max_grace_seconds() -> int:
    """The largest request grace the current platform's stop window allows."""
    if os.getenv(CLOUD_RUN_ENV_VAR):
        return CLOUD_RUN_STOP_WINDOW_SECONDS - AFTER_GRACE_SECONDS
    return MAX_GRACE_SECONDS


def grace_seconds(environ: dict[str, str] | None = None) -> int:
    """The configured request grace, clamped to the accepted range."""
    raw = ((os.environ if environ is None else environ).get(GRACE_ENV_VAR) or "").strip()
    if not raw:
        return min(DEFAULT_GRACE_SECONDS, max_grace_seconds())
    try:
        value = int(raw)
    except ValueError:
        return min(DEFAULT_GRACE_SECONDS, max_grace_seconds())
    return max(MIN_GRACE_SECONDS, min(value, max_grace_seconds()))


def grace_diagnostics() -> list[str]:
    """Why the configured grace was not used as written, if it was not."""
    raw = (os.getenv(GRACE_ENV_VAR) or "").strip()
    if not raw:
        return []
    try:
        value = int(raw)
    except ValueError:
        return [
            f"{GRACE_ENV_VAR}={raw!r} is not a whole number of seconds; using "
            f"{grace_seconds()}s. A deploy that left the placeholder "
            f"unsubstituted is the usual cause."
        ]
    limit = max_grace_seconds()
    if not MIN_GRACE_SECONDS <= value <= limit:
        reason = (
            f" (Cloud Run stops the container {CLOUD_RUN_STOP_WINDOW_SECONDS}s after "
            f"the stop signal; {AFTER_GRACE_SECONDS}s of that is shutdown cleanup)"
            if limit != MAX_GRACE_SECONDS else ""
        )
        return [
            f"{GRACE_ENV_VAR}={value} is outside {MIN_GRACE_SECONDS}-"
            f"{limit}s{reason}; using {grace_seconds()}s."
        ]
    return []


async def run_shutdown_cleanup(
    steps: list[tuple[str, Callable[[], Awaitable[object]]]],
    log,
) -> None:
    """Run cleanup steps in order, best effort, within one CLEANUP_SECONDS deadline.

    Called after the pool flush. A step that fails or overruns is logged and
    skipped; once the deadline passes the remaining steps are skipped too.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + CLEANUP_SECONDS
    for name, step in steps:
        remaining = deadline - loop.time()
        if remaining <= 0:
            log.warning("shutdown cleanup skipped %s: no time left", name)
            continue
        try:
            await asyncio.wait_for(step(), timeout=remaining)
        except asyncio.TimeoutError:
            log.warning("shutdown cleanup %s did not finish in time", name)
        except Exception:  # noqa: BLE001 - best effort by design
            log.warning("shutdown cleanup %s failed", name, exc_info=True)


def main(argv: list[str] | None = None) -> int:
    """Print the request grace for a container CMD; ``--check`` prints diagnostics.

    The value mode is used as ``$(... 2>/dev/null)``, so diagnostics go to
    stderr through the separate ``--check`` call that the CMD runs first.
    """
    args = list(sys.argv[1:] if argv is None else argv)
    if args and args[0] == "--check":
        for message in grace_diagnostics():
            print(f"ERROR: {message}", file=sys.stderr)
        return 0
    print(grace_seconds())
    return 0


if __name__ == "__main__":  # pragma: no cover - exercised via subprocess in tests
    raise SystemExit(main())
