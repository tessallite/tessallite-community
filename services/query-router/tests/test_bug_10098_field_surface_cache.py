"""Bug-10098: composite and partly-covered models get a usable field surface.

Live evidence (2026-09-29): the composite model ``modell`` took 12 s per
``GET /field-surface`` because every call re-probed each field, so four
concurrent agent turns timed out and were refused as busy; the ``onboarding``
model (one fact group that does not bind the base calendar table) returned
422 for the whole model because its whole-model star has no fact group.

Test escape: the lane-15 cache test covered only a single-fact star model;
composite models were excluded from the cache wholesale, and no test had a
fact group that leaves a model table unbound.
Guard: the non-composite part of a composite model's surface is computed once
per key (also under concurrent misses) while composite visibility is re-probed
every call; a star refused for fact-group coverage falls back to the governed
per-field probes and keeps only the fields that bind.
Tier: T2.
"""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from shared.auth.middleware import CurrentUser
from src.api import routes
from src.ir.logical_query import UnsupportedComposedQueryError

import src.api.query_explain as qr_query_explain


def _setup(monkeypatch, shape):
    routes._field_surface_cache.clear()
    routes._field_surface_locks.clear()
    routes._field_surface_lock_users.clear()
    monkeypatch.setattr('src.routing.router._persona_restricted_column_ids', AsyncMock(return_value=frozenset()))
    monkeypatch.setattr('src.security.compile_row_security', AsyncMock(return_value=None))
    monkeypatch.setattr("src.api.field_surface_key._row_security_state", AsyncMock(return_value=[]))
    monkeypatch.setattr('src.semantic.snapshot_resolver.resolve_deployed_shape', AsyncMock(return_value=shape))
    model = SimpleNamespace(id="model", slug="modell", deployed_version_id="v1")
    user = CurrentUser("user@example.test", "tenant", "user@example.test", role="viewer", roles=["viewer"])
    return model, user


def _composite_shape():
    return SimpleNamespace(
        measures=[
            SimpleNamespace(id="m1", name="base_amount", measure_type="standard", default_agg="sum"),
            SimpleNamespace(id="c1", name="gap", measure_type="composite", default_agg="sum"),
        ],
        dimensions=[SimpleNamespace(id="d1", name="channel")],
        fact_groups=[{"id": "fg1"}],
    )


@pytest.mark.asyncio
async def test_surface_describes_only_admitted_hidden_fields_and_copies_metadata(monkeypatch):
    """Reuse the catalogue projection while isolating callers (Bug-11745, Bug-17555)."""
    from src.api import field_surface

    shape = SimpleNamespace(
        measures=[SimpleNamespace(id="own", is_hidden=True),
                  SimpleNamespace(id="source", source_column_id="hidden-column"),
                  SimpleNamespace(id="withheld", is_hidden=True)],
        dimensions=[SimpleNamespace(id="hidden-dimension", source_column_id="hidden-column"),
                    SimpleNamespace(id="visible", source_column_id="visible-column")],
        hidden_column_ids={"hidden-column"}, fact_groups=[],
    )
    model, user = _setup(monkeypatch, shape)
    native = AsyncMock(side_effect=lambda *_args, **_: routes.FieldSurface(
        measures=["own", "source"], dimensions=["hidden-dimension", "visible"], hierarchies=[],
    ))
    monkeypatch.setattr('src.api.field_surface._native_field_surface', native)
    build_targets = field_surface._bound_target_surface
    target_projections = []

    def record_targets(surface, shape):
        targets = build_targets(surface, shape)
        target_projections.append(len(targets))
        return targets

    monkeypatch.setattr(field_surface, "_bound_target_surface", record_targets)
    first, _ = await routes.persona_field_surface(object(), current_user=user, model=model, persona=None)
    assert first.hidden_measures == ["own", "source"]
    assert first.hidden_dimensions == ["hidden-dimension"]
    assert first.measures == ["own", "source"]
    first.hidden_measures.clear()
    first.targets[0].reason = "caller-specific change"
    second, _ = await routes.persona_field_surface(object(), current_user=user, model=model, persona=None)
    assert second.hidden_measures == ["own", "source"]
    assert [(target.kind, target.id, target.reason) for target in second.targets] == [
        ("measure", "own", None), ("measure", "source", None),
        ("dimension", "hidden-dimension", None), ("dimension", "visible", None),
    ]
    assert target_projections == [4]
    assert native.await_count == 1


@pytest.mark.asyncio
async def test_group_context_and_version_isolate_native_surface_cache(monkeypatch):
    from test_phase3_fact_group_selection import _actual_binder_governed_shape
    shape, group = _actual_binder_governed_shape()
    other = shape.fact_groups[1]["id"]
    model, user = _setup(monkeypatch, shape)
    native = AsyncMock(side_effect=lambda *_args, **_kwargs: routes.FieldSurface(
        measures=[], dimensions=[], hierarchies=[],
    ))
    monkeypatch.setattr('src.api.field_surface._native_field_surface', native)
    first, _ = await routes.persona_field_surface(object(), current_user=user, model=model, persona=None, fact_group_id=group)
    second, _ = await routes.persona_field_surface(object(), current_user=user, model=model, persona=None, fact_group_id=other)
    assert first.fact_group_id == group and second.fact_group_id == other
    assert native.await_count == 2
    cached, _ = await routes.persona_field_surface(
        object(), current_user=user, model=model, persona=None, fact_group_id=group,
    )
    assert cached.fact_group_id == group
    assert native.await_count == 2
    await routes.persona_field_surface(object(), current_user=user, model=model, persona=None,
                                     fact_group_id=group, model_fact_groups={"foreign": other})
    assert native.await_count == 3
    model.deployed_version_id = "v2"
    await routes.persona_field_surface(object(), current_user=user, model=model, persona=None, fact_group_id=group)
    assert native.await_count == 4
    with pytest.raises(HTTPException) as exc:
        await routes.persona_field_surface(object(), current_user=user, model=model, persona=None, fact_group_id="unknown")
    assert exc.value.status_code == 422
    assert native.await_count == 4

    monkeypatch.setattr('src.semantic.snapshot_resolver.resolve_deployed_shape', AsyncMock(return_value=None))
    with pytest.raises(HTTPException) as exc:
        await routes.persona_field_surface(object(), current_user=user, model=model, persona=None, fact_group_id=group)
    assert exc.value.status_code == 409
    assert exc.value.detail["error_code"] == "DEPLOYED_SNAPSHOT_INVALID"
    assert native.await_count == 4
    routes._field_surface_cache.clear()


@pytest.mark.asyncio
async def test_composite_model_caches_native_fields_and_reprobes_composites(monkeypatch):
    model, user = _setup(monkeypatch, _composite_shape())
    native = AsyncMock(side_effect=lambda **_: routes.FieldSurface(
        measures=["m1"], dimensions=["d1"], hierarchies=[],
        measure_names=["base_amount"], dimension_names=["channel"],
    ))
    visible = AsyncMock(side_effect=lambda surface, **_: surface)
    monkeypatch.setattr('src.api.field_surface._multi_fact_field_surface', native)
    monkeypatch.setattr('src.api.field_surface._composites_visible_on_field_surface', visible)

    first, first_cacheable = await routes.persona_field_surface(
        object(), current_user=user, model=model, persona=None,
    )
    second, second_cacheable = await routes.persona_field_surface(
        object(), current_user=user, model=model, persona=None,
    )

    assert native.await_count == 1
    assert visible.await_count == 2
    assert first == second
    assert first.measures == ["m1", "c1"]
    assert first.measure_names == ["base_amount", "gap"]
    # The composite verdict depends on other models: it needs a live recheck.
    assert first_cacheable is False and second_cacheable is False
    # The cached native part is not polluted by the composite append.
    cached = next(iter(routes._field_surface_cache.values()))
    assert cached.measures == ["m1"]

    # A new deployed version is a new key: the native part is recomputed.
    model.deployed_version_id = "v2"
    await routes.persona_field_surface(object(), current_user=user, model=model, persona=None)
    assert native.await_count == 2
    routes._field_surface_cache.clear()


@pytest.mark.asyncio
async def test_composites_of_one_model_are_kept_with_its_fields(monkeypatch):
    """Only a composite that reads another model needs a live recheck (Bug-19685)."""
    shape = _composite_shape()
    shape.measures[1].semantic_program_id = "p1"
    program = {"kind": "composite_measure", "operands": [{"model_id": "model"}, {"model_id": "model"}]}
    shape.semantic_programs = [{"id": "p1", "home_measure_id": "c1", "semantic_program": program}]
    model, user = _setup(monkeypatch, shape)
    monkeypatch.setattr('src.api.field_surface._multi_fact_field_surface', AsyncMock(
        side_effect=lambda **_: routes.FieldSurface(
            measures=["m1"], dimensions=["d1"], hierarchies=[],
            measure_names=["base_amount"], dimension_names=["channel"],
        )))
    visible = AsyncMock(side_effect=lambda surface, **_: surface)
    monkeypatch.setattr('src.api.field_surface._composites_visible_on_field_surface', visible)

    async def read(**choices):
        surface, reusable = await routes.persona_field_surface(
            object(), current_user=user, model=model, persona=None, **choices)
        assert surface.measures == ["m1", "c1"]
        return reusable, visible.await_count

    assert await read() == (True, 1)
    assert await read() == (True, 1)
    # A persona chosen for a model is not part of the key: checked live, and
    # neither request reads the other's stored list.
    assert await read(model_persona=["model:p"]) == (False, 2)
    assert await read(model_persona=["model:p"]) == (False, 3)
    assert await read() == (True, 3)
    # One operand of another model, or a definition that is missing.
    program["operands"][1]["model_id"] = "other"
    assert await read() == (False, 4)
    shape.semantic_programs = []
    assert await read() == (False, 5)
    routes._field_surface_cache.clear()


@pytest.mark.asyncio
async def test_concurrent_misses_compute_the_surface_once(monkeypatch):
    model, user = _setup(monkeypatch, _composite_shape())

    started, release = asyncio.Event(), asyncio.Event()
    async def slow_native(**_):
        started.set()
        await release.wait()
        return routes.FieldSurface(
            measures=["m1"], dimensions=["d1"], hierarchies=[],
            measure_names=["base_amount"], dimension_names=["channel"],
        )

    native = AsyncMock(side_effect=slow_native)
    monkeypatch.setattr('src.api.field_surface._multi_fact_field_surface', native)
    monkeypatch.setattr('src.api.field_surface._composites_visible_on_field_surface', AsyncMock(side_effect=lambda surface, **_: surface))

    callers = [asyncio.create_task(routes.persona_field_surface(
        object(), current_user=user, model=model, persona=None)) for _ in range(4)]
    await started.wait()
    release.set()
    results = await asyncio.gather(*callers)

    assert native.await_count == 1
    assert len({tuple(surface.measures) for surface, _ in results}) == 1
    assert routes._field_surface_locks == {}
    routes._field_surface_cache.clear()


@pytest.mark.asyncio
async def test_uncovered_star_falls_back_to_per_field_binds(monkeypatch):
    # onboarding: one fact group; "year" lives on a calendar table that no
    # fact group binds, so every query naming it (and the star) is refused.
    shape = SimpleNamespace(
        hierarchy_rows=[], hidden_column_ids=set(),
        measures=[SimpleNamespace(id="m1", name="kyc_days", measure_type="standard", default_agg="sum")],
        dimensions=[SimpleNamespace(id="d1", name="channel"), SimpleNamespace(id="d2", name="year")],
        fact_groups=[],
    )
    model, user = _setup(monkeypatch, shape)
    model.slug = "onboarding"

    async def explain(body, *_args, **_kwargs):
        sql = body.raw_query
        if "*" in sql or '"year"' in sql:
            refusal = UnsupportedComposedQueryError(
                'Model "onboarding" selected semantic program is unavailable: '
                "no deployed FactGroup covers the complete bound query"
            )
            raise HTTPException(status_code=422, detail=str(refusal)) from refusal
        measures = ["m1"] if "kyc_days" in sql else []
        dimensions = ["d1"] if '"channel"' in sql else []
        return SimpleNamespace(field_surface=routes.FieldSurface(
            measures=measures, dimensions=dimensions, hierarchies=[],
            measure_names=["kyc_days"] * len(measures),
            dimension_names=["channel"] * len(dimensions),
        ))

    monkeypatch.setattr(qr_query_explain, "_handle_explain", AsyncMock(side_effect=explain))
    monkeypatch.setattr('src.api.field_surface._bound_hierarchy_ids', AsyncMock(return_value=[]))

    surface, cacheable = await routes.persona_field_surface(
        object(), current_user=user, model=model, persona=None,
    )

    assert surface.measures == ["m1"]
    assert surface.dimensions == ["d1"]
    assert cacheable is True
    routes._field_surface_cache.clear()


@pytest.mark.asyncio
async def test_other_star_refusals_are_not_masked(monkeypatch):
    shape = SimpleNamespace(measures=[], dimensions=[], fact_groups=[{"id": "fg1"}])
    model, user = _setup(monkeypatch, shape)
    monkeypatch.setattr(qr_query_explain, "_handle_explain", AsyncMock(
        side_effect=HTTPException(status_code=422, detail="bind failed"),
    ))
    fallback = AsyncMock()
    monkeypatch.setattr('src.api.field_surface._multi_fact_field_surface', fallback)

    with pytest.raises(HTTPException) as exc:
        await routes.persona_field_surface(object(), current_user=user, model=model, persona=None)

    assert exc.value.detail == "bind failed"
    fallback.assert_not_awaited()
    assert routes._field_surface_locks == {}


@pytest.mark.asyncio
async def test_a_failed_build_does_not_let_two_builds_of_one_key_run_at_once(monkeypatch):
    """Bug11246: A fails, B waits, C arrives during B; a fourth waiter cancels."""
    shape = SimpleNamespace(measures=[], dimensions=[], fact_groups=[{"id": "fg1"}])
    model, user = _setup(monkeypatch, shape)
    first_started, second_started = asyncio.Event(), asyncio.Event()
    fail_first, finish = asyncio.Event(), asyncio.Event()
    entered = {name: asyncio.Event() for name in ("B", "C", "D")}
    state = SimpleNamespace(calls=0, active=0, most=0)
    cached = routes._cached_field_surface
    def observe_entry(key):
        name = asyncio.current_task().get_name()
        if name in entered:
            entered[name].set()
        return cached(key)
    monkeypatch.setattr('src.api.field_surface._cached_field_surface', observe_entry)

    async def build(*_args, **_kwargs):
        state.calls += 1
        state.active += 1
        state.most = max(state.most, state.active)
        try:
            if state.calls == 1:
                first_started.set()
                await fail_first.wait()
                raise HTTPException(status_code=422, detail="bind failed")
            second_started.set()
            await finish.wait()
            return routes.FieldSurface(measures=[], dimensions=[], hierarchies=[])
        finally:
            state.active -= 1
    monkeypatch.setattr('src.api.field_surface._native_field_surface', build)
    async def ask():
        return await routes.persona_field_surface(object(), current_user=user, model=model, persona=None)
    first = asyncio.create_task(ask(), name="A")
    await first_started.wait()
    waiter = asyncio.create_task(ask(), name="B")
    await entered["B"].wait()
    assert list(routes._field_surface_lock_users.values()) == [2]
    fail_first.set()
    with pytest.raises(HTTPException):
        await first
    await second_started.wait()
    later = asyncio.create_task(ask(), name="C")
    await entered["C"].wait()
    cancelled = asyncio.create_task(ask(), name="D")
    await entered["D"].wait()
    assert list(routes._field_surface_lock_users.values()) == [3]
    cancelled.cancel()
    with pytest.raises(asyncio.CancelledError):
        await cancelled
    assert list(routes._field_surface_lock_users.values()) == [2]
    finish.set()
    results = await asyncio.gather(waiter, later)
    assert results[0] == results[1]
    assert (state.most, state.calls) == (1, 2)
    assert routes._field_surface_locks == {} and routes._field_surface_lock_users == {}
    assert (await ask()) == results[0]  # a later request uses the completed proof
    routes._field_surface_cache.clear()


@pytest.mark.asyncio
async def test_hierarchy_labels_describe_only_the_governed_identities(monkeypatch):
    """F6 / Bug-12381: response labels never enumerate excluded hierarchies."""
    shape = SimpleNamespace(measures=[], dimensions=[], hidden_column_ids=set(), fact_groups=[],
        hierarchy_rows=[{"id": "allowed", "name": "Finance calendar"},
                        {"id": "excluded", "name": "Private geography"}])
    model, user = _setup(monkeypatch, shape)
    monkeypatch.setattr('src.api.field_surface._native_field_surface', AsyncMock(return_value=routes.FieldSurface(measures=[], dimensions=[], hierarchies=['allowed'])))
    surface, _ = await routes.persona_field_surface(object(), current_user=user, model=model, persona=None)
    assert surface.hierarchies == ["allowed"]
    assert surface.hierarchy_names == ["Finance calendar"]


@pytest.mark.asyncio
async def test_an_attribute_turning_invalid_is_a_new_key(monkeypatch):
    """Bug-13189: validity changes without a deploy, so it is part of the key."""
    uda = "00000000-0000-4000-8000-000000013189"
    shape = SimpleNamespace(
        measures=[], fact_groups=[],
        dimensions=[SimpleNamespace(id="d1", name="fx", user_defined_attribute_id=uda)],
    )
    model, user = _setup(monkeypatch, shape)
    invalid: dict[str, str] = {}
    monkeypatch.setattr(
        "src.semantic.snapshot_resolver.invalid_user_defined_attributes",
        AsyncMock(side_effect=lambda *_: dict(invalid)),
    )
    native = AsyncMock(return_value=routes.FieldSurface(measures=[], dimensions=["d1"], hierarchies=[]))
    monkeypatch.setattr("src.api.field_surface._native_field_surface", native)
    await routes.persona_field_surface(object(), current_user=user, model=model, persona=None)
    await routes.persona_field_surface(object(), current_user=user, model=model, persona=None)
    assert native.await_count == 1
    invalid[uda] = ("fx", "Source column 'country' no longer exists")
    await routes.persona_field_surface(object(), current_user=user, model=model, persona=None)
    assert native.await_count == 2
    routes._field_surface_cache.clear()


def _persona():
    return SimpleNamespace(
        id="persona", slug="analyst", includes_hidden_columns=False,
        included_measure_ids=["m1"], included_dimension_ids=[], included_hierarchy_ids=[],
        no_measure_access=False, no_dimension_access=False, no_hierarchy_access=False,
        default_filters={}, bypass_row_security=False,
    )


def _live_inputs(monkeypatch):
    """Every live input of the key, editable between reads (Bug-13188)."""
    live = SimpleNamespace(restricted=frozenset(), rls_hash="rules-1", mapping_sources=(),
                           connections=(("source", "postgresql"),))
    monkeypatch.setattr("src.routing.router._persona_restricted_column_ids",
                        AsyncMock(side_effect=lambda *_: live.restricted))
    monkeypatch.setattr("src.api.field_surface_key._row_security_state", AsyncMock(
        side_effect=lambda *_: [{"policy": live.rls_hash, "mapping_sources": live.mapping_sources}]))
    monkeypatch.setattr("src.rewrite.dialect_resolution.model_source_connection_types",
                        AsyncMock(side_effect=lambda *_: live.connections))
    return live


@pytest.mark.asyncio
async def test_an_idle_user_is_served_from_the_cache_after_a_minute(monkeypatch):
    """Bug-13188: nothing changed, so the list is not rebuilt however long the user was idle."""
    import time
    model, user = _setup(monkeypatch, SimpleNamespace(measures=[], dimensions=[], fact_groups=[]))
    native = AsyncMock(return_value=routes.FieldSurface(measures=["m1"], dimensions=[], hierarchies=[]))
    monkeypatch.setattr("src.api.field_surface._native_field_surface", native)
    idle = [0.0]
    monkeypatch.setattr(time, "monotonic", lambda real=time.monotonic: real() + idle[0])
    await routes.persona_field_surface(object(), current_user=user, model=model, persona=None)
    idle[0] = 3600.0
    second, _ = await routes.persona_field_surface(object(), current_user=user, model=model, persona=None)
    assert second.measures == ["m1"]
    assert native.await_count == 1
    routes._field_surface_cache.clear()


@pytest.mark.asyncio
async def test_each_change_the_list_depends_on_rebuilds_it(monkeypatch):
    """Bug-13188: deploy, persona, policy and connection edits are each a new key."""
    model, user = _setup(monkeypatch, SimpleNamespace(measures=[], dimensions=[], fact_groups=[]))
    live = _live_inputs(monkeypatch)
    persona = _persona()
    model.deploy_epoch = 1
    native = AsyncMock(return_value=routes.FieldSurface(measures=[], dimensions=[], hierarchies=[]))
    monkeypatch.setattr("src.api.field_surface._native_field_surface", native)

    async def builds_after(change):
        before = native.await_count
        change()
        await routes.persona_field_surface(object(), current_user=user, model=model, persona=persona)
        return native.await_count - before

    assert await builds_after(lambda: None) == 1
    assert await builds_after(lambda: None) == 0
    edits = {
        "deploy": lambda: setattr(model, "deployed_version_id", "v2"),
        "revert": lambda: setattr(model, "deploy_epoch", 2),
        "persona allow-list": lambda: setattr(persona, "included_measure_ids", ["m1", "m2"]),
        "persona no-access": lambda: setattr(persona, "no_dimension_access", True),
        "persona default filter": lambda: setattr(persona, "default_filters", {"region": "EU"}),
        "persona row-security bypass": lambda: setattr(persona, "bypass_row_security", True),
        "persona data-tag restriction": lambda: setattr(live, "restricted", frozenset({"c1"})),
        "row-security rule": lambda: setattr(live, "rls_hash", "rules-2"),
        "row-security mapping source": lambda: setattr(live, "mapping_sources", ("mapping",)),
        "connection type": lambda: setattr(live, "connections", (("source", "snowflake"),)),
        "row-security coverage grant": lambda: setattr(user, "role", "tenant_admin"),
    }
    for name, edit in edits.items():
        assert await builds_after(edit) == 1, name
        assert await builds_after(lambda: None) == 0, name
    routes._field_surface_cache.clear()


@pytest.mark.asyncio
async def test_a_list_built_across_an_edit_is_not_kept(monkeypatch):
    """Bug-13188: probes may have read the old and the new state; only this request uses it."""
    model, user = _setup(monkeypatch, SimpleNamespace(measures=[], dimensions=[], fact_groups=[]))
    live = _live_inputs(monkeypatch)

    async def build(*_args, **_kwargs):
        live.rls_hash = "edited-during-build"
        return routes.FieldSurface(measures=[], dimensions=[], hierarchies=[])

    native = AsyncMock(side_effect=build)
    monkeypatch.setattr("src.api.field_surface._native_field_surface", native)
    await routes.persona_field_surface(object(), current_user=user, model=model, persona=None)
    assert routes._field_surface_cache == {}
    await routes.persona_field_surface(object(), current_user=user, model=model, persona=None)
    await routes.persona_field_surface(object(), current_user=user, model=model, persona=None)
    assert native.await_count == 2


@pytest.mark.asyncio
async def test_memory_bound_drops_the_least_recently_used_list(monkeypatch):
    from shared.config import settings as config_settings
    model, user = _setup(monkeypatch, SimpleNamespace(measures=[], dimensions=[], fact_groups=[]))
    monkeypatch.setattr(config_settings.get_settings(), "FIELD_SURFACE_CACHE_MAX_ENTRIES", 2)
    native = AsyncMock(return_value=routes.FieldSurface(measures=[], dimensions=[], hierarchies=[]))
    monkeypatch.setattr("src.api.field_surface._native_field_surface", native)

    async def read(version):
        model.deployed_version_id = version
        await routes.persona_field_surface(object(), current_user=user, model=model, persona=None)

    for version in ("v1", "v2", "v1", "v3"):  # v1 read again, so v2 is the oldest
        await read(version)
    assert native.await_count == 3 and len(routes._field_surface_cache) == 2
    await read("v1")
    assert native.await_count == 3
    await read("v2")
    assert native.await_count == 4
    routes._field_surface_cache.clear()


@pytest.mark.asyncio
@pytest.mark.parametrize("mixed_sources", [False, True])
async def test_field_surface_accepts_source_typed_boolean_policy(monkeypatch, mixed_sources):
    from shared.security.predicate_compiler import compile_row_security
    from test_row_security_compiler import _fake_db_with_rules, _make_rule_row_predicate

    from src.api import field_surface_key as key_module
    read_policy_state = key_module._row_security_state
    shape = SimpleNamespace(measures=[], dimensions=[], fact_groups=[])
    model, user = _setup(monkeypatch, shape)
    live = _live_inputs(monkeypatch)
    live.connections = (("source", "sqlserver"),)
    if mixed_sources:
        live.connections += (("primary", "postgresql"),)
    monkeypatch.setattr("src.security.compile_row_security", compile_row_security)
    monkeypatch.setattr(key_module, "_row_security_state", read_policy_state)
    rules = [_make_rule_row_predicate(
        "Active members", "active", "dimension_equals('active', 'true')", ["member"],
    )]
    if mixed_sources:
        rules.append(_make_rule_row_predicate(
            "Regional members", "region", "dimension_equals('region', 'EU')", ["regional"],
        ))
    db = _fake_db_with_rules(rules)
    original_execute = db.execute

    async def execute(stmt):
        if "mapping_physical_name" in str(stmt):
            return SimpleNamespace(mappings=lambda: SimpleNamespace(all=lambda: [vars(rule) for rule in rules]))
        if mixed_sources and "data_sources" in str(stmt):
            sources = [SimpleNamespace(project_connection_id=connector) for connector in ("postgresql", "sqlserver")]
            return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: sources),
                                   scalar_one_or_none=lambda: sources[0])
        if "model_columns" in str(stmt):
            return SimpleNamespace(all=lambda: [
                ("active", "members", "active", "table", "bit"),
            ])
        return await original_execute(stmt)

    db.execute = execute
    if mixed_sources:
        db.get = AsyncMock(side_effect=lambda _kind, connector: SimpleNamespace(connection_type=connector))
    monkeypatch.setattr(routes.Principal, "from_current_user", lambda *_: routes.Principal(
        "reader@example.test", roles=frozenset({"member"}),
    ))
    monkeypatch.setattr("src.api.field_surface._native_field_surface", AsyncMock(
        return_value=routes.FieldSurface(measures=["m1"], dimensions=["active"], hierarchies=[]),
    ))
    surface, _ = await routes.persona_field_surface(db, current_user=user, model=model, persona=None)
    assert surface.measures == ["m1"] and surface.dimensions == ["active"]
