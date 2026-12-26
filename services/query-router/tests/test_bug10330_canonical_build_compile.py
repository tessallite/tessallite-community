"""Bug-10330: aggregate builds compile in canonical PostgreSQL; the SQL is translated
once, with sqlglot, only when it is sent to a database (owner design)."""
from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from src.api import routes
from src.api.query_contracts import GovernedQueryPreparation

from conftest import make_dimension, make_measure
from test_query_flow import _bind
from test_row_security_routing import _db_returning

pytestmark = pytest.mark.integration


async def _source_sql(render_dialect=None):
    """Route a BigQuery-source model's query; return the decision and the dialect
    the SQL writer was asked for."""
    from src.routing import router as router_mod

    m = make_measure("revenue")
    d = make_dimension("region_code")
    bq = _bind("SELECT region_code, SUM(revenue) FROM sales GROUP BY region_code", [m], [d])
    writer = AsyncMock(return_value="SELECT 1")
    with patch.object(router_mod, "resolve_target_dialect_for_bound",
                      new=AsyncMock(return_value="bigquery")), \
         patch.object(router_mod, "rewrite_for_source", new=writer):
        preparation = GovernedQueryPreparation(
            logical_query=bq.logical_query, bound=bq, persona=None,
            field_compatibility=None, compiled_rls=None, rls_policy_hash="",
        )
        decision = await routes._route_prepared_query(
            preparation, routes.ExecuteRequest(model_id="model-1", raw_query=bq.logical_query.raw_query,
                force_route="source", canonical_sql=render_dialect == "postgres"),
            _db_returning([]), principal=None, user_identity="test", tenant_id="test", read_only=True,
        )
    return decision, writer.call_args.kwargs["target_dialect"]


async def test_a_bigquery_model_renders_bigquery_by_default():
    decision, written_in = await _source_sql()
    assert written_in == "bigquery" and decision.target_dialect == "bigquery"


async def test_canonical_output_is_postgresql_for_a_bigquery_model():
    decision, written_in = await _source_sql(render_dialect="postgres")
    assert written_in == "postgres" and decision.target_dialect == "postgres"


async def test_aggregate_builds_ask_for_canonical_sql():
    import shared.named_query.compilation as nq
    from shared.semantic import aggregate_model_query as amq

    seen = {}

    async def _compile(model_id, sql, token, *, canonical_sql=False, include_hidden=None, return_data=False):
        seen["canonical"] = canonical_sql
        seen["include_hidden"] = include_hidden
        return {"rewritten_query": "SELECT 1"} if return_data else "SELECT 1"

    with patch.object(nq, "compile_named_query_sql", new=_compile):
        await amq._compile_build_query("m", "SELECT 1", "t")
    assert seen["canonical"] is True
    # Bug-11708: an aggregate build is Tessallite's own work and names hidden
    # source columns, so it asks the router to bind them.
    assert seen["include_hidden"] is True
