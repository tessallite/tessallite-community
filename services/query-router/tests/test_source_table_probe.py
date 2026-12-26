"""Calendar/drift table probes cross the scoped router boundary only."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pyodbc
import pytest
from asyncpg.exceptions import InsufficientPrivilegeError
from databricks.sql.exc import ServerOperationError
from google.api_core.exceptions import NotFound
from pyhive.exc import OperationalError
from snowflake.connector.errors import ProgrammingError as SnowflakeProgrammingError
from TCLIService.ttypes import TExecuteStatementResp, TStatus

from shared.error_sanitizer import (
    BigQueryLocationMismatchError,
    BigQueryRelationMissingError,
    client_safe_error,
)
from shared.middleware.internal_bypass import internal_request_headers
from shared.auth.service_principal import (
    KPI_EVALUATOR_ROLE, SCOPE_DATA_QUALITY, SCOPE_SOURCE_TABLE_PROBE,
    create_service_access_token,
)
from shared.db.models import Model
from shared.tests.scoped_records import scoped_scalar
from shared.source_table_probe import (
    SourceProbeUnavailableError, SourceTableNotFoundError, verify_source_table_exists,
)


def _confirmed(kind, report):
    """The executor's catalogue verdict, raised from the job's not-found report."""
    error = kind(str(report))
    error.__cause__ = report
    return error


class _PostgresMissingTable(Exception):
    sqlstate = "42P01"


class _ResourceNotFound(Exception):
    code = 404
    reason = "notFound"


@pytest.mark.asyncio
async def test_sqlserver_probe_classifies_missing_dependency_without_name_parsing(monkeypatch):
    from src.main import app
    from src.api import source_table_probe as route
    from shared import source_table_probe as caller

    model_id, project_id, source_id = uuid4(), uuid4(), uuid4()
    connection = SimpleNamespace(connection_type="sqlserver")

    class DB:
        async def get(self, cls, key):
            return SimpleNamespace(id=model_id, project_id=project_id) if cls is Model else None

    async def tenant_db(_tenant_id):
        yield DB()

    monkeypatch.setattr(route, "get_tenant_db", tenant_db)
    monkeypatch.setattr(
        route, "_resolve_model_connection", AsyncMock(return_value=(connection, None))
    )
    monkeypatch.setattr(route, "_log_introspect", AsyncMock())
    original_client = httpx.AsyncClient
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    monkeypatch.setattr(
        caller.httpx, "AsyncClient",
        lambda *args, **kwargs: original_client(
            *args, **{**kwargs, "transport": transport, "base_url": "http://testserver"}
        ),
    )
    monkeypatch.setattr(
        caller, "get_settings", lambda: SimpleNamespace(QUERY_ROUTER_URL="http://testserver")
    )
    cases = [
        (pyodbc.ProgrammingError(
            "42S02", "[42S02] [SQL Server]Invalid object name 'dbo.missing_base'. (208)"
        ), SourceTableNotFoundError),
        (pyodbc.ProgrammingError(
            "42S02", "[42S02] [SQL Server]Invalid object name 'dbo.calendar'. (208)"
        ), SourceTableNotFoundError),
        (pyodbc.ProgrammingError(
            "42000", "[42000] [SQL Server]Permission denied on 'dbo.calendar'."
        ), SourceProbeUnavailableError),
    ]
    for error, expected in cases:
        monkeypatch.setattr(route, "execute_source_sql", AsyncMock(side_effect=error))
        with pytest.raises(expected):
            await verify_source_table_exists(
                "dbo.calendar", connection, model_id=model_id, source_id=source_id,
                tenant_id="tenant-1",
            )


def _token(principal: str, scope: str, role: str) -> str:
    return create_service_access_token(
        principal=principal, tenant_id="tenant-1", role=role, scopes=[scope],
    )


def _human_token() -> str:
    from jose import jwt
    from shared.config.settings import get_settings

    settings = get_settings()
    return jwt.encode({
        "sub": "user@example.com",
        "account_id": str(uuid4()),
        "tenant_id": "tenant-1", "role": "member",
        "exp": datetime.now(timezone.utc) + timedelta(minutes=5),
    }, settings.JWT_SECRET_KEY, algorithm=settings.JWT_ALGORITHM)


@pytest.mark.asyncio
@pytest.mark.parametrize("connector,qualified_name,table_sql", [
    ("postgresql", "public.calendar", '"public"."calendar"'),
    ("bigquery", "proj.dataset.calendar", "`proj`.`dataset`.`calendar`"),
    ("bigquery", r"proj.da\x74aset.calendar", r"`proj`.`da\\x74aset`.`calendar`"),
    ("databricks", "catalog.schema.calendar", "`catalog`.`schema`.`calendar`"),
    ("sqlserver", "compat_sc_014_sqlserver.calendar", "[compat_sc_014_sqlserver].[calendar]"),
])
async def test_calendar_probe_uses_scoped_router_without_raw_sql(
    monkeypatch, connector, qualified_name, table_sql,
):
    """The calendar caller mints only the existence scope and gets an answer."""
    from src.main import app
    from src.api import source_table_probe as route
    from shared import source_table_probe as caller

    model_id, project_id, source_id = uuid4(), uuid4(), uuid4()
    model = SimpleNamespace(id=model_id, project_id=project_id)
    connection = SimpleNamespace(connection_type=connector)

    class DB:
        async def get(self, cls, key):
            return model if cls is Model and key == model_id else None

    async def tenant_db(tenant_id):
        assert tenant_id == "tenant-1"
        yield DB()

    resolve = AsyncMock(return_value=(connection, None))
    execute = AsyncMock(return_value=([], ["chk"]))
    monkeypatch.setattr(route, "get_tenant_db", tenant_db)
    monkeypatch.setattr(route, "_resolve_model_connection", resolve)
    monkeypatch.setattr(route, "execute_source_sql", execute)
    monkeypatch.setattr(route, "_log_introspect", AsyncMock())

    original_client = httpx.AsyncClient
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)

    def routed_client(*args, **kwargs):
        kwargs["transport"] = transport
        kwargs["base_url"] = "http://testserver"
        return original_client(*args, **kwargs)

    monkeypatch.setattr(caller.httpx, "AsyncClient", routed_client)
    monkeypatch.setattr(
        caller, "get_settings", lambda: SimpleNamespace(QUERY_ROUTER_URL="http://testserver")
    )

    await verify_source_table_exists(
        qualified_name, connection, model_id=model_id, source_id=source_id,
        tenant_id="tenant-1",
    )
    assert resolve.await_args.args[1:] == (str(model_id),)
    assert resolve.await_args.kwargs == {
        "source_id": str(source_id), "expected_project_id": project_id,
    }
    sql = execute.await_args.args[1]
    assert f"FROM {table_sql}" in sql
    assert execute.await_args.kwargs["tenant_session"].__class__ is DB


@pytest.mark.asyncio
async def test_probe_scope_cannot_use_raw_introspection_or_submit_sql(monkeypatch):
    from src.main import app
    from src.api import source_table_probe as route

    token = _token("source-table-probe", SCOPE_SOURCE_TABLE_PROBE, KPI_EVALUATOR_ROLE)
    model_id, source_id = uuid4(), uuid4()
    execute = AsyncMock()
    monkeypatch.setattr(route, "execute_source_sql", execute)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://testserver",
    ) as client:
        headers = {"Authorization": f"Bearer {token}", **internal_request_headers()}
        for path in ("/api/v1/introspect", "/api/v1/introspect/batch"):
            response = await client.post(path, json={"model_id": str(model_id)}, headers=headers)
            assert response.status_code == 403
        response = await client.post(
            "/api/v1/internal/source-table-exists",
            json={"model_id": str(model_id), "source_id": str(source_id),
                  "qualified_name": "public.calendar", "raw_sql": "SELECT * FROM secret"},
            headers=headers,
        )
        assert response.status_code == 422
        dq = _token("data-quality-validator", SCOPE_DATA_QUALITY, "system_admin")
        response = await client.post(
            "/api/v1/internal/source-table-exists",
            json={"model_id": str(model_id), "source_id": str(source_id),
                  "qualified_name": "public.calendar"},
            headers={"Authorization": f"Bearer {dq}"},
        )
        assert response.status_code == 403
    execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_probe_rejects_source_from_another_model(monkeypatch):
    from src.main import app
    from src.api import source_table_probe as route
    from shared.db.models import DataSource

    model_id, project_id, source_id = uuid4(), uuid4(), uuid4()
    model = SimpleNamespace(id=model_id, project_id=project_id)
    foreign_source = SimpleNamespace(id=source_id, model_id=uuid4())

    class DB:
        async def get(self, cls, key):
            if cls is Model and key == model_id:
                return model
            if cls is DataSource and key == source_id:
                return foreign_source
            return None

        async def scalar(self, stmt):
            return await scoped_scalar(self)(stmt)

    async def tenant_db(tenant_id):
        assert tenant_id == "tenant-1"
        yield DB()

    execute = AsyncMock()
    monkeypatch.setattr(route, "get_tenant_db", tenant_db)
    monkeypatch.setattr(route, "execute_source_sql", execute)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://testserver",
    ) as client:
        response = await client.post(
            "/api/v1/internal/source-table-exists",
            json={"model_id": str(model_id), "source_id": str(source_id),
                  "qualified_name": "public.calendar"},
            headers={"Authorization": "Bearer " + _token(
                "source-table-probe", SCOPE_SOURCE_TABLE_PROBE, KPI_EVALUATOR_ROLE,
            )},
        )
    assert response.status_code == 422
    execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_viewer_cannot_use_existence_route(monkeypatch):
    from src.main import app
    from src.api import source_table_probe as route

    model_id, project_id, source_id = uuid4(), uuid4(), uuid4()
    model = SimpleNamespace(id=model_id, project_id=project_id)
    binding = SimpleNamespace(
        user_identity="user@example.com", project_id=project_id,
        model_id=None, role="viewer",
    )

    class DB:
        async def get(self, cls, key):
            return model if cls is Model and key == model_id else None

        async def execute(self, _statement):
            return SimpleNamespace(scalar_one_or_none=lambda: binding)

    async def tenant_db(tenant_id):
        assert tenant_id == "tenant-1"
        yield DB()

    resolve = AsyncMock()
    monkeypatch.setattr(route, "get_tenant_db", tenant_db)
    monkeypatch.setattr(route, "_resolve_model_connection", resolve)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://testserver",
    ) as client:
        response = await client.post(
            "/api/v1/internal/source-table-exists",
            json={"model_id": str(model_id), "source_id": str(source_id),
                  "qualified_name": "public.calendar"},
            headers={"Authorization": f"Bearer {_human_token()}"},
        )
    assert response.status_code == 403
    resolve.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("connector,error,expected", [
    ("postgresql", _PostgresMissingTable(
        'relation "public.absent" does not exist'
    ), SourceTableNotFoundError),
    ("redshift", _PostgresMissingTable(
        'relation "public.absent" does not exist'
    ), SourceTableNotFoundError),
    ("postgresql", InsufficientPrivilegeError(
        "permission denied for table denied_[TABLE_OR_VIEW_NOT_FOUND]"
    ), SourceProbeUnavailableError),
    ("databricks", ServerOperationError(
        "[TABLE_OR_VIEW_NOT_FOUND] The table or view `PUBLIC`.`ABSENT` cannot be found. SQLSTATE: 42P01"
    ), SourceTableNotFoundError),
    ("databricks", ServerOperationError(
        "[PERMISSION_DENIED] Insufficient privileges. SQLSTATE: 42501"
    ), SourceProbeUnavailableError),
    ("hadoop_spark", OperationalError(TExecuteStatementResp(status=TStatus(
        sqlState="42P01", errorMessage="[TABLE_OR_VIEW_NOT_FOUND] The table or view `PUBLIC`.`ABSENT` cannot be found."
    ))), SourceTableNotFoundError),
    ("hadoop_spark", OperationalError(TExecuteStatementResp(status=TStatus(
        sqlState="HY000", errorMessage="[TABLE_OR_VIEW_NOT_FOUND] The table or view `public`.`absent` cannot be found."
    ))), SourceTableNotFoundError),
    pytest.param("hadoop_spark", OperationalError(TExecuteStatementResp(status=TStatus(
        sqlState="42P01", errorMessage="[TABLE_OR_VIEW_NOT_FOUND] The table or view `public`.`dropped_base` cannot be found."
    ))), SourceTableNotFoundError, id="spark-dropped-base"),
    ("hadoop_spark", OperationalError(TExecuteStatementResp(status=TStatus(
        sqlState="42501", errorMessage="[PERMISSION_DENIED] insufficient privilege"
    ))), SourceProbeUnavailableError),
    ("hadoop_spark", OperationalError(TExecuteStatementResp(status=TStatus(
        sqlState="42501", errorMessage="[TABLE_OR_VIEW_NOT_FOUND] misleading table name"
    ))), SourceProbeUnavailableError),
    ("sqlserver", pyodbc.ProgrammingError(
        "42S02", "[42S02] [Microsoft][ODBC Driver 18 for SQL Server][SQL Server]Invalid object name 'public.absent'. (208)"
    ), SourceTableNotFoundError),
    # Bug-14804: BigQuery reports a relation in another location as not found
    # there, so only the executor's catalogue confirmation proves absence.
    pytest.param("bigquery", _confirmed(BigQueryRelationMissingError, NotFound(
        "Not found: Table proj:public.absent was not found in location US"
    )), SourceTableNotFoundError, id="bigquery-confirmed-absent"),
    pytest.param("bigquery", _confirmed(BigQueryLocationMismatchError, NotFound(
        "Not found: Table proj:public.absent was not found in location US"
    )), SourceProbeUnavailableError, id="bigquery-table-in-another-location"),
    pytest.param("bigquery", NotFound(
        "Not found: Table proj:public.absent was not found in location US"
    ), SourceProbeUnavailableError, id="bigquery-table-unconfirmed"),
    pytest.param("bigquery", NotFound(
        "Not found: Dataset proj:public was not found in location US"
    ), SourceProbeUnavailableError, id="bigquery-dataset-location"),
    # Bug-14796: the probe's user-query cost cap leaves existence unknown.
    pytest.param("bigquery", RuntimeError(
        "400 Query exceeded limit for bytes billed: 10. 20 or higher required."
    ), SourceProbeUnavailableError, id="bigquery-cost-cap"),
    ("bigquery", NotFound(
        "Not found: Job proj:query_job",
        errors=[{"reason": "notFound", "message": "Not found: Job proj:query_job"}],
    ), SourceProbeUnavailableError),
    ("bigquery", _ResourceNotFound(
        "Not found: Table proj:public.absent was not found in location US"
    ), SourceProbeUnavailableError),
    ("snowflake", SnowflakeProgrammingError(
        msg="Object 'DB.PUBLIC.ABSENT' does not exist or not authorized.", sqlstate="42S02"
    ), SourceTableNotFoundError),
    ("sqlserver", pyodbc.ProgrammingError(
        "42000", "[42000] [Microsoft][ODBC Driver 18 for SQL Server][SQL Server]Permission denied."
    ), SourceProbeUnavailableError),
])
async def test_driver_missing_object_errors_become_not_found(
    monkeypatch, connector, error, expected,
):
    if connector == "databricks":
        assert all(
            getattr(error, attr, None) is None
            for attr in ("sqlstate", "pgcode", "status_code", "reason")
        )
    from src.main import app
    from src.api import source_table_probe as route
    from shared import source_table_probe as caller

    model_id, project_id, source_id = uuid4(), uuid4(), uuid4()
    model = SimpleNamespace(id=model_id, project_id=project_id)
    connection = SimpleNamespace(connection_type=connector)

    class DB:
        async def get(self, cls, key):
            return model if cls is Model and key == model_id else None

    async def tenant_db(_tenant_id):
        yield DB()

    monkeypatch.setattr(route, "get_tenant_db", tenant_db)
    monkeypatch.setattr(
        route, "_resolve_model_connection", AsyncMock(return_value=(connection, None))
    )
    monkeypatch.setattr(route, "execute_source_sql", AsyncMock(side_effect=error))
    monkeypatch.setattr(route, "_log_introspect", AsyncMock())
    original_client = httpx.AsyncClient
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    monkeypatch.setattr(
        caller.httpx, "AsyncClient",
        lambda *args, **kwargs: original_client(
            *args, **{**kwargs, "transport": transport, "base_url": "http://testserver"}
        ),
    )
    monkeypatch.setattr(
        caller, "get_settings", lambda: SimpleNamespace(QUERY_ROUTER_URL="http://testserver")
    )
    with pytest.raises(expected) as caught:
        await verify_source_table_exists(
            "public.absent", connection, model_id=model_id, source_id=source_id,
            tenant_id="tenant-1",
        )
    if expected is SourceProbeUnavailableError:
        # The unavailable outcome carries the client-safe reason, never the driver's text.
        assert str(caught.value).endswith(client_safe_error(error))
        assert "absent" not in str(caught.value)
