"""
Gateway service — FastAPI (XMLA on 8080) + asyncio TCP (JDBC on 5433).

Startup sequence:
  1. FastAPI lifespan starts the asyncio TCP JDBC server in the background.
  2. Uvicorn runs the FastAPI app on port 8080 (XMLA/HTTP).
  3. On shutdown, the TCP server is gracefully closed.

Entry point: python -m src.main
"""
from __future__ import annotations

import asyncio
import logging
import os
import sys
from contextlib import asynccontextmanager

# Ensure our loggers write to stderr even when uvicorn overrides the root config.
# GATEWAY_LOG_LEVEL=DEBUG surfaces the XMLA request-type / auth-challenge traces
# needed to diagnose BI-client (MSOLAP/ADOMD) connection failures.
_LOG_LEVEL_NAME = os.getenv("GATEWAY_LOG_LEVEL", "INFO").upper()
logging.basicConfig(
    stream=sys.stderr,
    level=getattr(logging, _LOG_LEVEL_NAME, logging.INFO),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
if _LOG_LEVEL_NAME == "DEBUG":
    # Keep third-party wire chatter out of a DEBUG trace; only gateway loggers matter.
    for _noisy in ("httpx", "httpcore", "asyncio", "watchfiles", "urllib3"):
        logging.getLogger(_noisy).setLevel(logging.INFO)

from fastapi import FastAPI, Request, Response
from fastapi.middleware.cors import CORSMiddleware
import httpx

from shared.config.bootstrap import refresh_system_snapshot
from shared.config.settings import get_settings
from shared.gateway_liveness import probe_jdbc_accept_loop_async
from shared.db.session import TenantRequestSessionMiddleware
from shared.metrics import (
    JDBC_LISTENER_UP,
    JDBC_WATCHDOG_UP,
    PrometheusMiddleware,
    metrics_response,
)
from src.dax.auth_basic import BasicAuthMiddleware
from src.dax.xmla_server import router as xmla_router
from src.jdbc.liveness_watchdog import (
    run_jdbc_liveness_watchdog,
    seed_exit_counter_from_disk,
    watchdog_state_path,
)
from src.jdbc.server import start_jdbc_server, wait_for_jdbc_sessions
from src.stop_signal import StopSignal

logger = logging.getLogger(__name__)
settings = get_settings()


async def _jdbc_serve(server: asyncio.Server) -> None:
    """Hold the JDBC listener's task until it closes; log any unexpected crash.

    ``asyncio.start_server`` already accepts connections. ``serve_forever`` is
    not used: the ``close()`` that stops new JDBC connections at shutdown
    cancels it, and from Python 3.13 its cancellation closes every open client
    connection, cutting the sessions the shutdown grace is for (Bug-8438,
    Bug-18666).
    """
    try:
        await server.wait_closed()
    except Exception as exc:
        logger.error("JDBC server crashed: %s", exc, exc_info=True)


# DR2-07/DR3I-06: module-global handle so the chaos-test endpoint (registered
# only when GATEWAY_ALLOW_CHAOS_TESTING=1) can close the accept loop's
# listening socket specifically, leaving the rest of the event loop --
# including the watchdog's own probe task -- running. Set during lifespan
# startup, mirroring the `_scheduler` global pattern already used by the
# scheduler/optimizer services for their own admin-triggered actions.
_jdbc_server: asyncio.Server | None = None




@asynccontextmanager
async def lifespan(app: FastAPI):
    await refresh_system_snapshot(service="gateway")
    from src.dax.windows_auth import tls_server_endpoint

    # Capture the listener's public TLS identity once. Client headers cannot
    # supply it, and replacing a file does not reconfigure an active listener.
    app.state.tls_server_endpoint = (
        tls_server_endpoint(settings.GATEWAY_SSL_CERT_FILE)
        if settings.GATEWAY_XMLA_TLS_ENABLED else None
    )

    # Bug-9834 (review F3): carry the exit tally recorded by previous
    # incarnations into this process's counter. Without it the Prometheus series
    # resets to zero on every watchdog restart and ``increase()`` can stay flat
    # through any number of wedges, so the recurrence alert never fires — the
    # exact detection gap this issue exists to close.
    #
    # Seeded HERE, before the listener is attempted, and unconditionally. It
    # used to happen inside the watchdog branch, which is only reached when the
    # listener started AND the watchdog is enabled. That is precisely backwards
    # for the case that matters most: a gateway that self-restarted over a dead
    # accept loop and then could not bind on the way back would report a tally
    # of zero, so the alert for "the restart did not recover it" had nothing to
    # correlate against. The tally is a fact about this container, not about
    # whether the watchdog happens to be switched on.
    _prior_exits = seed_exit_counter_from_disk()
    if _prior_exits:
        logger.warning(
            "This gateway has self-restarted over a dead JDBC accept loop "
            "%d time(s) previously (tally at %s). A recurring wedge is "
            "masked by the restart — see Bug-8533.",
            _prior_exits, watchdog_state_path(),
        )

    # The XMLA session file is recovered, and cleaned on disk, before any
    # listener opens rather than on the first XMLA request. When the cleaned
    # file cannot be written this raises and the gateway does not start, so a
    # plaintext token is never left behind a serving gateway.
    # ``stop_session_store`` below ends it.
    from src.dax.session_store import start as start_session_store
    await start_session_store()

    # Start JDBC TCP server as a background asyncio task
    global _jdbc_server
    stop_signal = StopSignal()

    def _stop_accepting_jdbc() -> None:
        if jdbc_server:
            JDBC_LISTENER_UP.set(0)
            jdbc_server.close()

    def _on_stop_signal() -> None:
        # The watchdog would read the deliberately closed listener as a wedge
        # and hard-exit the process in the middle of the grace.
        if watchdog_task:
            watchdog_task.cancel()
        _stop_accepting_jdbc()

    try:
        jdbc_server = await start_jdbc_server()
        _jdbc_server = jdbc_server
        jdbc_task = asyncio.create_task(_jdbc_serve(jdbc_server))
        JDBC_LISTENER_UP.set(1)
        # On the stop signal, stop accepting JDBC connections at once; open
        # sessions get the rest of the grace in the shutdown below.
        stop_signal.watch(asyncio.get_running_loop(), _on_stop_signal)
        logger.info(
            "Gateway started — XMLA on :%d, JDBC on :%d",
            settings.XMLA_PORT,
            settings.JDBC_PORT,
        )
    except Exception as exc:
        # The gateway keeps serving HTTP, so nothing else about this process
        # looks wrong. Without the gauge below this is the silent failure: no
        # listener to probe, so no probe failure and no watchdog exit ever
        # appears, and a restart would not help because the bind is what failed.
        logger.error("Failed to start JDBC server: %s", exc, exc_info=True)
        JDBC_LISTENER_UP.set(0)
        jdbc_server = None
        jdbc_task = None

    # Bug-8533 auto-recovery half. /health telling the truth (Bug-8974) does not
    # restart anything: Compose's `restart: unless-stopped` acts on process EXIT,
    # not on health, and the GCP db-vm gateway has no healthcheck at all. The
    # watchdog re-probes the accept loop on an interval and exits non-zero after
    # three CONSECUTIVE failures so the restart policy recycles the container.
    # Started only when the listener actually started -- there is nothing to
    # watch otherwise, and a listener that never bound is not fixed by a restart.
    # Gated on the /health probe switch too, so turning the probe off on a
    # deployment that does not serve JDBC turns this off with it rather than
    # leaving half the mechanism running.
    watchdog_task = None
    if (
        jdbc_server is not None
        and settings.GATEWAY_JDBC_WATCHDOG_ENABLED
        and settings.GATEWAY_HEALTH_JDBC_PROBE_ENABLED
    ):
        watchdog_task = asyncio.create_task(
            run_jdbc_liveness_watchdog(
                "127.0.0.1",
                settings.JDBC_PORT,
                interval_seconds=settings.GATEWAY_JDBC_WATCHDOG_INTERVAL_SECONDS,
                failure_limit=settings.GATEWAY_JDBC_WATCHDOG_FAILURE_LIMIT,
                probe_timeout_seconds=(
                    settings.GATEWAY_HEALTH_JDBC_PROBE_TIMEOUT_SECONDS
                ),
            )
        )
        JDBC_WATCHDOG_UP.set(1)
        logger.info(
            "JDBC liveness watchdog started — probing :%d every %ss, exiting "
            "after %d consecutive failures",
            settings.JDBC_PORT,
            settings.GATEWAY_JDBC_WATCHDOG_INTERVAL_SECONDS,
            settings.GATEWAY_JDBC_WATCHDOG_FAILURE_LIMIT,
        )
    else:
        # Serving JDBC with no auto-recovery, or not serving it at all. Either
        # way, say so rather than leaving the series absent — an absent series
        # and a healthy one are indistinguishable to an alert that only tests
        # for zero.
        JDBC_WATCHDOG_UP.set(0)

    yield

    # The watchdog is cancelled FIRST, before any listener teardown below. A
    # deliberate shutdown closes the accept loop, which is indistinguishable to
    # the probe from the wedge this watchdog exists to catch -- leaving it
    # running would let an orderly stop trigger a non-zero exit and a restart.
    if watchdog_task:
        JDBC_WATCHDOG_UP.set(0)
        watchdog_task.cancel()
        try:
            await watchdog_task
        except asyncio.CancelledError:
            pass
        except Exception:
            # The watchdog died on its own before shutdown, so this gateway had
            # no auto-recovery for the rest of its life. Say so -- a silently
            # dead watchdog is the failure mode that makes a watchdog worse than
            # none, because it is believed.
            logger.warning(
                "JDBC liveness watchdog ended with an error before shutdown; "
                "this gateway had no JDBC auto-recovery from that point on",
                exc_info=True,
            )

    # Shutdown (shared/config/shutdown_budget.py). uvicorn has given HTTP
    # requests the grace; JDBC sessions get what is left of the same grace,
    # counted from the stop signal. Then the source pools are flushed first, and
    # the DAX session save and JDBC task stop run best effort.
    from shared.source_pool import close_all_pools
    from shared.config.shutdown_budget import grace_seconds, run_shutdown_cleanup
    from src.dax.session_store import stop as stop_session_store

    stop_signal.restore()
    if jdbc_server:
        _stop_accepting_jdbc()
        if not await wait_for_jdbc_sessions(stop_signal.seconds_left(grace_seconds())):
            logger.warning(
                "JDBC sessions still open at the end of the shutdown grace; "
                "their source connections are closed now")

    await close_all_pools()

    async def _stop_jdbc_listener() -> None:
        if jdbc_task:
            jdbc_task.cancel()
            try:
                await jdbc_task
            except asyncio.CancelledError:
                pass

    await run_shutdown_cleanup(
        [("DAX session store", stop_session_store), ("JDBC listener task", _stop_jdbc_listener)],
        logger,
    )
    logger.info("Gateway stopped")


app = FastAPI(
    title="Tessallite Gateway",
    description=(
        "JDBC (PostgreSQL wire protocol, port 5433) and "
        "DAX/XMLA-over-HTTP (port 8080) gateway for Tessallite."
    ),
    version="0.5.0",
    lifespan=lifespan,
)

# Expert Directive: Enforce Basic auth for Excel XMLA handshake
# Register first so ownership starts in the route task, inside BaseHTTPMiddleware.
app.add_middleware(TenantRequestSessionMiddleware)
app.add_middleware(BasicAuthMiddleware)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.CORS_ORIGINS.split(","),
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "Accept", "Accept-Language", "X-CSRF-Token", "SOAPAction"],
)
from shared.auth.csrf import CSRFMiddleware
app.add_middleware(CSRFMiddleware)
app.add_middleware(PrometheusMiddleware, service_name="gateway")
# Bug-9127: outermost, so the router call's X-Tessallite-Gateway-Elapsed-Ms
# covers the whole gateway request, including Basic auth.
from src.request_timing import GatewayRequestTimingMiddleware
app.add_middleware(GatewayRequestTimingMiddleware)

app.include_router(xmla_router, prefix="/api/v1")
app.include_router(xmla_router)


async def _probe_direct_dependency(
    client: httpx.AsyncClient,
    name: str,
    base_url: str,
) -> tuple[str, bool, str]:
    """Probe one configured gateway dependency exactly one hop deep."""
    url = f"{base_url.rstrip('/')}/readiness"
    try:
        reply = await client.get(url)
    except Exception as exc:  # noqa: BLE001 — readiness must never raise
        return name, False, type(exc).__name__
    if 200 <= reply.status_code < 300:
        return name, True, "ok"
    return name, False, f"HTTP {reply.status_code}"


async def _direct_dependencies_ready() -> dict[str, tuple[bool, str]]:
    """Check only the gateway's direct model and query-router dependencies."""
    timeout = httpx.Timeout(settings.READINESS_PROBE_TIMEOUT_SECONDS)
    async with httpx.AsyncClient(timeout=timeout, follow_redirects=False) as client:
        results = await asyncio.gather(
            _probe_direct_dependency(client, "model-service", settings.MODEL_SERVICE_URL),
            _probe_direct_dependency(client, "query-router", settings.QUERY_ROUTER_URL),
        )
    return {name: (ready, detail) for name, ready, detail in results}


async def _jdbc_readiness() -> tuple[bool | None, str]:
    """Probe JDBC concurrently with HTTP peers without inventing a cascade."""
    if not settings.GATEWAY_HEALTH_JDBC_PROBE_ENABLED:
        return None, "disabled"
    return await probe_jdbc_accept_loop_async(
        "127.0.0.1",
        settings.JDBC_PORT,
        timeout=settings.GATEWAY_HEALTH_JDBC_PROBE_TIMEOUT_SECONDS,
    )


@app.get("/liveness")
async def liveness() -> dict:
    """Process liveness only; it never depends on JDBC or peer services."""
    return {"status": "ok", "service": "gateway"}


@app.get("/readiness")
async def readiness(response: Response) -> dict:
    """Bounded gateway readiness for JDBC and its direct HTTP dependencies.

    The gateway checks model-service and query-router one hop deep. Those
    services check only their own metadata database, so this endpoint cannot
    form a recursive dependency cascade.
    """
    body: dict = {"status": "ok", "service": "gateway", "dependencies": {}}
    jdbc_result, dependencies = await asyncio.gather(
        _jdbc_readiness(), _direct_dependencies_ready()
    )
    jdbc_ready, jdbc_detail = jdbc_result
    if jdbc_ready is not None:
        body["jdbc_listening"] = jdbc_ready
        body["dependencies"]["jdbc"] = jdbc_detail if jdbc_ready else "unavailable"
        if not jdbc_ready:
            body["status"] = "degraded"
    else:
        body["jdbc_listening"] = None
        body["dependencies"]["jdbc"] = "unproven"
        body["status"] = "degraded"

    for name, (ready, detail) in dependencies.items():
        body["dependencies"][name] = detail if ready else "unavailable"
        if not ready:
            body["status"] = "degraded"

    if body["status"] != "ok":
        response.status_code = 503
        logger.error("Gateway /readiness DEGRADED: %s", body["dependencies"])
    return body


@app.get("/metrics", include_in_schema=False)
async def prometheus_metrics(request: Request):
    return metrics_response(request)


@app.get("/health")
async def health(response: Response) -> dict:
    """Liveness for BOTH surfaces this service serves, not just the HTTP one.

    Bug-8974: this endpoint answering 200 used to mean only "uvicorn is
    running". The gateway also serves the JDBC wire protocol on a separate TCP
    port, and that listener can be bound-but-not-accepting — a TCP connect
    completes in the kernel listen backlog with or without a live accept loop,
    so every probe in the estate reported healthy while BI clients hung. Nine
    probe owners each rolled their own TCP-connect check and all nine shared
    the blind spot; fixing them one at a time is the "fixed caller A only"
    defect. So the PRODUCER answers the question once, here, and every consumer
    of /health inherits the truth — including the Helm chart, whose gateway
    probes are httpGet on this path and therefore could not have been fixed any
    other way.

    The proof is a credential-free loopback PostgreSQL SSLRequest exchange. It
    deliberately does NOT run a query: a query needs auth via model-service, so
    a model-service blip would mark the GATEWAY unhealthy and (under Kubernetes)
    restart it — turning someone else's outage into a gateway restart loop.
    ``/readiness`` is the separate dependency-aware contract. It checks the
    gateway's direct model-service and query-router dependencies without
    changing this JDBC liveness endpoint.
    """
    body: dict = {
        "status": "ok",
        "service": "gateway",
        "xmla_port": settings.XMLA_PORT,
        "jdbc_port": settings.JDBC_PORT,
    }
    if not settings.GATEWAY_HEALTH_JDBC_PROBE_ENABLED:
        body["jdbc_listening"] = None
        body["jdbc_detail"] = "JDBC liveness probe disabled by configuration"
        return body

    alive, detail = await probe_jdbc_accept_loop_async(
        "127.0.0.1",
        settings.JDBC_PORT,
        timeout=settings.GATEWAY_HEALTH_JDBC_PROBE_TIMEOUT_SECONDS,
    )
    body["jdbc_listening"] = alive
    body["jdbc_detail"] = detail
    if not alive:
        # 503, not 200-with-a-flag: a healthcheck, a Kubernetes livenessProbe
        # and a deploy gate all act on the STATUS CODE. Reporting the failure
        # only in the body would leave the estate exactly as blind as before.
        body["status"] = "degraded"
        response.status_code = 503
        logger.error(
            "Gateway /health reporting DEGRADED — the JDBC accept loop is not "
            "answering on port %d: %s", settings.JDBC_PORT, detail,
        )
    return body


if settings.GATEWAY_ALLOW_CHAOS_TESTING:
    # DR2-07/DR3I-06 (investor Demo RC): this route is only REGISTERED — it
    # does not exist as an app.routes entry at all — when
    # GATEWAY_ALLOW_CHAOS_TESTING=1 is explicitly set. Zero attack surface in
    # any deployment that has not opted in.
    from shared.auth.middleware import CurrentUser, require_system_admin
    from fastapi import Depends

    @app.post("/admin/chaos/close-jdbc-listener", include_in_schema=False)
    async def _chaos_close_jdbc_listener(
        current_user: CurrentUser = Depends(require_system_admin),
    ) -> dict:
        """Close the JDBC accept loop's listening socket ONLY.

        Reproduces Bug-8533's actual failure shape for a live fault-injection
        proof: the accept loop stops accepting NEW connections while the rest
        of this process — including the liveness watchdog's own probe task,
        started separately in `lifespan` — keeps running untouched. A full
        process kill (`docker kill`) is NOT a substitute: Docker's ordinary
        `restart: unless-stopped` policy recovers from that regardless of
        whether the watchdog exists, so it would "pass" even if the watchdog
        code were removed entirely. This is the one thing that actually
        exercises the watchdog's own probe-and-exit mechanism end to end.

        Irreversible for this process: once closed, the only recovery is the
        watchdog detecting three consecutive probe failures and exiting so
        the container's restart policy recycles it — which is the exact
        mechanism this endpoint exists to prove.
        """
        global _jdbc_server
        if _jdbc_server is None:
            return {"status": "no-op", "detail": "JDBC server was not running"}
        logger.warning(
            "[CHAOS TEST] closing JDBC accept loop on demand (GATEWAY_ALLOW_CHAOS_TESTING) "
            "— recovery depends on the liveness watchdog now"
        )
        _jdbc_server.close()
        return {"status": "closed", "detail": "JDBC accept loop closed; watchdog recovery expected"}


# ---------------------------------------------------------------------------
# Module entry point — launched via: python -m src.main
# ---------------------------------------------------------------------------

def build_uvicorn_kwargs() -> dict:
    """The arguments this service starts uvicorn with (module-level so a test
    can assert the values)."""
    from shared.config.shutdown_budget import grace_seconds

    kwargs: dict = {
        "host": "0.0.0.0",
        "port": settings.XMLA_PORT,
        "log_level": "info",
        "proxy_headers": False,  # XMLA authenticates the actual proxy peer itself.
        # Without this bound uvicorn waits for in-flight requests forever and
        # the lifespan shutdown that flushes the source pools never runs.
        "timeout_graceful_shutdown": grace_seconds(),
    }

    # Serve XMLA/HTTP over TLS when exposed directly to BI clients (e.g. the
    # GCP VM gateway publishes 8080 to the public internet). Reuses the same
    # cert/key as the JDBC listener.
    if settings.GATEWAY_XMLA_TLS_ENABLED:
        cert = settings.GATEWAY_SSL_CERT_FILE
        key = settings.GATEWAY_SSL_KEY_FILE
        if not cert or not key:
            raise RuntimeError(
                "GATEWAY_XMLA_TLS_ENABLED=True but GATEWAY_SSL_CERT_FILE / "
                "GATEWAY_SSL_KEY_FILE are not set"
            )
        kwargs["ssl_certfile"] = cert
        kwargs["ssl_keyfile"] = key
        logger.info("XMLA SSL/TLS enabled (cert=%s)", cert)
    return kwargs


if __name__ == "__main__":
    import uvicorn

    from shared.config.shutdown_budget import grace_diagnostics

    # This entrypoint does not run the Dockerfile CMD's `--check`, so it reports
    # a misconfigured shutdown grace itself.
    for message in grace_diagnostics():
        logger.error("%s", message)

    uvicorn_kwargs = build_uvicorn_kwargs()

    uvicorn.run("src.main:app", **uvicorn_kwargs)
