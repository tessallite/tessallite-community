"""Bug-9127: QueryLog.response_ms is the measured end-to-end response time.

``execution_ms`` is the router's route execution time and is the 0 sentinel on
a cache hit. The contract guarded here, through the real ASGI middleware and
the real ``log_query`` writer:

- a live route AND a cache hit both carry a nonzero ``response_ms`` that
  includes the gateway's elapsed time from ``X-Tessallite-Gateway-Elapsed-Ms``;
- ``execution_ms`` stays separately represented (35 live, 0 cache hit);
- the time the caller waits for a replacement confirmation is part of
  ``response_ms`` and never part of the serving route's ``execution_ms``;
- outside a timed request no number is fabricated (``response_ms`` is None).
"""
from __future__ import annotations

import asyncio
import uuid
from types import SimpleNamespace

import httpx
import pytest
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route

from shared.config.settings import get_settings
from src.logging.query_logger import log_query
from src.logging.request_timing import (
    RequestTimingMiddleware,
    current_response_ms,
    parse_gateway_elapsed_ms,
)


class _CaptureDB:
    def __init__(self) -> None:
        self.added: list = []

    def add(self, obj) -> None:
        self.added.append(obj)

    async def flush(self) -> None:
        return None

    async def commit(self) -> None:
        return None

    async def execute(self, *_a, **_k):
        raise AssertionError("no extra statements expected for an aggregate route")


def _bound():
    lq = SimpleNamespace(
        protocol="jdbc",
        raw_query="SELECT region, SUM(sales) FROM m GROUP BY region",
        query_fingerprint="fp-9127",
        select_expressions=[],
        select_star=False,
        grain=["region"],
        requested_measures=["sales"],
        requested_dimensions=["region"],
        filters=[],
        order_by=[],
        limit=None,
        offset=None,
    )
    return SimpleNamespace(
        model=SimpleNamespace(id=uuid.uuid4()),
        logical_query=lq,
        resolved_dimensions=[],
        resolved_measures=[],
        resolved_filters=[],
    )


def _decision():
    return SimpleNamespace(
        route_type="aggregate",
        aggregate_id=str(uuid.uuid4()),
        pocket_id=None,
        rewritten_query="SELECT region, sales FROM agg_t",
        reason="aggregate hit",
        admitted_generation=None,
    )


def _query_log(db: _CaptureDB):
    from shared.db.models import QueryLog

    rows = [o for o in db.added if isinstance(o, QueryLog)]
    assert len(rows) == 1
    return rows[0]


def _app(db_by_kind: dict[str, _CaptureDB]):
    async def endpoint(request):
        kind = request.path_params["kind"]
        # A little router work, so the router's own wall time is nonzero too.
        await asyncio.sleep(0.02)
        await log_query(
            db=db_by_kind[kind],
            bound_query=_bound(),
            decision=_decision(),
            execution_ms=35 if kind == "live" else 0,
            rows_returned=3,
            bytes_processed=10 if kind == "live" else 0,
            cache_status="cache_hit" if kind == "cache" else None,
        )
        return JSONResponse({"ok": True})

    app = Starlette(routes=[Route("/q/{kind}", endpoint, methods=["POST"])])
    app.add_middleware(RequestTimingMiddleware)
    return app


@pytest.mark.asyncio
async def test_live_route_and_cache_hit_both_record_gateway_inclusive_response_time():
    dbs = {"live": _CaptureDB(), "cache": _CaptureDB()}
    transport = httpx.ASGITransport(app=_app(dbs))
    async with httpx.AsyncClient(transport=transport, base_url="http://router") as client:
        for kind in ("live", "cache"):
            resp = await client.post(
                f"/q/{kind}", headers={"X-Tessallite-Gateway-Elapsed-Ms": "150"}
            )
            assert resp.status_code == 200

    live = _query_log(dbs["live"])
    cache = _query_log(dbs["cache"])
    # Both rows carry real, nonzero, gateway-inclusive wall time ...
    assert live.response_ms is not None and live.response_ms >= 150 + 20
    assert cache.response_ms is not None and cache.response_ms >= 150 + 20
    # ... while route execution stays separately represented.
    assert live.execution_ms == 35
    assert cache.execution_ms == 0
    assert cache.cache_status == "cache_hit"


@pytest.mark.asyncio
async def test_direct_router_call_without_gateway_header_still_measures_router_time():
    dbs = {"live": _CaptureDB()}
    transport = httpx.ASGITransport(app=_app(dbs))
    async with httpx.AsyncClient(transport=transport, base_url="http://router") as client:
        assert (await client.post("/q/live")).status_code == 200
    row = _query_log(dbs["live"])
    assert row.response_ms is not None and row.response_ms >= 20


@pytest.mark.asyncio
async def test_no_response_time_is_fabricated_outside_a_timed_request():
    db = _CaptureDB()
    assert current_response_ms() is None
    await log_query(
        db=db, bound_query=_bound(), decision=_decision(),
        execution_ms=5, rows_returned=1, bytes_processed=1,
    )
    assert _query_log(db).response_ms is None


@pytest.mark.parametrize(
    "raw, expected",
    [(None, 0), ("", 0), ("abc", 0), ("-5", 0), ("42", 42), ("42.9", 42),
     ("inf", 0), ("1e999", 0), ("125", 125), ("99999999999", 125)],
)
def test_gateway_header_is_parsed_defensively(raw, expected, monkeypatch):
    monkeypatch.setattr(get_settings(), "QUERY_ROUTER_MAX_GATEWAY_ELAPSED_MS", 125)
    assert parse_gateway_elapsed_ms(raw) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("rules", [None, [{"rule_id": "policy", "dimension_path": "sales.region"}]])
async def test_query_log_carries_the_routers_decision_facts(rules):
    """O10-R1-05: the three facts the optimizer values queries from are written
    from the real RouteDecision and the logical query's fact group. The route
    trace keeps the miss's reason codes and missing filter columns."""
    from src.ir.logical_query import RouteDecision

    bound = _bound()
    bound.logical_query.composed_fact_group_id = "fg-sales"
    decision = RouteDecision(
        route_type="source", rewritten_query="SELECT 1", reason="no aggregate",
        security_rules_applied=rules,
        required_grain=["country", "region"], requires_exact_grain=True,
        grouped_grain=["country"], required_statistics=[("amount", "count_distinct")],
        aggregate_skipped_reasons=["grain_missing"], filter_columns_missing=["country"],
    )
    db = _CaptureDB()
    await log_query(
        db=db, bound_query=bound, decision=decision,
        execution_ms=40, rows_returned=2, bytes_processed=0,
    )
    row = _query_log(db)
    assert row.required_grain == ["country", "region"]
    assert row.requires_exact_grain is True
    assert row.fact_group_id == "fg-sales"

    binding = next(r.detail for r in db.added if getattr(r, "route_stage", None) == "bind")
    assert row.security_rules_applied == rules
    assert binding["row_security_rule_count"] == len(rules or [])
    assert binding["grouped_grain"] == ["country"]
    assert binding["required_statistics"] == [("amount", "count_distinct")]
    assert binding["resolved_measures"] == [m.name for m in bound.resolved_measures]

    route = next(r.detail for r in db.added if getattr(r, "route_stage", None) == "route")
    assert route["aggregate_skipped_reasons"] == ["grain_missing"]
    assert route["filter_columns_missing"] == ["country"]
