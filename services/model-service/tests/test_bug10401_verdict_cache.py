"""A KPI verdict follows current policy and deployed definition identity."""
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from src.api import kpis
from src.api import personas
from src import kpi_deploy_resolver
from src.auth.local_backend import create_access_token
from shared.auth.middleware import CurrentUser
from shared.auth.service_principal import SCOPE_KPI_CATALOGUE_FRESHNESS


@pytest.mark.asyncio
@pytest.mark.parametrize("has_source_mapping", [False, True])
async def test_catalogue_freshness_requires_service_scope_and_caller_access(
    client, monkeypatch, has_source_mapping,
):
    from src.main import app
    from src.auth.middleware import get_current_user
    from shared.auth import middleware as auth_middleware
    from shared.auth.service_principal import create_service_access_token

    project_id, model_id = uuid4(), uuid4()
    path = f"/internal/kpi-catalogue/projects/{project_id}/models/{model_id}/freshness"
    caller_jwt = create_access_token(
        "caller@example.com", "tenant", role="viewer", token_version=1,
    )
    headers = {"X-Tessallite-Caller-Token": caller_jwt}
    monkeypatch.setattr(auth_middleware, "_validate_regular_session", AsyncMock())
    human_override = app.dependency_overrides.pop(get_current_user)
    service_jwt = create_service_access_token(
        principal="gateway-kpi-discover", tenant_id="tenant", role="kpi_evaluator",
        scopes=[SCOPE_KPI_CATALOGUE_FRESHNESS],
    )
    caller = CurrentUser("caller", "tenant", "caller@example.com", role="viewer")
    model = SimpleNamespace(
        id=model_id, project_id=project_id, slug="sales", status="active", deployed_version_id=uuid4(),
        deploy_epoch=1, security_epoch=0,
    )

    class Db:
        async def scalar(self, query):
            if query.selected_columns.contains_column(kpis.Project.__table__.c.slug):
                return "project"
            return has_source_mapping

    async def tenant_db(tenant_id):
        assert tenant_id == "tenant"
        yield Db()

    async def authorize(db, user, *, project_id, model_id):
        assert user is caller
        return model

    async def resolve(db, *, current_user, model_id, requested_persona_id):
        assert current_user is caller
        return None

    monkeypatch.setattr(kpis, "decode_access_token", lambda token: {"sub": "caller", "tenant_id": "tenant"})
    monkeypatch.setattr(kpis, "_build_user_from_payload", lambda payload: caller)
    monkeypatch.setattr(kpis, "_validate_regular_session", AsyncMock())
    monkeypatch.setattr(kpis, "get_tenant_db", tenant_db)
    monkeypatch.setattr(kpis, "load_authorized_model", authorize)
    monkeypatch.setattr(kpis, "resolve_effective_persona", resolve)
    monkeypatch.setattr(kpis, "_kpi_catalogue_fingerprint", AsyncMock(return_value="digest"))
    try:
        denied = await client.get(path, headers={**headers, "Authorization": f"Bearer {caller_jwt}"})
        assert denied.status_code == 403
        allowed = await client.get(path, headers={**headers, "Authorization": f"Bearer {service_jwt}"})
        assert allowed.status_code == 200
        assert allowed.json()["kpi_fingerprint"] == "digest"
        assert allowed.json()["project_slug"] == "project"
        assert allowed.json()["security_epoch"] == 0
        assert allowed.json()["member_cacheable"] is (not has_source_mapping)
        caller.tenant_id = "other-tenant"
        assert (await client.get(path, headers={**headers, "Authorization": f"Bearer {service_jwt}"})).status_code == 403
    finally:
        app.dependency_overrides[get_current_user] = human_override


@pytest.mark.asyncio
async def test_catalogue_fingerprint_tracks_live_publication_deletion_and_policy(monkeypatch):
    model = SimpleNamespace(id=uuid4(), project_id=uuid4(), deployed_version_id=uuid4(), deploy_epoch=1, security_epoch=0)
    kpi_id = uuid4()
    rows = [(kpi_id, True, "first-update")]
    named_set_id = uuid4()
    set_rows = [(named_set_id, "certified", None, "owner", "first-update")]
    policy = ["before"]
    modeler = [True]

    class Result:
        def __init__(self, values):
            self.values = values

        def all(self):
            return list(self.values)

    class Db:
        reads = 0

        async def execute(self, _query):
            self.reads += 1
            return Result(rows if self.reads % 2 else set_rows)

    async def policy_fingerprint(*args):
        return policy[0]

    async def has_role(db, user, project_id, role, model_id):
        assert project_id == model.project_id and model_id == model.id
        assert role == "modeler"
        return modeler[0]

    monkeypatch.setattr(kpis, "_kpi_policy_fingerprint", policy_fingerprint)
    monkeypatch.setattr(kpis, "caller_has_role", has_role)
    actor = CurrentUser("user", "tenant", "user@example.com", role="viewer")

    async def read():
        return await kpis._kpi_catalogue_fingerprint(
            Db(), model, str(uuid4_value), actor,
        )

    uuid4_value = uuid4()
    initial = await read()
    assert await read() == initial
    rows[0] = (kpi_id, False, "second-update")
    unpublished = await read()
    assert unpublished != initial
    rows.clear()
    deleted = await read()
    assert deleted != unpublished
    set_rows[0] = (named_set_id, "deprecated", None, "owner", "second-update")
    deprecated_set = await read()
    assert deprecated_set != deleted
    set_rows.clear()
    assert await read() != deprecated_set
    policy[0] = "default-filter-or-rls-changed"
    assert await read() != deleted
    before_demotion = await read()
    modeler[0] = False
    assert await read() != before_demotion
    model.deploy_epoch = 2
    assert await read() != deleted


@pytest.mark.asyncio
async def test_policy_and_redeploy_each_force_a_new_persona_batch(monkeypatch):
    model = SimpleNamespace(id=uuid4(), slug="sales", deployed_version_id=uuid4(),
                            deploy_epoch=1)
    node = SimpleNamespace(
        id=uuid4(), name="Revenue", expression='measure("Revenue")',
        kpi_type="simple_measure", parent_kpi_id=None,
        target_expression=None, target_type="static", target_measure_id=None,
        business_definition=None, at_grain=None, non_additive_agg=None,
        carry_forward=False, inner_agg=None, inner_grain=None, outer_agg=None,
        calc_agg_mode="automatic", time_dimension_id=None,
    )
    measure = SimpleNamespace(id=uuid4(), name="Revenue", default_agg="sum")
    policy = "policy-1"
    calls = []

    async def fingerprint(*_args):
        return policy

    async def batch(**kwargs):
        assert kwargs["client_kind"] == "kpi"
        calls.append(kwargs["statements"])
        return [policy == "policy-1"] * len(kwargs["statements"])

    monkeypatch.setattr(kpis, "_kpi_policy_fingerprint", fingerprint)
    monkeypatch.setattr(kpis, "_build_evaluation_context", AsyncMock(
        return_value=SimpleNamespace(calc_agg_mode="automatic"),
    ))
    monkeypatch.setattr(kpis, "_resolve_time_column", AsyncMock(return_value=None))
    monkeypatch.setattr(kpis, "probe_binds_batch", batch)
    kpis._KPI_VISIBILITY_CACHE.clear()

    async def verdict():
        return await kpis._kpi_binds_for_persona(
            node, db=object(), model=model, persona_id=str(uuid4_value),
            bearer="token", current_user=CurrentUser(
                "user", "tenant", "user@example.com", role="viewer",
            ), kpis_by_id={node.id: node}, measures=[measure],
        )

    uuid4_value = uuid4()
    assert await verdict() is True
    assert await verdict() is True
    assert len(calls) == 1
    policy = "policy-2"
    assert await verdict() is False
    assert len(calls) == 2
    model.deploy_epoch = 2
    assert await verdict() is False
    assert len(calls) == 3
    model.deployed_version_id = uuid4()
    assert await verdict() is False
    assert len(calls) == 4


@pytest.mark.asyncio
@pytest.mark.parametrize("with_persona", [True, False])
async def test_verdict_reuse_requires_versioned_persona_and_same_effective_rls_subject(monkeypatch, with_persona):
    model = SimpleNamespace(id=uuid4(), slug="sales", deployed_version_id=uuid4(),
                            deploy_epoch=1)
    node = SimpleNamespace(
        id=uuid4(), name="Revenue", expression='measure("Revenue")',
        kpi_type="simple_measure", parent_kpi_id=None,
        target_expression=None, target_type="static", target_measure_id=None,
        business_definition=None, at_grain=None, non_additive_agg=None,
        carry_forward=False, inner_agg=None, inner_grain=None, outer_agg=None,
        calc_agg_mode="automatic", time_dimension_id=None,
    )
    measure = SimpleNamespace(id=uuid4(), name="Revenue", default_agg="sum")
    calls = []

    async def batch(**kwargs):
        calls.append(kwargs["bearer"])
        return [True] * len(kwargs["statements"])

    monkeypatch.setattr(kpis, "_build_evaluation_context", AsyncMock(
        return_value=SimpleNamespace(calc_agg_mode="automatic"),
    ))
    monkeypatch.setattr(kpis, "_resolve_time_column", AsyncMock(return_value=None))
    monkeypatch.setattr(kpis, "probe_binds_batch", batch)
    kpis._KPI_VISIBILITY_CACHE.clear()

    persona = SimpleNamespace(
        id=uuid4(), model_id=model.id, included_measure_ids=[],
        included_dimension_ids=[], included_hierarchy_ids=[], default_filters={},
        includes_hidden_columns=False, bypass_row_security=False,
    )
    rule = SimpleNamespace(
        id=uuid4(), name="region", dimension_path="region",
        rule_type="user_mapping", predicate_expression=None,
        applies_to_roles=[], mapping_table_id=uuid4(),
        mapping_user_column="email", mapping_value_column="region",
        is_enabled=True, attribute_source="user_identity", attribute_claim_name=None,
    )

    class Result:
        def scalars(self):
            return ScalarResult()

    class ScalarResult:
        def all(self):
            return [rule]

    class Db:
        async def get(self, *_args):
            return persona

        async def execute(self, *_args):
            return Result()

    monkeypatch.setattr(personas, "_restricted_columns_by_persona",
                        AsyncMock(return_value={persona.id: []}))
    db = Db()

    async def verdict(bearer):
        return await kpis._kpi_binds_for_persona(
            node, db=db, model=model, persona_id=str(persona.id) if with_persona else None,
            bearer=bearer, kpis_by_id={node.id: node},
            measures=[measure],
        )

    first = create_access_token("north@example.com", "tenant", role="viewer",
                                token_version=1, expire_minutes=30)
    new_login = create_access_token("north@example.com", "tenant", role="viewer",
                                    token_version=2, expire_minutes=30)
    different_user = create_access_token("south@example.com", "tenant", role="viewer",
                                         expire_minutes=30)
    other_tenant = create_access_token("north@example.com", "other-tenant",
                                       role="viewer", expire_minutes=30)
    assert await verdict(first)
    assert await verdict(new_login)
    # Without a persona row there is no versioned policy fingerprint. Each
    # request must re-probe the router, even after a login for the same user.
    expected = [first] if with_persona else [first, new_login]
    assert calls == expected
    assert await verdict(different_user)
    assert calls == [*expected, different_user]
    assert await verdict(other_tenant)
    assert calls == [*expected, different_user, other_tenant]


@pytest.mark.asyncio
async def test_served_snapshot_is_loaded_once_per_deploy_identity(monkeypatch):
    model = SimpleNamespace(id=uuid4(), deployed_version_id=uuid4(), deploy_epoch=1)
    load = AsyncMock(return_value={"kpis": [], "measures": [], "dimensions": []})
    monkeypatch.setattr(kpi_deploy_resolver, "load_deployed_snapshot", load)
    kpi_deploy_resolver._SNAPSHOT_CACHE.clear()
    await kpi_deploy_resolver._load_deployed_snapshot(object(), model)
    await kpi_deploy_resolver._load_deployed_snapshot(object(), model)
    assert load.await_count == 1
    model.deploy_epoch = 2
    await kpi_deploy_resolver._load_deployed_snapshot(object(), model)
    assert load.await_count == 2


@pytest.mark.asyncio
async def test_default_persona_rechecks_live_policy_without_redeploy(monkeypatch):
    model = SimpleNamespace(id=uuid4(), slug="sales", deployed_version_id=uuid4(), deploy_epoch=1)
    node = SimpleNamespace(
        id=uuid4(), name="Revenue", expression='measure("Revenue")',
        kpi_type="simple_measure", parent_kpi_id=None, target_expression=None,
        target_type="static", target_measure_id=None, business_definition=None,
        at_grain=None, non_additive_agg=None, carry_forward=False, inner_agg=None,
        inner_grain=None, outer_agg=None, calc_agg_mode="automatic",
        time_dimension_id=None,
    )
    measure = SimpleNamespace(id=uuid4(), name="Revenue", default_agg="sum")
    policy_allows = True
    probes = []

    async def batch(**kwargs):
        probes.append(kwargs["statements"])
        return [policy_allows] * len(kwargs["statements"])

    monkeypatch.setattr(kpis, "_build_evaluation_context", AsyncMock(
        return_value=SimpleNamespace(calc_agg_mode="automatic"),
    ))
    monkeypatch.setattr(kpis, "_resolve_time_column", AsyncMock(return_value=None))
    monkeypatch.setattr(kpis, "probe_binds_batch", batch)
    kpis._KPI_VISIBILITY_CACHE.clear()
    kwargs = dict(
        db=object(), model=model, persona_id=None, bearer="default-persona-token",
        current_user=CurrentUser("user", "tenant", "user@example.com", role="viewer"),
        kpis_by_id={node.id: node}, measures=[measure],
    )

    assert await kpis._kpi_binds_for_persona(node, **kwargs) is True
    policy_allows = False  # effective live RLS changed; deployed model identity did not
    assert await kpis._kpi_binds_for_persona(node, **kwargs) is False
    assert len(probes) == 2


@pytest.mark.asyncio
async def test_policy_fingerprint_tracks_allow_lists_filters_cls_and_rls(monkeypatch):
    persona = SimpleNamespace(
        id=uuid4(), model_id=uuid4(), included_measure_ids=[],
        included_dimension_ids=[], included_hierarchy_ids=[],
        default_filters={}, includes_hidden_columns=False,
        bypass_row_security=False,
    )
    rule = SimpleNamespace(
        id=uuid4(), name="region", dimension_path="region",
        rule_type="role_predicate", predicate_expression="region = 'A'",
        applies_to_roles=["viewer"], mapping_table_id=None,
        mapping_user_column=None, mapping_value_column=None,
        is_enabled=True, attribute_source="jwt_role", attribute_claim_name=None,
    )
    restricted = []

    class Result:
        def scalars(self):
            return ScalarResult()

    class ScalarResult:

        def all(self):
            return [rule]

    class Db:
        async def get(self, *_args):
            return persona

        async def execute(self, *_args):
            return Result()

    async def columns(*_args):
        return {persona.id: restricted}

    monkeypatch.setattr(personas, "_restricted_columns_by_persona", columns)
    async def fingerprint():
        return await kpis._kpi_policy_fingerprint(Db(), str(persona.id))

    original = await fingerprint()
    persona.included_measure_ids = [str(uuid4())]
    changed = await fingerprint()
    assert changed != original
    persona.default_filters = {"region": "B"}
    next_hash = await fingerprint()
    assert next_hash != changed
    restricted.append(uuid4())
    changed = await fingerprint()
    assert changed != next_hash
    rule.predicate_expression = "region = 'C'"
    assert await fingerprint() != changed

    role_user = CurrentUser("1", "tenant", "same@example.com", role="viewer",
                            roles=["north"], groups=["finance"],
                            claims={"scope": "reports:north"})
    new_login = CurrentUser("1", "tenant", "same@example.com", role="viewer",
                            roles=["north"], groups=["finance"],
                            claims={"scope": "reports:north"})
    role_key = await kpis._kpi_policy_fingerprint(Db(), str(persona.id), role_user)
    assert role_key == await kpis._kpi_policy_fingerprint(Db(), str(persona.id), new_login)
    assert role_key != await kpis._kpi_policy_fingerprint(
        Db(), str(persona.id), CurrentUser("2", "tenant", "same@example.com",
                                            role="viewer", roles=["south"]),
    )
    rule.attribute_source = "idp_group"
    group_key = await kpis._kpi_policy_fingerprint(Db(), str(persona.id), role_user)
    role_user.groups = ["sales"]
    assert group_key != await kpis._kpi_policy_fingerprint(Db(), str(persona.id), role_user)
    rule.attribute_source = "oidc_scope"
    rule.attribute_claim_name = "scope"
    claim_key = await kpis._kpi_policy_fingerprint(Db(), str(persona.id), role_user)
    role_user.claims = {"scope": "reports:south"}
    assert claim_key != await kpis._kpi_policy_fingerprint(Db(), str(persona.id), role_user)


def test_transitive_child_sql_fields_change_verdict_definition_key():
    parent = SimpleNamespace(
        id=uuid4(), name="Parent", expression=None, target_expression=None,
        parent_kpi_id=None,
    )
    child = SimpleNamespace(
        id=uuid4(), name="Child", expression=None, target_expression=None,
        parent_kpi_id=parent.id, value_measure_id=uuid4(),
    )
    by_id = {parent.id: parent, child.id: child}

    def fingerprint():
        return kpis._kpi_dependency_cache_version(
            parent, {node.name: node for node in by_id.values()}, by_id, None,
        )

    first = fingerprint()
    child.value_measure_id = uuid4()
    assert fingerprint() != first
