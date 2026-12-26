"""Tests for the discoverMembers pipeline rewrite.

Validates that POST /discover/members routes through the central
LogicalQuery -> bind -> persona gate -> route -> execute -> log pipeline,
ensuring persona default filters, row-security, dialect translation,
and post-execution logging all work correctly.
"""
from __future__ import annotations

import types
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from jose import jwt

from shared.config.settings import get_settings
from src.ir.logical_query import BoundQuery, LogicalQuery, RouteDecision, SelectExpression


_settings = get_settings()
_MODEL_ID = str(uuid.uuid4())


def _mint_jwt(role: str = "member") -> str:
    payload = {
        "sub": "analyst@acme.test",
        "account_id": str(uuid.uuid4()),
        "tenant_id": "acme",
        "exp": datetime.now(timezone.utc) + timedelta(minutes=5),
        "role": role,
    }
    return jwt.encode(payload, _settings.JWT_SECRET_KEY, algorithm=_settings.JWT_ALGORITHM)


def _auth() -> dict:
    return {"Authorization": f"Bearer {_mint_jwt()}"}


def _async_gen(db):
    async def _gen(*args, **kwargs):
        yield db
    return _gen


def _make_model(model_id: str = _MODEL_ID):
    return types.SimpleNamespace(
        id=uuid.UUID(model_id),
        slug="test-model",
        display_name="Test Model",
        deployed_version_id="v1",
        status="active",
        aggregations_enabled=True,
    )


def _make_dimension(name: str, *, dim_id: str | None = None):
    return types.SimpleNamespace(
        id=dim_id or f"d-{name}",
        name=name,
        source_column_id=f"col-{name}",
        user_defined_attribute_id=None,
        is_invalid=False,
    )


def _make_persona(
    *,
    pid: uuid.UUID | None = None,
    default_filters: dict | None = None,
    bypass_row_security: bool = False,
    included_dimension_ids: list | None = None,
):
    return types.SimpleNamespace(
        id=pid or uuid.uuid4(),
        model_id=uuid.UUID(_MODEL_ID),
        name="Sales",
        included_measure_ids=[],
        included_dimension_ids=included_dimension_ids or [],
        included_hierarchy_ids=[],
        audience_roles=[],
        default_filters=default_filters or {},
        includes_hidden_columns=False,
        bypass_row_security=bypass_row_security,
    )


def _make_bound(dim_name: str = "Region", model=None):
    m = model or _make_model()
    dim = _make_dimension(dim_name)
    lq = LogicalQuery(
        model_id=_MODEL_ID,
        protocol="discover_members",
        raw_query=f"DISCOVER_MEMBERS({dim_name})",
        requested_measures=[],
        requested_dimensions=[dim_name],
        filters=[],
        grain=[],
        order_by=[(dim_name, "asc")],
        limit=1000,
        offset=None,
        query_fingerprint="test_fp",
        has_distinct=True,
        select_expressions=[
            SelectExpression(
                raw_text=dim_name,
                alias=None,
                classification="passthrough",
                agg_function=None,
                inner_column=dim_name,
                inner_literal=None,
            ),
        ],
    )
    return BoundQuery(
        logical_query=lq,
        model=m,
        resolved_measures=[],
        resolved_dimensions=[dim],
        resolved_filters=[],
        resolved_dimensions_by_name={dim_name: dim},
    )


def _make_decision(sql: str = 'SELECT DISTINCT "Region" FROM "fact" ORDER BY "Region" LIMIT 1000'):
    return RouteDecision(
        route_type="source",
        rewritten_query=sql,
        reason="force_route=source",
        aggregate_id=None,
        pocket_id=None,
    )


@pytest.fixture
async def client():
    from src.main import app
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, raise_app_exceptions=True),
        base_url="http://testserver",
    ) as ac:
        yield ac


@pytest.fixture
def member_db():
    db = AsyncMock()
    db.execute.return_value = MagicMock(scalar_one_or_none=MagicMock(return_value=None))
    return db


class TestDiscoverMembersPipeline:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("column_type,literal", [
        ("uuid", "12345678-1234-5678-9012-123456789abc"),
        ("time", "12:34:56.123456"),
        ("timetz", "12:34:56.123456+01:30"),
        ("numeric", "12"),
        ("numeric", "12.00"),
        ("numeric", "12.3400"),
        ("numeric", "12.34"),
    ])
    async def test_f4_native_postgres_member_discovery_keeps_lossless_reference(self, client, column_type, literal):
        import os
        import asyncpg
        from datetime import time
        from decimal import Decimal
        from shared.typed_member_ref import decode_member_key_token
        from src.api.routes import _wizard_member_ref

        # The CI runner supplies its disposable database; no application tables
        # or source credentials are involved in this native-driver boundary.
        dsn = os.environ["TESSALLITE_VERSIONING_DB_URL"].replace("postgresql+asyncpg://", "postgresql://")
        conn = await asyncpg.connect(dsn)
        try:
            value = await conn.fetchval(f"SELECT $1::{column_type}", (
                uuid.UUID(literal) if column_type == "uuid" else
                Decimal(literal) if column_type == "numeric" else time.fromisoformat(literal)
            ))
        finally:
            await conn.close()
        bound = _make_bound("Region")
        db = AsyncMock()
        db.execute = AsyncMock(return_value=MagicMock(
            all=MagicMock(return_value=[]), scalar_one_or_none=MagicMock(return_value=None),
        ))
        with (
            patch('shared.db.session.get_tenant_db', _async_gen(db)),
            patch('shared.auth.project_access.load_authorized_model', AsyncMock(return_value=None)),
            patch("src.security.persona_gate.resolve_execution_persona", AsyncMock(return_value=None)),
            patch('src.security.persona_gate.bind_query_with_persona_surface', AsyncMock(return_value=bound)),
            patch('src.security.persona_gate.apply_persona_gate', AsyncMock(return_value=None)),
            patch('src.routing.router.route_query', AsyncMock(return_value=_make_decision())),
            patch("src.api.routed_execution.execute_routed_query", AsyncMock(
                return_value=([{"Region": value}], 0, ["Region"], MagicMock()),
            )),
            patch('src.logging.query_logger.log_query', AsyncMock()),
        ):
            response = await client.post("/api/v1/discover/members", headers=_auth(),
                                         json={"model_id": _MODEL_ID, "dimension_name": "Region"})
        assert response.status_code == 200, response.text
        member, = response.json()["members"]
        assert member["member_ref"] == _wizard_member_ref("Region", value)
        token = member["member_ref"].rsplit("[", 1)[-1].removesuffix("]")
        decoded = decode_member_key_token(token)
        assert decoded == value
        if column_type == "numeric":
            # Bug-12442: identity drops numeric scale, presentation retains it.
            expected_type = int if value == value.to_integral_value() else Decimal
            assert type(decoded) is expected_type
            assert member["value"] == str(value)
            assert member["name"] == str(value)
            assert str(decoded) == ("12" if value == 12 else "12.34")
        else:
            assert isinstance(decoded, uuid.UUID if column_type == "uuid" else time)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "children,expected_members,expected_global_denial",
        [
            (
                [("allowed", [7], ["allow-north"]), ("denied", [], ["__deny_all__"])],
                [7],
                False,
            ),
            (
                [("allowed-empty", [], ["allow-empty"]), ("denied", [], ["__deny_all__"])],
                [],
                False,
            ),
            (
                [("denied-a", [], ["__deny_all__"]), ("denied-b", [], ["__deny_all__"])],
                [],
                True,
            ),
        ],
        ids=["allowed-plus-denied", "allowed-empty-plus-denied", "all-denied"],
    )
    async def test_conformed_member_union_reports_denial_only_when_all_children_denied(
        self, monkeypatch, children, expected_members, expected_global_denial,
    ):
        """A denied sibling must not hide members admitted by another child."""
        from src.api import routes

        model = _make_model()
        model.deployed_version_id = "version-1"
        db = AsyncMock()
        user = routes.CurrentUser("fixture", "fixture", "fixture@example.test", role="viewer")
        surface = routes.FieldSurface(
            measures=[], dimensions=[], hierarchies=[], deployed_version_id="version-1",
            grouping=routes.FieldGrouping(mode="multiple", conformed_dimensions=[{
                "id": "shared", "name": "Region", "data_type": "INTEGER",
                "bindings": [
                    {"fact_group_id": group, "dimension": {"id": group, "name": "Region"}}
                    for group, _, _ in children
                ],
            }]),
        )
        monkeypatch.setattr('shared.config.settings.get_settings', lambda: types.SimpleNamespace(MEMBER_DISCOVERY_LIMIT=100))
        monkeypatch.setattr('src.semantic.snapshot_resolver.resolve_deployed_shape', AsyncMock(return_value=types.SimpleNamespace(conformed_dimensions=[{'name': 'Region'}])))
        monkeypatch.setattr('src.api.field_surface.persona_field_surface', AsyncMock(return_value=(surface, True)))

        async def child_discovery(body, _db, **_kwargs):
            group = body.fact_group_id
            _, values, rules = next(item for item in children if item[0] == group)
            return routes.DiscoverMembersResponse(
                members=[{"name": value, "key": value, "value": value} for value in values],
                levels=["Region"], complete=True, security_rules_applied=rules,
                executed_deployed_version_id="version-1", executed_deploy_epoch=7,
            )

        monkeypatch.setattr('src.api.discover_members._handle_discover_members', child_discovery)
        response = await routes._conformed_member_domain(
            routes.DiscoverMembersRequest(model_id=str(model.id), dimension_name="Region", limit=100),
            db, model=model, current_user=user, effective_user=user, persona=None, principal=None,
        )

        assert [member["value"] for member in response.members] == expected_members
        assert all(member["member_ref"] == routes._wizard_member_ref("Region", member["value"])
                   for member in response.members)
        assert ("__deny_all__" in response.security_rules_applied) is expected_global_denial
        # Non-denial child rules remain attributable even when sibling denial
        # must not become a global denial.
        if not expected_global_denial:
            assert all(rule in response.security_rules_applied for _, _, rules in children
                       for rule in rules if rule != "__deny_all__")

    @pytest.mark.parametrize("value,token", [
        (9007199254740993, "~TessalliteKey:v1:~i:OTAwNzE5OTI1NDc0MDk5Mw"),
        (1.0, "~TessalliteKey:v1:~f:MS4w"),
        (True, "~TessalliteKey:v1:~b:dHJ1ZQ"),
        (None, "~TessalliteKey:v1:~n:bnVsbA"),
        ("", "~TessalliteKey:v1:~s:IiI"),
    ])
    def test_member_ref_preserves_typed_xmla_identity(self, value, token):
        from src.api.routes import _wizard_member_ref

        assert _wizard_member_ref("Region", value) == f"[Region].[Region].[{token}]"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("limit,complete", [(1, True), (2, True), (3, False)])
    async def test_conformed_prefix_at_cap_uses_the_typed_discovery_owner(
        self, monkeypatch, member_db, limit, complete,
    ):
        """Bug-11813: the merge and real child agree on its internal spare."""
        import src.api.query_execution as qr_query_execution

        from src.api import routes
        from src.parsing.sql_parser import parse_sql_to_ir
        model = _make_model()
        model.deployed_version_id = "version-1"
        db = member_db
        db.get.return_value = model
        user = routes.CurrentUser("fixture", "fixture", "fixture@example.test", role="viewer")
        surface = routes.FieldSurface(
            measures=[], dimensions=[], hierarchies=[], deployed_version_id="version-1",
            grouping=routes.FieldGrouping(mode="multiple", conformed_dimensions=[{
                "id": "shared", "name": "Region", "data_type": "INTEGER",
                "bindings": [{"fact_group_id": group, "dimension": {"id": group, "name": "Region"}}
                             for group in ("a", "b")],
            }]),
        )
        monkeypatch.setattr('shared.config.settings.get_settings', lambda: types.SimpleNamespace(MEMBER_DISCOVERY_LIMIT=2))
        deployed_shape = types.SimpleNamespace(
            conformed_dimensions=[{'name': 'Region'}],
            dimensions=[types.SimpleNamespace(name="Region", source_column_id="region-column",
                                              user_defined_attribute_id=None)],
            columns_by_id={"region-column": {"data_type": "integer"}},
            user_defined_attribute_rows=[],
        )
        monkeypatch.setattr('src.semantic.snapshot_resolver.resolve_deployed_shape', AsyncMock(return_value=deployed_shape))
        monkeypatch.setattr('src.api.field_surface.persona_field_surface', AsyncMock(return_value=(surface, True)))

        async def source_result(body, _db, **_kwargs):
            assert body.model_fact_groups[str(model.id)] == body.fact_group_id
            assert body.session_vars == {"app.cutoff": "2026"}
            parsed = parse_sql_to_ir(body.raw_query, _MODEL_ID)
            values = {"a": [None, 2, 5, 6], "b": [None, 3, 4, 9]}[body.fact_group_id]
            rows = [{"Region": value} for value in values[:parsed.limit]]
            return routes.ExecuteResponse(
                rows=rows, columns=["Region"], route_type="source", aggregate_id=None,
                execution_ms=1, bytes_processed=0, rows_returned=len(rows),
                executed_deployed_version_id="version-1", executed_deploy_epoch=7,
            )

        monkeypatch.setattr(qr_query_execution, "_handle_execute", source_result)
        response = await routes._conformed_member_domain(
            routes.DiscoverMembersRequest(model_id=str(model.id), dimension_name="Region", limit=limit,
                                         session_vars={"app.cutoff": "2026"}),
            db, model=model, current_user=user, effective_user=user, persona=None, principal=None,
        )
        assert [member["value"] for member in response.members] == [2, 3][:min(limit, 2)]
        assert response.complete is complete

    @pytest.mark.asyncio
    @pytest.mark.parametrize("include_lookahead,rows,truncated,expected,complete", [
        (False, [None, 2, 3], False, [None, 2], False),
        (True, [None, 2, 3], False, [None, 2, 3], True),
        (True, [None, 2], True, [None, 2], False),
        (True, [None, 2], False, [None, 2], True),
    ])
    async def test_member_cap_spare_key_is_internal_to_conformed_merge(
        self, monkeypatch, member_db, include_lookahead, rows, truncated, expected, complete,
    ):
        """Bug-11813/12064: only the internal merge receives the spare key;
        a public request for three is incomplete when only two are returned.
        """
        import src.api.query_execution as qr_query_execution

        from src.api import routes
        monkeypatch.setattr('shared.config.settings.get_settings', lambda: types.SimpleNamespace(MEMBER_DISCOVERY_LIMIT=2))
        db = member_db
        db.get.return_value = _make_model()
        execute = AsyncMock(return_value=routes.ExecuteResponse(
            rows=[{"Region": value} for value in rows], columns=["Region"], route_type="source",
            aggregate_id=None, execution_ms=1, bytes_processed=0, rows_returned=len(rows),
            truncated=truncated, executed_deployed_version_id="version-1", executed_deploy_epoch=7,
        ))
        with patch.object(qr_query_execution, "_handle_execute", execute):
            response = await routes._handle_discover_members(
                routes.DiscoverMembersRequest(
                    model_id=_MODEL_ID, dimension_name="Region", limit=3,
                    execution_context=True,
                ), db, current_user=types.SimpleNamespace(email="fixture", tenant_id="fixture"),
                include_lookahead=include_lookahead,
            )
        assert [member["value"] for member in response.members] == expected
        assert response.complete is complete
        from src.parsing.sql_parser import parse_sql_to_ir
        assert parse_sql_to_ir(execute.await_args.args[0].raw_query, _MODEL_ID).limit == 3

    @pytest.mark.parametrize("limit,values,truncated,complete", [
        (1, [1, 2], False, True),
        (1, [1], True, True),
        (2, [1, 2, 3], False, True),
        (2, [1], False, True),
        (2, [1], True, False),
        (3, [1, 2, 3], False, False),
        (3, [1, 2, 3], True, False),
        (3, [1, 2], False, True),
        (3, [1, 2], True, False),
        (3, [], False, True),
        (3, [], True, False),
        (None, [1, 2], False, True),
        (None, [1, 2, 3], False, False),
        (None, [1, 2], True, False),
    ])
    async def test_requested_prefix_completeness_respects_public_cap(
        self, monkeypatch, member_db, limit, values, truncated, complete,
    ):
        """Bug-12064: prove the original prefix or exhaustion within the cap."""
        import src.api.query_execution as qr_query_execution

        from src.api import routes
        monkeypatch.setattr('shared.config.settings.get_settings', lambda: types.SimpleNamespace(MEMBER_DISCOVERY_LIMIT=2))
        db = member_db
        db.get.return_value = _make_model()
        result = routes.ExecuteResponse(
            rows=[{"Region": value} for value in values], columns=["Region"], route_type="source",
            aggregate_id=None, execution_ms=1, bytes_processed=0, rows_returned=len(values), truncated=truncated,
        )
        with patch.object(qr_query_execution, "_handle_execute", AsyncMock(return_value=result)):
            response = await routes._handle_discover_members(
                routes.DiscoverMembersRequest(model_id=_MODEL_ID, dimension_name="Region",
                                             limit=limit, execution_context=True),
                db, current_user=types.SimpleNamespace(email="fixture", tenant_id="fixture"),
            )
        assert [member["value"] for member in response.members] == values[:min(limit or 2, 2)]
        assert response.complete is complete

    @pytest.mark.asyncio
    @pytest.mark.parametrize("limit,rows,truncated,complete", [
        (None, [{"Region": "EU"}, {"Region": "US"}], False, True),
        (None, [{"Region": "EU"}], True, False),
        (2, [{"Region": "EU"}, {"Region": "US"}], False, True),
        # Bug-11543: with a limit, complete means "exactly the first members".
        (2, [{"Region": "EU"}, {"Region": "US"}, {"Region": "ZZ"}], False, True),
        (2, [{"Region": "EU"}], True, False),
    ])
    async def test_complete_context_reuses_execute_identity_limits_and_caller(
        self, member_db, limit, rows, truncated, complete,
    ):
        import src.api.query_execution as qr_query_execution

        from src.api import routes
        db = member_db
        db.get.return_value = _make_model()
        persona = _make_persona()
        principal = object()
        user = types.SimpleNamespace(email="caller@example.test", tenant_id="fixture")
        execute = AsyncMock(return_value=routes.ExecuteResponse(
            rows=rows, columns=["Region"], route_type="source", aggregate_id=None,
            execution_ms=1, bytes_processed=0, rows_returned=len(rows), truncated=truncated,
            executed_deployed_version_id="version-1", executed_deploy_epoch=7,
            security_rules_applied=["fixture-rls"],
        ))
        with patch.object(qr_query_execution, "_handle_execute", execute):
            response = await routes._handle_discover_members(
                routes.DiscoverMembersRequest(
                    model_id=_MODEL_ID, dimension_name="Region", limit=limit,
                    execution_context=True, session_vars={"app.cutoff": "2026"},
                    expected_deployed_version_id="version-1",
                ), db, current_user=user, persona=persona, principal=principal,
            )
        assert response.complete is complete
        assert response.executed_deployed_version_id == "version-1"
        assert response.executed_deploy_epoch == 7
        assert response.security_rules_applied == ["fixture-rls"]
        cap = limit or routes._get_settings().MEMBER_DISCOVERY_LIMIT
        assert [member["value"] for member in response.members] == [row["Region"] for row in rows[:cap]]
        body, actual_db = execute.await_args.args
        assert actual_db is db
        assert body.session_vars == {"app.cutoff": "2026"}
        assert body.expected_deployed_version_id == "version-1"
        assert execute.await_args.kwargs["principal"] is principal
        assert execute.await_args.kwargs["persona"] is persona
        assert execute.await_args.kwargs["current_user"] is user
        from src.parsing.sql_parser import parse_sql_to_ir
        query = parse_sql_to_ir(body.raw_query, _MODEL_ID)
        assert query.limit == cap + 1 and query.grain == ["Region"]
        assert query.order_by == [("Region", "asc")]

    @pytest.mark.asyncio
    async def test_complete_context_preserves_owner_size_refusal(self, member_db):
        import src.api.query_execution as qr_query_execution

        from fastapi import HTTPException
        from src.api import routes
        db = member_db
        db.get.return_value = _make_model()
        with patch.object(qr_query_execution, "_handle_execute", AsyncMock(side_effect=HTTPException(
            status_code=413, detail="Result exceeds memory budget",
        ))):
            with pytest.raises(HTTPException) as error:
                await routes._handle_discover_members(
                    routes.DiscoverMembersRequest(
                        model_id=_MODEL_ID, dimension_name="Region", execution_context=True,
                    ), db, current_user=types.SimpleNamespace(email="fixture", tenant_id="fixture"),
                )
        assert error.value.status_code == 413

    def test_member_route_has_no_separate_persona_id_check(self):
        import inspect
        from src.api.routes import discover_members

        source = inspect.getsource(discover_members)
        assert "included_dimension_ids" not in source
        assert "select(Dimension)" not in source

    @pytest.mark.asyncio
    async def test_persona_bound_member_discovery_returns_members(self, client):
        """A deployed dimension accepted by the bind is not vetoed by live IDs."""
        bound = _make_bound()
        persona = _make_persona(included_dimension_ids=[str(uuid.uuid4())])
        db = AsyncMock()
        db.execute = AsyncMock(return_value=MagicMock(
            all=MagicMock(return_value=[]),
            scalar_one_or_none=MagicMock(return_value=None),
        ))
        db.flush = AsyncMock()
        execute = AsyncMock(return_value=([{"Region": "US"}], 0, ["Region"], MagicMock()))

        with (
            patch('shared.db.session.get_tenant_db', _async_gen(db)),
            patch('shared.auth.project_access.load_authorized_model', AsyncMock(return_value=None)),
            patch("src.security.persona_gate.resolve_execution_persona", AsyncMock(return_value=persona)),
            patch('src.security.persona_gate.bind_query_with_persona_surface', AsyncMock(return_value=bound)),
            patch('src.security.persona_gate.merge_default_filters', MagicMock()),
            patch('src.routing.router.route_query', AsyncMock(return_value=_make_decision())),
            patch("src.api.routed_execution.execute_routed_query", execute),
            patch('src.logging.query_logger.log_query', AsyncMock()),
        ):
            resp = await client.post(
                "/api/v1/discover/members",
                json={"model_id": _MODEL_ID, "dimension_name": "Region"},
                headers=_auth(),
            )

        assert resp.status_code == 200, resp.text
        assert resp.json()["members"][0]["name"] == "US"
        execute.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_persona_member_discovery_stops_on_bind_refusal(self, client):
        from fastapi import HTTPException

        persona = _make_persona(included_dimension_ids=[str(uuid.uuid4())])
        db = AsyncMock()
        refusal = HTTPException(status_code=403, detail="Dimension unavailable")
        execute = AsyncMock()
        with (
            patch('shared.db.session.get_tenant_db', _async_gen(db)),
            patch('shared.auth.project_access.load_authorized_model', AsyncMock(return_value=None)),
            patch("src.security.persona_gate.resolve_execution_persona", AsyncMock(return_value=persona)),
            patch('src.security.persona_gate.bind_query_with_persona_surface', AsyncMock(side_effect=refusal)),
            patch("src.api.routed_execution.execute_routed_query", execute),
            patch('src.api.query_failure_log._log_preexec_failure', AsyncMock()),
        ):
            resp = await client.post(
                "/api/v1/discover/members",
                json={"model_id": _MODEL_ID, "dimension_name": "Region"},
                headers=_auth(),
            )
        assert resp.status_code == 403
        assert resp.json() == {"detail": "Dimension unavailable"}
        execute.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_routes_through_central_pipeline(self, client):
        """bind, route, execute, log are all called in sequence."""
        bound = _make_bound()
        decision = _make_decision()
        rows = [{"Region": "US"}, {"Region": "UK"}]
        db = AsyncMock()
        db.execute = AsyncMock(return_value=MagicMock(
            all=MagicMock(return_value=[]),
            scalar_one_or_none=MagicMock(return_value=None),
        ))
        db.flush = AsyncMock()

        mock_bind = AsyncMock(return_value=bound)
        mock_route = AsyncMock(return_value=decision)
        mock_execute = AsyncMock(return_value=(rows, 0, ["Region"], MagicMock()))
        mock_log = AsyncMock()
        mock_persona_resolve = AsyncMock(return_value=None)

        with (
            patch('shared.db.session.get_tenant_db', _async_gen(db)),
            patch('shared.auth.project_access.load_authorized_model', AsyncMock(return_value=None)),
            patch("src.security.persona_gate.resolve_execution_persona", mock_persona_resolve),
            patch('src.security.persona_gate.bind_query_with_persona_surface', mock_bind),
            patch('src.security.persona_gate.apply_persona_gate', AsyncMock(return_value=None)),
            patch('src.routing.router.route_query', mock_route),
            patch("src.api.routed_execution.execute_routed_query", mock_execute),
            patch('src.logging.query_logger.log_query', mock_log),
        ):
            resp = await client.post(
                "/api/v1/discover/members",
                json={"model_id": _MODEL_ID, "dimension_name": "Region"},
                headers=_auth(),
            )

        assert resp.status_code == 200
        data = resp.json()
        assert len(data["members"]) == 2
        assert data["members"][0]["name"] == "US"
        assert data["members"][1]["name"] == "UK"

        mock_bind.assert_awaited_once()
        assert mock_bind.call_args.kwargs["defer_fact_group_selection"] is True
        mock_route.assert_awaited_once()
        route_kwargs = mock_route.call_args
        # Member discovery routes like a normal SELECT DISTINCT: no force_route,
        # so a covering aggregate can serve it (fast) while filtered pockets are
        # rejected by the pocket matcher (the query carries no filters) and
        # restricted personas are forced to source by route_query itself.
        assert route_kwargs.kwargs.get("force_route") is None
        assert route_kwargs.kwargs.get("principal") is not None

        mock_execute.assert_awaited_once()
        mock_log.assert_awaited_once()
        log_kwargs = mock_log.call_args.kwargs
        assert log_kwargs["rows_returned"] == 2
        assert log_kwargs["user_identity"] == "analyst@acme.test"

    @pytest.mark.asyncio
    async def test_persona_default_filters_merged(self, client):
        """merge_default_filters is called when persona has defaults."""
        bound = _make_bound()
        decision = _make_decision()
        persona = _make_persona(default_filters={"Country": "US"})
        db = AsyncMock()
        db.execute = AsyncMock(return_value=MagicMock(
            all=MagicMock(return_value=[]),
            scalar_one_or_none=MagicMock(return_value=None),
        ))
        db.flush = AsyncMock()

        mock_merge = MagicMock(return_value=["Country"])

        with (
            patch('shared.db.session.get_tenant_db', _async_gen(db)),
            patch('shared.auth.project_access.load_authorized_model', AsyncMock(return_value=None)),
            patch("src.security.persona_gate.resolve_execution_persona", AsyncMock(return_value=persona)),
            patch('src.security.persona_gate.bind_query_with_persona_surface', AsyncMock(return_value=bound)),
            patch('src.security.persona_gate.apply_persona_gate', AsyncMock(return_value=persona)),
            patch('src.security.persona_gate.merge_default_filters', mock_merge),
            patch('src.routing.router.route_query', AsyncMock(return_value=decision)),
            patch("src.api.routed_execution.execute_routed_query", AsyncMock(return_value=([], 0, ["Region"], MagicMock()))),
            patch('src.logging.query_logger.log_query', AsyncMock()),
        ):
            resp = await client.post(
                "/api/v1/discover/members",
                json={"model_id": _MODEL_ID, "dimension_name": "Region"},
                headers=_auth(),
            )

        assert resp.status_code == 200
        mock_merge.assert_called_once_with(persona, bound)

    @pytest.mark.asyncio
    async def test_row_security_applied_via_route(self, client):
        """Principal is passed to route_query for row-security compilation."""
        bound = _make_bound()
        decision = _make_decision()
        db = AsyncMock()
        db.execute = AsyncMock(return_value=MagicMock(
            all=MagicMock(return_value=[]),
            scalar_one_or_none=MagicMock(return_value=None),
        ))
        db.flush = AsyncMock()

        mock_route = AsyncMock(return_value=decision)

        with (
            patch('shared.db.session.get_tenant_db', _async_gen(db)),
            patch('shared.auth.project_access.load_authorized_model', AsyncMock(return_value=None)),
            patch("src.security.persona_gate.resolve_execution_persona", AsyncMock(return_value=None)),
            patch('src.security.persona_gate.bind_query_with_persona_surface', AsyncMock(return_value=bound)),
            patch('src.security.persona_gate.apply_persona_gate', AsyncMock(return_value=None)),
            patch('src.routing.router.route_query', mock_route),
            patch("src.api.routed_execution.execute_routed_query", AsyncMock(return_value=([], 0, [], MagicMock()))),
            patch('src.logging.query_logger.log_query', AsyncMock()),
        ):
            resp = await client.post(
                "/api/v1/discover/members",
                json={"model_id": _MODEL_ID, "dimension_name": "Region"},
                headers=_auth(),
            )

        assert resp.status_code == 200
        principal = mock_route.call_args.kwargs["principal"]
        assert principal is not None
        assert principal.user_identity == "analyst@acme.test"

    @pytest.mark.asyncio
    async def test_log_query_called_after_execution(self, client):
        """QueryLog is written post-execution with real elapsed/row values."""
        bound = _make_bound()
        decision = _make_decision()
        rows = [{"Region": "US"}, {"Region": "UK"}, {"Region": "DE"}]
        db = AsyncMock()
        db.execute = AsyncMock(return_value=MagicMock(
            all=MagicMock(return_value=[]),
            scalar_one_or_none=MagicMock(return_value=None),
        ))
        db.flush = AsyncMock()

        mock_log = AsyncMock()

        with (
            patch('shared.db.session.get_tenant_db', _async_gen(db)),
            patch('shared.auth.project_access.load_authorized_model', AsyncMock(return_value=None)),
            patch("src.security.persona_gate.resolve_execution_persona", AsyncMock(return_value=None)),
            patch('src.security.persona_gate.bind_query_with_persona_surface', AsyncMock(return_value=bound)),
            patch('src.security.persona_gate.apply_persona_gate', AsyncMock(return_value=None)),
            patch('src.routing.router.route_query', AsyncMock(return_value=decision)),
            patch("src.api.routed_execution.execute_routed_query", AsyncMock(return_value=(rows, 1024, ["Region"], MagicMock()))),
            patch('src.logging.query_logger.log_query', mock_log),
        ):
            resp = await client.post(
                "/api/v1/discover/members",
                json={"model_id": _MODEL_ID, "dimension_name": "Region"},
                headers=_auth(),
            )

        assert resp.status_code == 200
        mock_log.assert_awaited_once()
        log_kw = mock_log.call_args.kwargs
        assert log_kw["rows_returned"] == 3
        assert log_kw["bytes_processed"] == 1024
        assert log_kw["execution_ms"] >= 0

    @pytest.mark.asyncio
    async def test_unknown_dimension_is_typed_422_not_empty(self, client):
        """SemanticBindingError from binder is a typed 422, not 500 and (Bug-10526)
        not an empty member list that reads as "no members"."""
        from src.ir.logical_query import SemanticBindingError
        db = AsyncMock()
        db.add = MagicMock()
        db.execute = AsyncMock(return_value=MagicMock(
            all=MagicMock(return_value=[]),
            scalar_one_or_none=MagicMock(return_value=None),
        ))

        with (
            patch('shared.db.session.get_tenant_db', _async_gen(db)),
            patch('shared.auth.project_access.load_authorized_model', AsyncMock(return_value=None)),
            patch("src.security.persona_gate.resolve_execution_persona", AsyncMock(return_value=None)),
            patch('src.security.persona_gate.bind_query_with_persona_surface', AsyncMock(side_effect=SemanticBindingError("Unknown column: 'FakeDim'"))),
        ):
            resp = await client.post(
                "/api/v1/discover/members",
                json={"model_id": _MODEL_ID, "dimension_name": "FakeDim"},
                headers=_auth(),
            )

        assert resp.status_code == 422
        assert resp.json()["detail"] == {
            "message": "Unknown column: 'FakeDim'", "error_type": "binding_error",
        }

    @pytest.mark.asyncio
    async def test_multi_group_refusal_is_clear_422_not_empty_success(self, client):
        """Unsupported composed discovery must not masquerade as no members."""
        from src.ir.logical_query import UnsupportedComposedQueryError

        message = (
            'Model "Sales" cannot answer this question: the chosen fact group does not hold every field '
            'of this question. Choose another fact group, or ask with fields this fact group holds.'
        )
        db = AsyncMock()
        db.add = MagicMock()
        db.execute = AsyncMock(return_value=MagicMock(
            all=MagicMock(return_value=[]),
            scalar_one_or_none=MagicMock(return_value=None),
        ))

        with (
            patch('shared.db.session.get_tenant_db', _async_gen(db)),
            patch('shared.auth.project_access.load_authorized_model', AsyncMock(return_value=None)),
            patch("src.security.persona_gate.resolve_execution_persona", AsyncMock(return_value=None)),
            patch('src.security.persona_gate.bind_query_with_persona_surface', AsyncMock(side_effect=UnsupportedComposedQueryError(message))),
        ):
            resp = await client.post(
                "/api/v1/discover/members",
                json={"model_id": _MODEL_ID, "dimension_name": "Region"},
                headers=_auth(),
            )

        assert resp.status_code == 422
        assert resp.json()["detail"] == {"message": message, "error_type": "composed_query_unsupported"}

    @pytest.mark.asyncio
    async def test_undeployed_model_returns_409(self, client):
        """ModelNotDeployedError surfaces as HTTP 409."""
        from src.ir.logical_query import ModelNotDeployedError
        db = AsyncMock()
        db.add = MagicMock()

        with (
            patch('shared.db.session.get_tenant_db', _async_gen(db)),
            patch('shared.auth.project_access.load_authorized_model', AsyncMock(return_value=None)),
            patch("src.security.persona_gate.resolve_execution_persona", AsyncMock(return_value=None)),
            patch('src.security.persona_gate.bind_query_with_persona_surface', AsyncMock(side_effect=ModelNotDeployedError('Model not deployed'))),
        ):
            resp = await client.post(
                "/api/v1/discover/members",
                json={"model_id": _MODEL_ID, "dimension_name": "Region"},
                headers=_auth(),
            )

        assert resp.status_code == 409

    @pytest.mark.asyncio
    async def test_logical_query_has_distinct_and_limit(self, client):
        """Synthetic LogicalQuery uses has_distinct=True and the configured
        member-discovery limit (Bug-5436a: was a hard-coded 1000)."""
        bound = _make_bound()
        decision = _make_decision()
        db = AsyncMock()
        db.execute = AsyncMock(return_value=MagicMock(
            all=MagicMock(return_value=[]),
            scalar_one_or_none=MagicMock(return_value=None),
        ))
        db.flush = AsyncMock()

        mock_bind = AsyncMock(return_value=bound)

        with (
            patch('shared.db.session.get_tenant_db', _async_gen(db)),
            patch('shared.auth.project_access.load_authorized_model', AsyncMock(return_value=None)),
            patch("src.security.persona_gate.resolve_execution_persona", AsyncMock(return_value=None)),
            patch('src.security.persona_gate.bind_query_with_persona_surface', mock_bind),
            patch('src.security.persona_gate.apply_persona_gate', AsyncMock(return_value=None)),
            patch('src.routing.router.route_query', AsyncMock(return_value=decision)),
            patch("src.api.routed_execution.execute_routed_query", AsyncMock(return_value=([], 0, [], MagicMock()))),
            patch('src.logging.query_logger.log_query', AsyncMock()),
        ):
            resp = await client.post(
                "/api/v1/discover/members",
                json={"model_id": _MODEL_ID, "dimension_name": "Region"},
                headers=_auth(),
            )

        assert resp.status_code == 200
        lq = mock_bind.call_args.args[0]
        assert isinstance(lq, LogicalQuery)
        assert lq.has_distinct is True
        from shared.config.settings import get_settings
        assert lq.limit == get_settings().MEMBER_DISCOVERY_LIMIT + 1
        assert lq.requested_measures == []
        assert lq.requested_dimensions == ["Region"]
        assert lq.protocol == "discover_members"

    @pytest.mark.asyncio
    async def test_persona_id_passed_to_log(self, client):
        """When persona is active, persona_id is included in log_query."""
        bound = _make_bound()
        decision = _make_decision()
        pid = uuid.uuid4()
        persona = _make_persona(pid=pid, default_filters={})
        db = AsyncMock()
        db.execute = AsyncMock(return_value=MagicMock(
            all=MagicMock(return_value=[]),
            scalar_one_or_none=MagicMock(return_value=None),
        ))
        db.flush = AsyncMock()

        mock_log = AsyncMock()

        with (
            patch('shared.db.session.get_tenant_db', _async_gen(db)),
            patch('shared.auth.project_access.load_authorized_model', AsyncMock(return_value=None)),
            patch("src.security.persona_gate.resolve_execution_persona", AsyncMock(return_value=persona)),
            patch('src.security.persona_gate.bind_query_with_persona_surface', AsyncMock(return_value=bound)),
            patch('src.security.persona_gate.apply_persona_gate', AsyncMock(return_value=persona)),
            patch('src.security.persona_gate.merge_default_filters', MagicMock(return_value=[])),
            patch('src.routing.router.route_query', AsyncMock(return_value=decision)),
            patch("src.api.routed_execution.execute_routed_query", AsyncMock(return_value=([], 0, [], MagicMock()))),
            patch('src.logging.query_logger.log_query', mock_log),
        ):
            resp = await client.post(
                "/api/v1/discover/members",
                json={"model_id": _MODEL_ID, "dimension_name": "Region"},
                headers=_auth(),
            )

        assert resp.status_code == 200
        mock_log.assert_awaited_once()
        assert mock_log.call_args.kwargs["persona_id"] == pid

    @pytest.mark.asyncio
    async def test_execution_timeout_returns_408(self, client):
        """QueryTimeoutError yields HTTP 408 and logs failure."""
        from shared.source_executor import QueryTimeoutError
        bound = _make_bound()
        decision = _make_decision()
        db = AsyncMock()
        db.execute = AsyncMock(return_value=MagicMock(
            all=MagicMock(return_value=[]),
            scalar_one_or_none=MagicMock(return_value=None),
        ))
        db.flush = AsyncMock()

        mock_log_failure = AsyncMock()

        with (
            patch('shared.db.session.get_tenant_db', _async_gen(db)),
            patch('shared.auth.project_access.load_authorized_model', AsyncMock(return_value=None)),
            patch("src.security.persona_gate.resolve_execution_persona", AsyncMock(return_value=None)),
            patch('src.security.persona_gate.bind_query_with_persona_surface', AsyncMock(return_value=bound)),
            patch('src.security.persona_gate.apply_persona_gate', AsyncMock(return_value=None)),
            patch('src.routing.router.route_query', AsyncMock(return_value=decision)),
            patch("src.api.routed_execution.execute_routed_query", AsyncMock(
                side_effect=QueryTimeoutError("Timed out")
            )),
            patch('src.api.query_failure_log._log_query_failure', mock_log_failure),
        ):
            resp = await client.post(
                "/api/v1/discover/members",
                json={"model_id": _MODEL_ID, "dimension_name": "Region"},
                headers=_auth(),
            )

        assert resp.status_code == 408
        mock_log_failure.assert_awaited_once()
        assert mock_log_failure.call_args.args[6] == "timeout"

    @pytest.mark.asyncio
    async def test_member_values_from_semantic_column_name(self, client):
        """Result rows keyed by semantic dim name, with fallback to first value."""
        bound = _make_bound("Product Category")
        decision = _make_decision()
        rows = [
            {"Product Category": "Electronics"},
            {"Product Category": "Clothing"},
        ]
        db = AsyncMock()
        db.execute = AsyncMock(return_value=MagicMock(
            all=MagicMock(return_value=[]),
            scalar_one_or_none=MagicMock(return_value=None),
        ))
        db.flush = AsyncMock()

        with (
            patch('shared.db.session.get_tenant_db', _async_gen(db)),
            patch('shared.auth.project_access.load_authorized_model', AsyncMock(return_value=None)),
            patch("src.security.persona_gate.resolve_execution_persona", AsyncMock(return_value=None)),
            patch('src.security.persona_gate.bind_query_with_persona_surface', AsyncMock(return_value=bound)),
            patch('src.security.persona_gate.apply_persona_gate', AsyncMock(return_value=None)),
            patch('src.routing.router.route_query', AsyncMock(return_value=decision)),
            patch("src.api.routed_execution.execute_routed_query", AsyncMock(return_value=(rows, 0, ["Product Category"], MagicMock()))),
            patch('src.logging.query_logger.log_query', AsyncMock()),
        ):
            resp = await client.post(
                "/api/v1/discover/members",
                json={"model_id": _MODEL_ID, "dimension_name": "Product Category"},
                headers=_auth(),
            )

        assert resp.status_code == 200
        members = resp.json()["members"]
        assert members[0]["name"] == "Electronics"
        assert members[1]["name"] == "Clothing"

    @pytest.mark.asyncio
    async def test_fallback_to_first_row_value(self, client):
        """When semantic name not in row keys, falls back to first value."""
        bound = _make_bound("Region")
        decision = _make_decision()
        rows = [{"region_col": "US"}]
        db = AsyncMock()
        db.execute = AsyncMock(return_value=MagicMock(
            all=MagicMock(return_value=[]),
            scalar_one_or_none=MagicMock(return_value=None),
        ))
        db.flush = AsyncMock()

        with (
            patch('shared.db.session.get_tenant_db', _async_gen(db)),
            patch('shared.auth.project_access.load_authorized_model', AsyncMock(return_value=None)),
            patch("src.security.persona_gate.resolve_execution_persona", AsyncMock(return_value=None)),
            patch('src.security.persona_gate.bind_query_with_persona_surface', AsyncMock(return_value=bound)),
            patch('src.security.persona_gate.apply_persona_gate', AsyncMock(return_value=None)),
            patch('src.routing.router.route_query', AsyncMock(return_value=decision)),
            patch("src.api.routed_execution.execute_routed_query", AsyncMock(return_value=(rows, 0, ["region_col"], MagicMock()))),
            patch('src.logging.query_logger.log_query', AsyncMock()),
        ):
            resp = await client.post(
                "/api/v1/discover/members",
                json={"model_id": _MODEL_ID, "dimension_name": "Region"},
                headers=_auth(),
            )

        assert resp.status_code == 200
        members = resp.json()["members"]
        assert members[0]["name"] == "US"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("message", "expected_status", "expected_error_type"),
        [
            ("Connection refused", 503, "source_unreachable"),
            ("Unexpected failure", 502, "execution_error"),
        ],
    )
    async def test_execution_failure_logs_source_outcome(
        self, client, message, expected_status, expected_error_type,
    ):
        bound = _make_bound()
        decision = _make_decision()
        db = AsyncMock()
        db.execute = AsyncMock(return_value=MagicMock(
            all=MagicMock(return_value=[]),
            scalar_one_or_none=MagicMock(return_value=None),
        ))
        db.flush = AsyncMock()

        mock_log_failure = AsyncMock()

        with (
            patch('shared.db.session.get_tenant_db', _async_gen(db)),
            patch('shared.auth.project_access.load_authorized_model', AsyncMock(return_value=None)),
            patch("src.security.persona_gate.resolve_execution_persona", AsyncMock(return_value=None)),
            patch('src.security.persona_gate.bind_query_with_persona_surface', AsyncMock(return_value=bound)),
            patch('src.security.persona_gate.apply_persona_gate', AsyncMock(return_value=None)),
            patch('src.routing.router.route_query', AsyncMock(return_value=decision)),
            patch("src.api.routed_execution.execute_routed_query", AsyncMock(
                side_effect=RuntimeError(message)
            )),
            patch('src.api.query_failure_log._log_query_failure', mock_log_failure),
        ):
            resp = await client.post(
                "/api/v1/discover/members",
                json={"model_id": _MODEL_ID, "dimension_name": "Region"},
                headers=_auth(),
            )

        assert resp.status_code == expected_status
        mock_log_failure.assert_awaited_once()
        assert mock_log_failure.call_args.args[6] == expected_error_type



def _give_level_display(bound, display_col_id):
    """Deploy a hierarchy level keyed on the bound dimension whose display
    attribute is *display_col_id* (Bug-10627: captions come only from there)."""
    dim = bound.resolved_dimensions[0]
    table_id = str(uuid.uuid4())
    source_id = str(uuid.uuid4())
    key_column_id = str(dim.source_column_id)
    bound.deployed_shape = types.SimpleNamespace(
        columns_by_id={
            key_column_id: {"id": key_column_id, "model_table_id": table_id, "column_name": dim.name},
            str(display_col_id): {"id": str(display_col_id), "model_table_id": table_id, "column_name": "customer_name"},
        },
        tables_by_id={
            table_id: {"id": table_id, "source_id": source_id, "physical_name": "public.customer", "table_type": "fact"},
        },
        hierarchy_rows=[{"id": "h", "levels": [{
            "id": "l", "key_attribute_id": key_column_id,
            "key_attribute_source": "physical_column",
            "attributes": [{"attribute_id": str(display_col_id),
                            "attribute_source": "physical_column", "role": "display"}],
        }]}],
    )


class TestFlatDimDisplayColumn:
    """Bug-5434: a dimension that keys a hierarchy level with a display attribute
    (Bug-10627, owner decision 2026-10-01: never a flat dimension's own display
    column) surfaces a member caption that differs from the key. The discover
    handler augments the bound query (engine-safe) to SELECT the display column
    alongside the key, then maps the display value into the member ``caption``
    while ``name``/``key`` stay the key value (the gateway then emits the caption
    as MEMBER_NAME)."""

    @pytest.mark.asyncio
    async def test_flat_display_column_is_not_a_caption_bug10627(self):
        from src.api.routes import _augment_discover_with_display_column

        bound = _make_bound("Customer")
        bound.resolved_dimensions[0].display_column_id = uuid.uuid4()
        db = AsyncMock()
        db.get = AsyncMock(return_value=types.SimpleNamespace(id="x", column_name="customer_name"))
        alias = await _augment_discover_with_display_column(bound, db)
        assert alias is None
        assert len(bound.resolved_dimensions) == 1

    @pytest.mark.asyncio
    async def test_augment_appends_display_dimension_and_select_expression(self):
        from src.api.routes import (
            _augment_discover_with_display_column,
            _DISCOVER_DISPLAY_ALIAS,
        )

        display_col_id = uuid.uuid4()
        bound = _make_bound("Customer")
        _give_level_display(bound, display_col_id)

        db = AsyncMock()
        db.get = AsyncMock(return_value=types.SimpleNamespace(
            id=display_col_id, column_name="customer_name", model_table_id=uuid.uuid4(), project_connection_id=uuid.uuid4(), connection_type="postgresql",
        ))

        alias = await _augment_discover_with_display_column(bound, db)

        assert alias == _DISCOVER_DISPLAY_ALIAS
        # A synthetic resolved dimension for the display column was appended.
        assert len(bound.resolved_dimensions) == 2
        disp_dim = bound.resolved_dimensions[1]
        assert disp_dim.name == _DISCOVER_DISPLAY_ALIAS
        assert disp_dim.source_column_id == display_col_id
        # A passthrough SELECT expression makes it a standalone SELECT column.
        se = bound.logical_query.select_expressions[-1]
        assert se.inner_column == _DISCOVER_DISPLAY_ALIAS
        assert se.classification == "passthrough"

    @pytest.mark.asyncio
    async def test_augment_noop_without_display_column(self):
        from src.api.routes import _augment_discover_with_display_column

        bound = _make_bound("Customer")
        # No display_column_id attribute set -> getattr returns None.
        db = AsyncMock()
        alias = await _augment_discover_with_display_column(bound, db)
        assert alias is None
        assert len(bound.resolved_dimensions) == 1

    @pytest.mark.asyncio
    async def test_discover_surfaces_distinct_caption(self, client):
        """End-to-end through the endpoint: the display column value becomes the
        member caption while the key stays the name/key."""
        display_col_id = uuid.uuid4()
        bound = _make_bound("Customer")
        _give_level_display(bound, display_col_id)
        decision = _make_decision()
        # The source query now selects BOTH the key (Customer) and the display
        # alias (__display_caption).
        rows = [
            {"Customer": "C001", "__display_caption": "Acme Corp"},
            {"Customer": "C002", "__display_caption": "Globex"},
        ]

        db = AsyncMock()
        db.execute = AsyncMock(return_value=MagicMock(
            all=MagicMock(return_value=[]),
            scalar_one_or_none=MagicMock(return_value=None),
        ))
        db.flush = AsyncMock()
        # db.get(ModelColumn, display_col_id) -> the display column.
        db.get = AsyncMock(return_value=types.SimpleNamespace(
            id=display_col_id, column_name="customer_name", model_table_id=uuid.uuid4(), project_connection_id=uuid.uuid4(), connection_type="postgresql",
        ))

        with (
            patch('shared.db.session.get_tenant_db', _async_gen(db)),
            patch('shared.auth.project_access.load_authorized_model', AsyncMock(return_value=None)),
            patch("src.security.persona_gate.resolve_execution_persona", AsyncMock(return_value=None)),
            patch('src.security.persona_gate.bind_query_with_persona_surface', AsyncMock(return_value=bound)),
            patch('src.security.persona_gate.apply_persona_gate', AsyncMock(return_value=None)),
            patch('src.routing.router.route_query', AsyncMock(return_value=decision)),
            patch("src.api.routed_execution.execute_routed_query", AsyncMock(
                return_value=(rows, 0, ["Customer", "__display_caption"], MagicMock())
            )),
            patch('src.logging.query_logger.log_query', AsyncMock()),
        ):
            resp = await client.post(
                "/api/v1/discover/members",
                json={"model_id": _MODEL_ID, "dimension_name": "Customer"},
                headers=_auth(),
            )

        assert resp.status_code == 200, resp.text
        members = resp.json()["members"]
        assert members[0]["name"] == "C001"
        assert members[0]["key"] == "C001"
        assert members[0]["caption"] == "Acme Corp"
        assert members[1]["caption"] == "Globex"

    @pytest.mark.asyncio
    async def test_discover_caption_falls_back_to_key_when_display_null(self, client):
        """A NULL display value falls back to the key as caption."""
        display_col_id = uuid.uuid4()
        bound = _make_bound("Customer")
        _give_level_display(bound, display_col_id)
        decision = _make_decision()
        rows = [{"Customer": "C003", "__display_caption": None}]

        db = AsyncMock()
        db.execute = AsyncMock(return_value=MagicMock(
            all=MagicMock(return_value=[]),
            scalar_one_or_none=MagicMock(return_value=None),
        ))
        db.flush = AsyncMock()
        db.get = AsyncMock(return_value=types.SimpleNamespace(
            id=display_col_id, column_name="customer_name", model_table_id=uuid.uuid4(), project_connection_id=uuid.uuid4(), connection_type="postgresql",
        ))

        with (
            patch('shared.db.session.get_tenant_db', _async_gen(db)),
            patch('shared.auth.project_access.load_authorized_model', AsyncMock(return_value=None)),
            patch("src.security.persona_gate.resolve_execution_persona", AsyncMock(return_value=None)),
            patch('src.security.persona_gate.bind_query_with_persona_surface', AsyncMock(return_value=bound)),
            patch('src.security.persona_gate.apply_persona_gate', AsyncMock(return_value=None)),
            patch('src.routing.router.route_query', AsyncMock(return_value=decision)),
            patch("src.api.routed_execution.execute_routed_query", AsyncMock(
                return_value=(rows, 0, ["Customer", "__display_caption"], MagicMock())
            )),
            patch('src.logging.query_logger.log_query', AsyncMock()),
        ):
            resp = await client.post(
                "/api/v1/discover/members",
                json={"model_id": _MODEL_ID, "dimension_name": "Customer"},
                headers=_auth(),
            )

        assert resp.status_code == 200, resp.text
        members = resp.json()["members"]
        assert members[0]["caption"] == "C003"


class TestNotInPersonaDefaultFilter:
    def test_not_in_merged_into_bound_query(self):
        """merge_default_filters adds not_in as a LogicalFilter."""
        from src.security.persona_gate import merge_default_filters

        dimension_id = str(uuid.uuid4())
        persona = _make_persona(default_filters={dimension_id: {"not_in": ["X", "Y"]}})
        bound = _make_bound("Region")

        bound.deployed_shape = types.SimpleNamespace(dimensions=[{"id": dimension_id, "name": "Country"}])
        merged = merge_default_filters(persona, bound)
        assert "Country" in merged
        added = [f for f in bound.resolved_filters if f.dimension_name == "Country"]
        assert len(added) == 1
        assert added[0].operator == "not_in"
        assert added[0].value == ["X", "Y"]

    @pytest.mark.asyncio
    async def test_text_conformed_member_pages_refuse_incomplete_snapshot(self, monkeypatch):
        from fastapi import HTTPException
        from src.api import routes

        model = _make_model()
        model.deployed_version_id = "version-1"
        db = AsyncMock()
        db.get.return_value = model
        user = routes.CurrentUser("fixture", "fixture", "fixture@example.test", role="viewer")
        surface = routes.FieldSurface(
            measures=[], dimensions=[], hierarchies=[], deployed_version_id="version-1",
            grouping=routes.FieldGrouping(mode="multiple", conformed_dimensions=[{
                "id": "shared", "name": "Region", "data_type": "TEXT",
                "bindings": [{"fact_group_id": "a", "dimension": {"id": "a", "name": "Region"}}],
            }]),
        )
        monkeypatch.setattr('shared.config.settings.get_settings', lambda: types.SimpleNamespace(MEMBER_DISCOVERY_LIMIT=10))
        monkeypatch.setattr('src.semantic.snapshot_resolver.resolve_deployed_shape', AsyncMock(return_value=types.SimpleNamespace(conformed_dimensions=[{'name': 'Region'}])))
        monkeypatch.setattr('src.api.field_surface.persona_field_surface', AsyncMock(return_value=(surface, True)))
        child = routes.DiscoverMembersResponse(
            members=[{"name": "Cherry", "key": "Cherry", "value": "Cherry"}],
            levels=["Region"], complete=False,
            executed_deployed_version_id="version-1", executed_deploy_epoch=7,
        )
        monkeypatch.setattr('src.api.discover_members._handle_discover_members', AsyncMock(return_value=child))

        with pytest.raises(HTTPException) as caught:
            await routes._conformed_member_domain(
                routes.DiscoverMembersRequest(model_id=str(model.id), dimension_name="Region"),
                db, model=model, current_user=user, effective_user=user,
                persona=None, principal=None,
            )
        assert caught.value.status_code == 503


@pytest.mark.parametrize("data_type", ["NUMERIC(60,30)", "DATE", "TIMESTAMPTZ", "UUID", "TIMETZ"])
async def test_execute_declares_direct_dimension_types_without_typing_calculations(data_type):
    """F2: governed bind metadata survives the Execute response JSON schema."""
    from src.api.routes import ExecuteResponse, _execute_dimension_types

    bound = _make_bound()
    bound.dim_type_by_name = {"Region": data_type, "hidden": "TEXT"}
    bound.logical_query.select_expressions[0].alias = "Key"
    types = await _execute_dimension_types(bound, ["Key", "Amount"], AsyncMock())
    assert types == {"Key": data_type}
    response = ExecuteResponse(
        rows=[{"Key": "source-key"}], columns=["Key"], column_types=types,
        route_type="source", aggregate_id=None, execution_ms=0,
        bytes_processed=0, rows_returned=1,
    )
    assert response.model_dump(mode="json")["column_types"] == types
    bound.logical_query.select_expressions[0].classification = "aggregate"
    assert await _execute_dimension_types(bound, ["Key"], AsyncMock()) == {}


@pytest.mark.parametrize("projection", [
    'CAST("Region" AS TEXT) AS "Label"',
    'CONCAT("Region", \'suffix\') AS "Label"',
    '"Region" + 1 AS "Label"',
])
async def test_execute_does_not_publish_input_types_for_transformed_projections(projection):
    """F2 self-check: the parser's passthrough category includes calculations."""
    from src.api.routes import _execute_dimension_types
    from src.parsing.sql_parser import parse_sql_to_ir

    bound = _make_bound()
    bound.logical_query = parse_sql_to_ir(f'SELECT {projection} FROM modely', _MODEL_ID)
    bound.dim_type_by_name = {"Region": "NUMERIC(60,30)"}
    assert bound.logical_query.select_expressions[0].classification == "passthrough"
    assert await _execute_dimension_types(bound, ["Label"], AsyncMock()) == {}


async def test_execute_omits_type_metadata_for_ambiguous_projection_labels():
    """Review R1 / F2: duplicate SQL labels cannot overwrite a key's type."""
    from src.api.routes import _execute_dimension_types
    from src.parsing.sql_parser import parse_sql_to_ir

    bound = _make_bound()
    bound.logical_query = parse_sql_to_ir(
        'SELECT "Region" AS "Label", "Other" AS "Label" FROM modely', _MODEL_ID,
    )
    bound.dim_type_by_name = {"Region": "NUMERIC", "Other": "DATE"}
    assert await _execute_dimension_types(bound, ["Label", "Label_1"], AsyncMock()) == {}


@pytest.mark.parametrize("sql", [
    'SELECT aligned_region,city FROM demo GROUP BY aligned_region,city',
    "SELECT aligned_region FROM demo WHERE city='X' GROUP BY aligned_region",
    'SELECT aligned_region,SUM(actual) FROM demo GROUP BY aligned_region',
    'SELECT aligned_region FROM demo GROUP BY aligned_region ORDER BY city',
    'SELECT aligned_region FROM demo GROUP BY aligned_region LIMIT 2 OFFSET 1',
    'SELECT aligned_region AS region FROM demo GROUP BY aligned_region ORDER BY city',
    'SELECT aligned_region AS region FROM demo GROUP BY demo.region',
    # Bug-11669: PostgreSQL keeps a quoted alias's case, and GROUP BY names an
    # input column before an output alias.
    'SELECT DISTINCT aligned_region AS "Region" FROM demo ORDER BY region',
    'SELECT aligned_region AS "Region" FROM demo GROUP BY region',
    'SELECT aligned_region AS city FROM demo GROUP BY city',
    'SELECT aligned_region AS City FROM demo GROUP BY CITY',
    # Bug-11669: a quoted name keeps its case, so it is not the field.
    'SELECT DISTINCT "ALIGNED_REGION" FROM demo',
    'SELECT "Aligned_Region" FROM demo GROUP BY "Aligned_Region"',
    'SELECT DISTINCT aligned_region AS "Region" FROM demo ORDER BY "region"',
    # Bug-11787: first/last member and member conditions name one shared field only.
    'SELECT MIN(aligned_region), MAX(city) FROM demo',
    'SELECT MIN(aligned_region), SUM(actual) FROM demo',
    'SELECT MIN(aligned_region), MIN(aligned_region) FROM demo',
    'SELECT MIN(aligned_region) FROM demo GROUP BY city',
    "SELECT MAX(aligned_region) FROM demo WHERE city='X'",
    "SELECT aligned_region FROM demo WHERE aligned_region > 1 OR city = 'X' GROUP BY aligned_region",
    'SELECT aligned_region FROM demo WHERE aligned_region IN (SELECT aligned_region FROM demo) GROUP BY aligned_region',
    'SELECT aligned_region FROM demo WHERE 1 = 0 GROUP BY aligned_region',
])
def test_shared_member_dispatch_preserves_other_query_relations(sql):
    from sqlglot import parse_one

    from src.api.shared_member_execute import member_browse

    assert member_browse(parse_one(sql, read="postgres"), model_slug="demo",
                         fields={"aligned_region"}, input_names={"city", "actual"}) is None


@pytest.mark.parametrize("relation, aliases", [
    ("unmapped", {}),
    ("demo_allowed", {"demo_allowed": "other"}),
    ("demo", {"demo": "other"}),
])
def test_shared_member_dispatch_leaves_unmapped_or_foreign_relations_to_binding(relation, aliases):
    from sqlglot import parse_one

    from src.api.shared_member_execute import member_browse

    statement = parse_one(f"SELECT DISTINCT aligned_region FROM {relation}", read="postgres")
    assert member_browse(statement, model_slug="demo", model_id=_MODEL_ID,
                         fields={"aligned_region"}, input_names=set(),
                         relation_aliases=aliases) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("sql, label, keys, expected_values, limit", [
    ('SELECT aligned_region FROM demo GROUP BY aligned_region ORDER BY aligned_region', "aligned_region", [2, 10, None], [2, 10, None], None),
    ('SELECT aligned_region FROM demo GROUP BY aligned_region ORDER BY aligned_region DESC', "aligned_region", [2, 10, None], [None, 10, 2], None),
    ('SELECT aligned_region FROM demo GROUP BY aligned_region ORDER BY aligned_region DESC NULLS LAST', "aligned_region", [2, 10, None], [10, 2, None], None),
    ('SELECT aligned_region FROM demo GROUP BY aligned_region LIMIT 2', "aligned_region", [2, 10, None], [2, 10], 2),
    ('SELECT aligned_region FROM demo GROUP BY aligned_region ORDER BY aligned_region DESC NULLS LAST LIMIT 2', "aligned_region", [2, 10, None], [10, 2], None),
    ('SELECT DISTINCT "aligned_region" FROM "demo" LIMIT 2', "aligned_region", [2, 10, None], [2, 10], 2),
    # Bug-11542: decimal keys cross JSON as text; the owner's order is kept.
    ('SELECT aligned_region FROM demo GROUP BY aligned_region ORDER BY aligned_region LIMIT 1', "aligned_region", ["2", "10", None], ["2"], 1),
    ('SELECT aligned_region FROM demo GROUP BY aligned_region ORDER BY aligned_region DESC', "aligned_region", ["2", "10", None], [None, "10", "2"], None),
    # Bug-11543: an ascending LIMIT asks the owner for only its first members.
    ('SELECT aligned_region FROM demo GROUP BY aligned_region ORDER BY aligned_region NULLS FIRST LIMIT 1', "aligned_region", [2, 10, None], [None], None),
    # Bug-11544: GROUP BY / ORDER BY on the output alias.
    ('SELECT aligned_region AS region FROM demo GROUP BY aligned_region ORDER BY region DESC NULLS LAST', "region", [2, 10, None], [10, 2, None], None),
    # Bug-11669: an unquoted alias folds to lower case, so its output column is "region".
    ('SELECT aligned_region AS Region FROM demo GROUP BY region ORDER BY REGION LIMIT 2', "region", [2, 10, None], [2, 10], 2),
    ('SELECT DISTINCT ALIGNED_REGION FROM demo ORDER BY Aligned_Region', "aligned_region", [2, 10, None], [2, 10, None], None),
    ('SELECT DISTINCT "aligned_region" AS "Region" FROM demo GROUP BY "aligned_region" ORDER BY "Region"', "Region", [2, 10, None], [2, 10, None], None),
    ('SELECT DISTINCT aligned_region AS region FROM demo ORDER BY region', "region", [2, 10, None], [2, 10, None], None),
    # Bug-11669: a quoted alias matches its exact quoted name; ORDER BY may
    # name an output alias that is also an input column.
    ('SELECT DISTINCT aligned_region AS "Region" FROM demo ORDER BY "Region"', "Region", [2, 10, None], [2, 10, None], None),
    ('SELECT DISTINCT aligned_region AS city FROM demo ORDER BY city', "city", [2, 10, None], [2, 10, None], None),
    ('SELECT aligned_region AS "Key" FROM demo GROUP BY aligned_region LIMIT 0', "Key", [], [], None),
])
async def test_shared_member_dispatch_preserves_typed_values_and_execution_context(
        monkeypatch, sql, label, keys, expected_values, limit):
    from sqlglot import Dialect

    import src.api.query_execution as qr_query_execution
    import src.api.query_success_log as qr_query_success_log

    from src.api import routes
    from src.api.shared_member_execute import execute_shared_members

    model = types.SimpleNamespace(slug="demo", deployed_version_id="fixture-v1")
    shape = types.SimpleNamespace(conformed_dimensions=[{"name": "aligned_region"}],
                                  dimensions=[types.SimpleNamespace(name="city")], measures=[])
    db = types.SimpleNamespace(get=AsyncMock(return_value=model))
    monkeypatch.setattr('src.semantic.snapshot_resolver.resolve_deployed_shape', AsyncMock(return_value=shape))
    monkeypatch.setattr('shared.auth.project_access.load_authorized_model', AsyncMock(return_value=model))
    monkeypatch.setattr(qr_query_success_log, "record_query_success", AsyncMock())
    part = routes.ExecuteResponse(
        rows=[], columns=["aligned_region"], column_types={"aligned_region": "NUMERIC"},
        executed_deployed_version_id="fixture-v1", executed_deploy_epoch=3,
        route_type="source", aggregate_id=None, execution_ms=2, bytes_processed=17,
        rows_returned=0, security_rules_applied=["region-policy"], receipt_id="child-receipt",
        cache_status="cache_hit", persona_defaults_applied=True,
        trace=routes.PipelineTrace(steps=[routes.TraceStep(
            stage="executor", title="source", detail="governed child", status="ok")]),
    )
    child_execute = AsyncMock(return_value=part)
    monkeypatch.setattr(qr_query_execution, "_handle_execute", child_execute)
    seen = []

    async def domain(request, _db, **kwargs):
        seen.append(request)
        await kwargs["execute_child"](routes.ExecuteRequest(
            model_id=_MODEL_ID, raw_query='SELECT DISTINCT aligned_region FROM demo',
            fact_group_id="chosen-group", model_fact_groups={_MODEL_ID: "chosen-group"},
        ))
        return routes.DiscoverMembersResponse(
            complete=True, levels=["aligned_region"], members=[{"value": key} for key in keys],
            executed_deployed_version_id="fixture-v1", executed_deploy_epoch=3,
            security_rules_applied=["region-policy"],
        )
    monkeypatch.setattr('src.api.shared_member_execute._conformed_member_domain', domain)
    request = routes.ExecuteRequest(
        model_id=_MODEL_ID, raw_query=sql, force_route="source",
        session_vars={"app.customer": "kept"},
        caption_dimensions=["aligned_region", "city"],
    )
    user = types.SimpleNamespace(email="analyst@example.test", tenant_id="test")
    parser_type = type(Dialect.get_or_raise("postgres").parser())
    parse = parser_type.parse
    authored_parses = 0

    def count_authored_parses(self, tokens, sql=None):
        nonlocal authored_parses
        if sql == request.raw_query:
            authored_parses += 1
        return parse(self, tokens, sql=sql)

    monkeypatch.setattr(parser_type, "parse", count_authored_parses)
    result = await execute_shared_members(
        request, routes._parse(request), db, user_identity=user.email,
        principal=types.SimpleNamespace(), current_user=user, service_scope_verified=True,
        persona_id="persona", persona=types.SimpleNamespace(), tenant_id="test",
    )
    assert authored_parses == 1
    assert result.rows == [{label: value} for value in expected_values]
    assert result.column_types == {label: "NUMERIC"}
    assert result.bytes_processed == 17 and result.security_rules_applied == ["region-policy"]
    assert result.part_receipt_ids == ["child-receipt"] and len(result.trace.steps) == 1
    # A browse read from a cached part says so without becoming a cache hit.
    assert (result.cached_parts, result.cache_status, result.persona_defaults_applied) == (True, None, True)
    assert seen[0].limit == limit and seen[0].persona_id == "persona"
    child = child_execute.await_args.args[0]
    assert child.force_route == "source" and child.session_vars == {"app.customer": "kept"}
    assert child.caption_dimensions == ["aligned_region", "city"]
    assert child.fact_group_id == "chosen-group"
    assert child_execute.await_args.kwargs["current_user"] is user
    if "LIMIT 0" in sql:
        assert "LIMIT 0" in child.raw_query
