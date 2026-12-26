"""Bug-9877 — a named set is visible to a persona IFF it binds for that persona.

Audit rows A18/A19/A20/A39 (docs/execution/execution_persona-layering-audit.md).
Before this fix, ``_named_set_visible_to_persona`` compared bracket tokens of
the stored MDX against the persona's DIMENSION allow-list only: the ranking
measure inside ``TopCount(...)`` never entered the decision, and a token the
scan could not resolve was left VISIBLE (fail-open). These tests assert the
replacement contract:

* the query the decision is delegated to NAMES every dimension and measure the
  set references, so the persona gate can refuse on either;
* the verdict is exactly that query's bind result, in both directions;
* an unresolvable reference hides the set (fail closed);
* a persona-free caller is never probed and keeps seeing everything.
"""
from __future__ import annotations

import gc
import tracemalloc
import types
import uuid

import pytest

from src.api.named_set_visibility import (
    ModelSurface,
    build_probe_for_named_set,
    named_set_binds_for_persona,
)


MODEL_ID = uuid.uuid4()
MODEL_SLUG = "modely"


@pytest.mark.asyncio
async def test_large_expressions_do_not_accumulate_between_catalogue_reads(monkeypatch):
    from src.api.named_sets import _persona_visible_named_sets

    async def binds(**_query):
        return True

    monkeypatch.setattr("src.api.named_set_visibility.probe_binds", binds)
    model = types.SimpleNamespace(id=MODEL_ID, slug=MODEL_SLUG, deployed_version_id=None)

    async def read_catalogue(names, comment):
        rows = [
            types.SimpleNamespace(
                id=uuid.uuid4(), name=str(name), list_type="advanced_mdx",
                expression=f"{{[customer].[customer].Members}} /* {name} {comment} */",
                dimensions=None, builder_definition=None,
            )
            for name in names
        ]
        visible, hidden = await _persona_visible_named_sets(
            None, rows, model=model, persona=None, bearer="token",
            surface=_surface(), definitions=rows,
        )
        assert visible == rows and not hidden

    await read_catalogue(range(1), "")
    gc.collect()
    tracemalloc.start()
    try:
        before = tracemalloc.get_traced_memory()[0]
        for batch in range(3):
            await read_catalogue(range(batch * 8, (batch + 1) * 8), "é" * 24_000)
        # Measure allocations still reachable after normal cyclic collection.
        gc.collect()
        retained = tracemalloc.get_traced_memory()[0] - before
        assert retained < 256 * 1024, f"Catalogue accumulated {retained:,} bytes across reads"
    finally:
        tracemalloc.stop()


def _surface() -> ModelSurface:
    return ModelSurface(
        dimensions={"customer": "customer", "region": "region"},
        measures={
            "transaction_amount": ("transaction_amount", "sum"),
            "order_count": ("order_count", "count"),
        },
    )


def _topn_set(measure: str = "transaction_amount"):
    return types.SimpleNamespace(
        id=uuid.uuid4(),
        expression=(
            f"TopCount([customer].[customer].Members, 5, [Measures].[{measure}])"
        ),
        dimensions="customer",
        builder_definition={
            "type": "topN", "entity": "customer",
            "measure": measure, "count": 5, "direction": "top",
        },
    )


def _persona(bypass: bool = False):
    return types.SimpleNamespace(id=uuid.uuid4(), bypass_row_security=bypass)


class TestProbeNamesEveryReference:
    def test_bug9877_probe_names_the_ranking_measure_and_the_entity(self):
        """The measure the old scan ignored is IN the query the gate sees."""
        sql = build_probe_for_named_set(_topn_set(), _surface(), MODEL_SLUG)
        assert sql is not None
        assert "transaction_amount" in sql
        assert "customer" in sql
        assert MODEL_SLUG in sql

    def test_bug9877_probe_reads_the_raw_mdx_when_there_is_no_builder(self):
        ns = types.SimpleNamespace(
            id=uuid.uuid4(),
            expression="TopCount([region].Members, 3, [Measures].[order_count])",
            dimensions=None,
            builder_definition=None,
        )
        sql = build_probe_for_named_set(ns, _surface(), MODEL_SLUG)
        assert sql is not None
        assert "region" in sql
        assert "order_count" in sql

    def test_bug9877_unresolvable_reference_produces_no_probe(self):
        """Fail CLOSED: the old scan left this set visible."""
        ns = types.SimpleNamespace(
            id=uuid.uuid4(),
            expression="TopCount([not_a_dimension].Members, 5, [Measures].[nope])",
            dimensions=None,
            builder_definition=None,
        )
        assert build_probe_for_named_set(ns, _surface(), MODEL_SLUG) is None


class TestVisibleIffBinds:
    @pytest.mark.asyncio
    async def test_bug9877_persona_without_the_ranking_measure_cannot_see_it(
        self, monkeypatch,
    ):
        calls: list[str] = []

        async def _refuse(*, model_id, sql, persona_id, bearer, timeout_s=15.0):
            calls.append(sql)
            return False

        monkeypatch.setattr(
            "src.api.named_set_visibility.probe_binds", _refuse,
        )
        visible = await named_set_binds_for_persona(
            _topn_set(),
            model_id=MODEL_ID, model_slug=MODEL_SLUG,
            surface=_surface(), persona=_persona(), bearer="t",
        )
        assert visible is False
        # The refusal was decided on a query that names the measure.
        assert calls and "transaction_amount" in calls[0]

    @pytest.mark.asyncio
    async def test_bug9877_persona_with_the_measure_can_see_it(self, monkeypatch):
        async def _allow(*, model_id, sql, persona_id, bearer, timeout_s=15.0):
            return True

        monkeypatch.setattr(
            "src.api.named_set_visibility.probe_binds", _allow,
        )
        visible = await named_set_binds_for_persona(
            _topn_set(),
            model_id=MODEL_ID, model_slug=MODEL_SLUG,
            surface=_surface(), persona=_persona(), bearer="t",
        )
        assert visible is True

    @pytest.mark.asyncio
    async def test_bug9877_unresolvable_token_hides_without_probing(
        self, monkeypatch,
    ):
        async def _explode(**_kwargs):
            raise AssertionError("an unresolvable set must never be probed")

        monkeypatch.setattr(
            "src.api.named_set_visibility.probe_binds", _explode,
        )
        ns = types.SimpleNamespace(
            id=uuid.uuid4(),
            expression="{ [ghost_dimension].[ghost].&[x] }",
            dimensions=None,
            builder_definition=None,
        )
        visible = await named_set_binds_for_persona(
            ns,
            model_id=MODEL_ID, model_slug=MODEL_SLUG,
            surface=_surface(), persona=_persona(), bearer="t",
        )
        assert visible is False

    @pytest.mark.asyncio
    async def test_named_set_verdict_rebinds_after_policy_tightens(
        self, monkeypatch,
    ):
        seen: list[str] = []
        allowed = True

        async def _probe(*, model_id, sql, persona_id, bearer, timeout_s=15.0):
            seen.append(persona_id)
            return allowed

        monkeypatch.setattr(
            "src.api.named_set_visibility.probe_binds", _probe,
        )
        ns = _topn_set()
        persona = _persona()
        assert await named_set_binds_for_persona(
            ns, model_id=MODEL_ID, model_slug=MODEL_SLUG,
            surface=_surface(), persona=persona, bearer="t",
        )
        allowed = False
        assert not await named_set_binds_for_persona(
            ns, model_id=MODEL_ID, model_slug=MODEL_SLUG,
            surface=_surface(), persona=persona, bearer="t",
        )
        allowed = True
        assert await named_set_binds_for_persona(
            ns, model_id=MODEL_ID, model_slug=MODEL_SLUG,
            surface=_surface(), persona=persona, bearer="t",
        )
        assert len(seen) == 3


@pytest.mark.asyncio
async def test_selected_group_bypasses_old_visibility_hints_and_reaches_existing_probe(monkeypatch):
    import httpx
    import json
    from src.api import named_set_visibility
    calls = []
    def respond(request):
        body = json.loads(request.content)
        calls.append((body, request.headers["authorization"]))
        return httpx.Response(200 if body.get("fact_group_id") == "covered" else 422)
    real_client = httpx.AsyncClient
    def client(*args, **kwargs):
        return real_client(*args, **kwargs, transport=httpx.MockTransport(respond))
    monkeypatch.setattr(named_set_visibility.httpx, "AsyncClient", client)
    ns, persona = _topn_set(), _persona()
    for group, expected in [("covered", True), ("other", False), ("covered", True)]:
        result = await named_set_binds_for_persona(ns, model_id=MODEL_ID, model_slug=MODEL_SLUG,
            surface=_surface(), persona=persona, bearer="caller",
            query_scope={"fact_group_id": group, "model_fact_groups": {"foreign": "fg"}, "model_personas": {"foreign": "fp"}})
        assert result is expected
        assert calls[-1][0]["fact_group_id"] == group
        assert calls[-1][0]["model_fact_groups"] == {"foreign": "fg"}
        assert calls[-1][0]["model_personas"] == {"foreign": "fp"}
        assert calls[-1][1] == "Bearer caller"


@pytest.mark.asyncio
@pytest.mark.parametrize("batch", [False, True])
@pytest.mark.parametrize("client_kind", [None, "kpi"])
async def test_bind_transport_preserves_kpi_context_without_changing_named_set_calls(
    monkeypatch, batch, client_kind,
):
    """Bug-12965: carry the existing internal KPI identity to its bind hop."""
    import httpx
    import json
    from shared.middleware.internal_bypass import INTERNAL_BYPASS_HEADER, is_internal_request_header
    from src.api import named_set_visibility as owner

    def respond(request):
        body = json.loads(request.content)
        assert request.headers["authorization"] == "Bearer caller"
        assert body["persona_id"] == "persona"
        assert body["fact_group_id"] == "group"
        if client_kind == "kpi":
            assert body["client_kind"] == "kpi"
            assert is_internal_request_header(request.headers.get(INTERNAL_BYPASS_HEADER))
        else:
            assert "client_kind" not in body and INTERNAL_BYPASS_HEADER not in request.headers
        return httpx.Response(200, json={"verdicts": [True, False]})

    real_client = httpx.AsyncClient
    monkeypatch.setattr(owner.httpx, "AsyncClient", lambda **kw: real_client(
        **kw, transport=httpx.MockTransport(respond),
    ))
    kwargs = dict(model_id=MODEL_ID, persona_id="persona", bearer="caller",
                  fact_group_id="group", client_kind=client_kind)
    if batch:
        assert await owner.probe_binds_batch(statements=["allowed", "denied"], **kwargs) == [True, False]
    else:
        assert await owner.probe_binds(sql="allowed", **kwargs) is True


@pytest.mark.asyncio
@pytest.mark.parametrize("first_allowed", [True, False])
async def test_visibility_verdicts_do_not_cross_callers(monkeypatch, first_allowed):
    """Bug-13163: one caller's accepted or refused plan cannot decide another's."""
    probes = []

    async def bind_for_caller(*, model_id, sql, persona_id, bearer, timeout_s=15.0):
        probes.append(bearer)
        return bearer == "allowed-caller"

    monkeypatch.setattr("src.api.named_set_visibility.probe_binds", bind_for_caller)
    definition, persona = _topn_set(), _persona()
    callers = ["allowed-caller", "refused-caller"]
    if not first_allowed:
        callers.reverse()
    for _ in range(2):
        for bearer in callers:
            assert await named_set_binds_for_persona(
                definition, model_id=MODEL_ID, model_slug=MODEL_SLUG,
                surface=_surface(), persona=persona, bearer=bearer,
            ) is (bearer == "allowed-caller")
    assert probes == callers * 2
