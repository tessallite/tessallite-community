"""
Shared fixtures for model-service tests.

sys.path is configured via [tool.pytest.ini_options] pythonpath in pyproject.toml:
  - "."  → tessallite/services/model-service/  (enables "from src.xxx import")
  - "../../" → tessallite/                     (enables "from shared.xxx import")

All route tests use:
  - async httpx.AsyncClient against the FastAPI app
  - app.dependency_overrides for get_current_user (avoids real JWT)
  - patch("src.api.<module>.get_tenant_db") for DB isolation (avoids real DB)
"""
from __future__ import annotations

import types
import uuid
from contextlib import asynccontextmanager, contextmanager
from datetime import datetime, timezone
from unittest.mock import DEFAULT, AsyncMock, MagicMock, patch

import pytest
import httpx
from shared.config.fastapi_drift import check_fastapi_version_drift

# Bug-8467 ordering: the drift guard must run before ANY import that can crash
# under a drifted interpreter.  The repository-gate probe
# (tests/unit/test_repo_gate_contracts.py) imports this conftest as a bare
# top-level module with a stubbed fastapi; the relative result_fakes import
# dies there with "attempted relative import with no known parent package" and
# masks the fail-closed Bug-8467 message the probe asserts.  Call the guard
# first so a drifted collection always fails with the named contract.
check_fastapi_version_drift()

from .result_fakes import FakeResult, FakeScalarResult
from shared.tests.scoped_records import scoped_scalar
from shared.tests.authority_fence_fixtures import isolate_authority_fence_for_unit_tests  # noqa: F401

from src.main import app  # noqa: E402
from src.auth.middleware import CurrentUser, get_current_user  # noqa: E402
from fastapi import Request  # noqa: E402
from shared.auth.credential import select_credential  # noqa: E402


def kpi_reference_date_result(query):
    """The source-date response for router fakes that otherwise return numbers."""
    if 'AS "__kpi_reference_day"' in query:
        return {"rows": [{"__kpi_reference_day": "2026-05-15", "__kpi_reference_count": 0}]}
    return None


def kpi_period_offsets(query):
    """Read the two month offsets for period-value router stand-ins."""
    import sqlglot
    from sqlglot import exp

    tree = sqlglot.parse_one(query, read="postgres")
    predicates = list(tree.args["where"].this.flatten())

    def offset(node):
        assert isinstance(node, (exp.Add, exp.Sub)) and isinstance(node.expression, exp.Interval)
        return int(node.expression.this.this) * (-1 if isinstance(node, exp.Sub) else 1)

    return (offset(next(node for node in predicates if isinstance(node, exp.GTE)).expression),
            offset(next(node for node in predicates if isinstance(node, exp.LT)).expression))


@pytest.fixture(scope="session", autouse=True)
def isolate_worker_mdx_library(request, tmp_path_factory):
    """Concurrent workers must not load another worker's half-linked grammar."""
    if hasattr(request.config, "workerinput"):
        from pathlib import Path
        from shared.semantic import ts_mdx_parser

        library = tmp_path_factory.mktemp("mdx") / Path(ts_mdx_parser._LIBRARY_PATH).name
        with patch.object(ts_mdx_parser, "_LIBRARY_PATH", str(library)):
            yield
    else:
        yield


@pytest.fixture(autouse=True)
def isolate_kpi_deployed_cache():
    """Each fake version/snapshot pairing starts outside process-local serving caches."""
    from src import kpi_deploy_resolver

    kpi_deploy_resolver._SNAPSHOT_CACHE.clear()
    kpi_deploy_resolver._SEMANTIC_ROWS_CACHE.clear()


# ---------------------------------------------------------------------------
# Global autouse: patch require_role's get_tenant_db → bootstrap-admin path
# ---------------------------------------------------------------------------

async def _noop(*args, **kwargs):
    """Stateless isolation only; tests observing calls install their own spy."""


async def _no_binding(*args, **kwargs):
    return False


@pytest.fixture(autouse=True)
def mock_system_bootstrap(monkeypatch):
    """
    Prevent the FastAPI lifespan from connecting to the real system DB.
    refresh_system_snapshot() opens SystemSessionLocal which requires a live
    PostgreSQL connection — not available in unit tests.
    """
    @asynccontextmanager
    async def no_poll():
        yield

    monkeypatch.setattr("src.main.refresh_system_snapshot", _noop)
    monkeypatch.setattr("src.main.keep_system_snapshot_current", no_poll)
    yield


@pytest.fixture(autouse=True)
def disable_rate_limiting(monkeypatch):
    """
    Unit suites fire hundreds of requests per minute from one client key —
    configure the rate limiter off for these tests. Dedicated behaviour tests
    in tessallite/tests/unit/test_rate_limiter.py set their own snapshot.
    """
    from shared.config import bootstrap
    from shared.middleware.action_throttle import reset_action_quotas

    monkeypatch.setitem(bootstrap._SNAPSHOT, "rate_limit.enabled", False)
    monkeypatch.setitem(bootstrap._SNAPSHOT, "rate_limit.login_per_minute", 0)
    reset_action_quotas()
    yield
    reset_action_quotas()


@pytest.fixture(autouse=True)
def isolate_account_quota_session(monkeypatch):
    """Use the test's system database for the independent auth transaction."""
    from contextlib import asynccontextmanager

    from src.api import auth

    @asynccontextmanager
    async def account_db():
        async with asynccontextmanager(auth.get_system_db)() as db:
            yield db

    monkeypatch.setattr(auth, "login_account_db", account_db)


@pytest.fixture(autouse=True)
def configure_public_base_url(monkeypatch):
    """Bug-6307: SSO no longer reconstructs its callback origin from the
    request's client-controlled Host / X-Forwarded-Host headers.

    A deployment must declare its external origin (``PUBLIC_BASE_URL``) or have
    the request origin match a configured CORS origin; anything else fails
    closed. TestClient requests arrive as ``http://testserver``, which is
    neither, so every SSO-touching route test must run as a correctly
    configured deployment. Applied here rather than per file so a new test that
    exercises /auth/saml/* or /auth/oidc/* does not silently 500.

    The guard itself is covered in ``test_sso_base_url_injection.py``, which
    patches ``get_settings`` directly and is unaffected by this fixture.
    """
    from shared.config.settings import get_settings

    monkeypatch.setattr(
        get_settings(), "PUBLIC_BASE_URL", "https://sso.test.example",
        raising=False,
    )
    # F-031-01: production default is enforcement ON. Unit tests are the
    # internal-unlimited hatch so JIT/create paths do not open the system DB.
    monkeypatch.setattr(
        get_settings(), "LICENSE_ENFORCEMENT_ENABLED", False, raising=False,
    )
    # The unit suite runs as a development build; a test of a released build
    # sets this back to False (Bug-7681).
    from src import licensing_guard

    monkeypatch.setattr(licensing_guard, "_DEVELOPMENT_BUILD", True)
    yield


@pytest.fixture(autouse=True)
def mock_rbac_get_tenant_db(request, monkeypatch):
    """
    Patch get_tenant_db inside src.auth.rbac so require_role() resolves the
    caller as holding an admin binding (F-021-04 hard cutover, decision #9,
    removed the zero-binding bootstrap-admin grant, so require_role now DENIES a
    caller with no binding). Returning a fake admin binding keeps the harness's
    "route-dependency admits, inner gates differentiate role" model intact
    WITHOUT depending on the deleted bootstrap path. Tests that specifically
    exercise require_role DENIAL patch ``src.auth.rbac.get_tenant_db``
    themselves, overriding this default.

    Also patch src.api.kpis.load_authorized_model with a smart stub that:
      - preserves embed-token scope checks (so b01 scope-guard tests still work)
      - skips all DB queries for regular/admin users
    This prevents RBAC machinery from consuming execute() calls that tests
    configure for their own route-handler queries.

    The stubs go through ``monkeypatch`` so they share one undo stack with a
    test's own ``monkeypatch.setattr`` on the same name. With a separate
    ``patch`` the test's undo ran last and put this stub back for good, so
    later real-database tests in the same worker read the fake binding.
    """
    # Source-based route audits must inspect the actual authorization and
    # containment functions. They use the read-only registered app and do not
    # execute handlers, so the request/DB doubles below are unnecessary.
    if "registered_app" in request.fixturenames:
        yield
        return

    binding_id = uuid.uuid4()

    class _BindingDB:
        async def execute(self, statement):
            # This fixture grants project-wide admin. A model-specific lookup
            # must fall back to that same project's binding.
            params = statement.compile().params
            if "model_id_1" in params:
                return FakeResult()
            return FakeResult([types.SimpleNamespace(
                id=binding_id, role="admin", model_id=None,
                project_id=params["project_id_1"], source="manual",
                user_identity=params.get("lower_1", params.get("user_identity_1")),
            )])

    mock_db = _BindingDB()

    async def _stub_load_authorized_model(db, current_user, *, model_id, project_id=None, min_role="viewer", service_scope_verified=False):
        """Stub that preserves embed-token scope enforcement but bypasses DB RBAC.

        For embed users: delegate to the real ensure_project_model_access so
        project_ids / model_ids scope rejections (403) are still raised (that
        branch is DB-free and never hit the removed bootstrap path).
        For regular/admin users: noop (no DB calls) — equivalent to holding a
        binding; require_role-level denial is covered by dedicated tests.
        """
        from uuid import UUID as _UUID
        from shared.auth.middleware import CurrentEmbedUser
        from shared.auth.project_access import ensure_project_model_access

        def _as_uuid(v):
            return v if isinstance(v, _UUID) else _UUID(str(v))

        stub_project_id = _as_uuid(project_id) if project_id else TEST_PROJECT_ID
        stub_model_id = _as_uuid(model_id)

        if isinstance(current_user, CurrentEmbedUser):
            # Embed scope enforcement is DB-free; run it so out-of-scope
            # project/model rejections (403) still fire.
            await ensure_project_model_access(
                AsyncMock(),
                current_user,
                project_id=stub_project_id,
                model_id=stub_model_id,
                min_role=min_role,
            )
        import types as _types
        return _types.SimpleNamespace(
            id=stub_model_id,
            project_id=stub_project_id,
            slug="mock-model",
        )

    async def _stub_ensure_model_in_project(db, *, project_id, model_id):
        """Canonical-parent check against the test's own db double.

        Rejects a model the double places in another project, as the real
        check does. Doubles that answer ``db.get`` with a KPI, ``None`` or an
        unconfigured mock carry no model parent, so they pass like the
        authorization stub above; real ownership denial is covered by the
        dedicated ``_ensure_kpi_model_scope`` and real-DB tests.
        """
        from shared.db.models import Model as _Model
        model = await db.get(_Model, model_id)
        parent = getattr(model, "project_id", None)
        if isinstance(parent, uuid.UUID) and parent != project_id:
            from src.api._scope import model_not_found
            raise model_not_found()
        return model

    async def _stub_catalogue_role(db, current_user, project_id, min_role, model_id=None):
        from src.auth.rbac import caller_has_role
        return await caller_has_role(mock_db, current_user, project_id, min_role, model_id=model_id)

    monkeypatch.setattr("src.auth.rbac.get_tenant_db", async_gen_from(mock_db))
    monkeypatch.setattr("src.api._field_surface.caller_has_role", _stub_catalogue_role)
    monkeypatch.setattr("src.api.kpis.load_authorized_model", _stub_load_authorized_model)
    monkeypatch.setattr("src.api.kpis.ensure_model_in_project", _stub_ensure_model_in_project)
    yield


@pytest.fixture(autouse=True)
def mock_emit_webhook(monkeypatch):
    """Suppress fire-and-forget webhook emission in all tests."""
    noop = _noop
    monkeypatch.setattr("src.api.auth.emit_webhook", noop)
    monkeypatch.setattr("src.api.models.emit_webhook", noop)
    monkeypatch.setattr("src.api.versions.emit_webhook", noop)
    monkeypatch.setattr("src.api.project_settings.emit_webhook", noop)
    monkeypatch.setattr("src.api.model_settings.emit_webhook", noop)
    monkeypatch.setattr("src.api.access.emit_webhook", noop)
    monkeypatch.setattr("src.api.admin.emit_webhook", noop)
    monkeypatch.setattr("src.api.embed.emit_webhook", noop)
    monkeypatch.setattr("src.api.export.emit_webhook", noop)
    monkeypatch.setattr("src.api.glossary.emit_webhook", noop)
    monkeypatch.setattr("src.api.personas.emit_webhook", noop)
    monkeypatch.setattr("src.api.row_security.emit_webhook", noop)
    yield


# Bug-7982 (Codex re-gate residual 1): every ordinary definition/governance
# writer (measures/dimensions/tables/table_attributes/joins/hierarchies/UDAs/
# calendar/data-tags/personas/row-security) now acquires the per-model
# advisory lock via ``acquire_model_definition_lock`` before reading, so it
# serialises with a concurrent revert. That adds one
# ``db.execute(SELECT pg_advisory_xact_lock)`` per writer, which would shift
# these modules' ordered-mock ``db.execute`` side-effect lists. Stub the lock
# to a no-op in THESE modules only (the lock's real serialisation is covered
# by test_model_lock_coverage + the DB integration suite). versions.py /
# named_sets.py / kpis.py are intentionally NOT stubbed — their lock-assertion
# tests exercise the real acquisition.
#
# Bug-8437 / Bug-8441 added three more: ``models`` (update_model writes the model
# scalars a revert restores), ``sources`` and ``targets`` (the revert upserts
# every column of a surviving row and HARD-DELETES rows absent from the
# snapshot, and create/delete_target additionally write ``models.target_id``).
#
# Bug-8710: a stub here means NO unit test can observe the real acquisition, so
# the claim "these endpoints serialise" must be carried by something that runs
# the real thing. It now is — ``tests/integration/test_bug7982_r7_db.py``
# (``test_newly_locked_writers_block_on_a_held_revert_lock`` and
# ``test_a_revert_and_a_concurrent_model_rename_cannot_interleave``) drives the
# REAL handlers against a REAL Postgres with the revert's lock held, restoring
# the un-stubbed lock for the duration. Removing the acquire line from any of
# the three turns those tests red. Do not add a module here without adding its
# behavioural counterpart there.
_LOCK_STUBBED_MODULES = (
    "measures", "dimensions", "tables", "table_attributes", "joins",
    "hierarchies", "user_defined_attributes", "calendar", "data_tags",
    "personas", "row_security", "models", "sources", "targets",
)


@pytest.fixture(autouse=True)
def _stub_ordinary_writer_model_lock():
    import importlib

    stub = _noop
    patchers = []
    for modname in _LOCK_STUBBED_MODULES:
        try:
            mod = importlib.import_module(f"src.api.{modname}")
        except Exception:
            continue
        if hasattr(mod, "acquire_model_definition_lock"):
            patchers.append(patch.object(mod, "acquire_model_definition_lock", stub))
    for p in patchers:
        p.start()
    try:
        yield stub
    finally:
        for p in patchers:
            p.stop()


@pytest.fixture(autouse=True)
def _no_project_modeller_binding(request):
    """Mocked-DB tests: the caller holds no project/model binding.

    Persona decision 4 looks up the caller's binding before persona
    assignment; suites that script ``db.execute`` call by call model callers
    without bindings, so the lookup answers "none" here instead of consuming
    their scripted results. Real-PostgreSQL tests (``integration`` marker)
    run the real lookup.
    """
    if request.node.get_closest_marker("integration") is not None:
        yield
        return
    with patch(
        "shared.security.persona_resolver.has_project_modeller_binding",
        _no_binding,
    ):
        yield


# ---------------------------------------------------------------------------
# Standard test identity
# ---------------------------------------------------------------------------

@pytest.fixture(scope="session")
def registered_app():
    """Fresh, fully wired app for READ-ONLY route/schema contract checks.

    Separate from the HTTP tests' global app and dependency overrides. These
    consumers only inspect routes/OpenAPI; sharing avoids rebuilding hundreds
    of FastAPI routes and schemas for each structural assertion. Tests that
    mutate routes, dependencies or schema must create their own app instead.
    """
    from src.main import create_app

    return create_app()


TEST_TENANT = "test-tenant"
TEST_USER_ID = "user@example.com"
TEST_PROJECT_ID = uuid.uuid4()
TEST_MODEL_ID = uuid.uuid4()
TEST_AGG_ID = uuid.uuid4()
NOW = datetime(2026, 1, 1, 0, 0, 0, tzinfo=timezone.utc)


# ---------------------------------------------------------------------------
# Auth override helpers
# ---------------------------------------------------------------------------

def _make_current_user(user_id: str = TEST_USER_ID, tenant_id: str = TEST_TENANT) -> CurrentUser:
    return CurrentUser(user_id=user_id, tenant_id=tenant_id, email=user_id)


def _make_system_admin_user() -> CurrentUser:
    return CurrentUser(
        user_id="admin@tessallite.local",
        tenant_id="__system__",
        email="admin@tessallite.local",
        role="system_admin",
    )


@pytest.fixture
def override_auth(request):
    """Override get_current_user; accepts optional 'user' marker attribute."""
    user = getattr(request, "param", None) or _make_current_user()

    def _current_user(http_request: Request):
        # Bug-10251: the real dependency stores the credential it authenticated
        # as ``raw_token``; mirror that so forwarding sees the request's token.
        token = select_credential(http_request).token
        if token:
            user.raw_token = token
        return user

    app.dependency_overrides[get_current_user] = _current_user
    yield user
    app.dependency_overrides.pop(get_current_user, None)


# ---------------------------------------------------------------------------
# AsyncClient fixture
# ---------------------------------------------------------------------------

@pytest.fixture
async def client(override_auth):
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as ac:
        yield ac


# ---------------------------------------------------------------------------
# Mock DB session factory
# ---------------------------------------------------------------------------

def audit_records(db) -> list:
    """The audit events a route added to the mock session, in order."""
    from shared.db.models import AuditEvent

    return [c.args[0] for c in db.add.call_args_list if isinstance(c.args[0], AuditEvent)]


def make_mock_db() -> AsyncMock:
    """Return an AsyncMock that looks like an AsyncSession.

    ``execute()`` returns a MagicMock whose ``scalar_one_or_none()`` returns
    None by default. Tests that want to simulate an existing row should
    override ``db.execute`` (or the specific call) with their own AsyncMock.
    Previously the default returned an unconfigured child Mock which the
    route handlers had to filter out via isinstance checks — see CR Finding
    7. Returning None explicitly lets route code treat mock responses
    identically to real absent rows.
    """
    db = AsyncMock()
    db.info = {"tenant_id": TEST_TENANT}
    db.add = MagicMock()
    db.expire_all = MagicMock()
    db.flush = AsyncMock()
    db.commit = AsyncMock()
    db.delete = AsyncMock()

    # `begin_nested()` returns an async context manager on a real AsyncSession
    # (used by named_sets._create_version for the F-018-18 savepoint retry).
    # Make the mock return a no-op async context manager so route code that
    # opens a savepoint works under the mock.
    class _NoopSavepoint:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

    db.begin_nested = MagicMock(return_value=_NoopSavepoint())

    default_result = MagicMock()
    default_result.scalar_one_or_none.return_value = None
    default_result.scalars.return_value.all.return_value = []
    db.execute = AsyncMock(return_value=default_result)
    db.scalar = AsyncMock(side_effect=scoped_scalar(db, default=DEFAULT), return_value=None)
    # ``scalars`` returns a ``ScalarResult`` (rows via ``.all()``); left as a bare
    # AsyncMock its ``.all()`` would be a coroutine, not an empty row set.
    db.scalars = AsyncMock(side_effect=lambda *_a, **_k: FakeScalarResult([]))
    return db


def bound_model_session(db, role="admin"):
    """Provide a real scope for version handlers alongside their version rows."""
    binding = types.SimpleNamespace(
        role=role, project_id=TEST_PROJECT_ID, model_id=TEST_MODEL_ID,
        user_identity=TEST_USER_ID, source="manual",
    )
    db.execute = AsyncMock(side_effect=routed_execute(
        user_access_bindings=[binding], fallback=db.execute,
    ))
    return async_gen_from(db)


def async_gen_from(value):
    """Return an async generator that yields *value* once."""
    async def _gen(*args, **kwargs):
        yield value
    return _gen


@contextmanager
def bound_catalogue(family, rows, visible, *, other_rows=None, persona_id=None, visible_columns=()):
    """Use the real catalogue join with a router verdict and a published fixture."""
    from src.deployed_metadata import DeployedFamily

    snapshot = {**(other_rows or {}), family: rows}
    version = str(uuid.uuid4())
    payload = dict.fromkeys(("measures", "dimensions", "hierarchies", "columns", "user_defined_attributes", "targets"), [])
    payload["columns"] = [str(item) for item in visible_columns]
    payload.update({
        "model_id": str(TEST_MODEL_ID), "deployed_version_id": version, "fact_group_id": None,
        "persona_id": str(persona_id) if persona_id else None, family: [str(item) for item in visible],
    })
    catalogue = DeployedFamily(
        rows={str(row["id"]): row for row in rows}, snapshot=snapshot,
        published_at=NOW, deployed_version_id=version,
    )
    with (
        patch("src.api._field_surface.bound_field_surface", new=AsyncMock(return_value=payload)) as router,
        patch("src.api._field_surface.deployed_family", new=AsyncMock(return_value=catalogue)),
    ):
        yield router


def get_by_class(rows: dict) -> AsyncMock:
    """A session ``get`` that answers by mapped class, e.g. {Model: m, ModelVersion: v}.

    Deploy reloads the model under the authority fence, so a fixed call-order
    side_effect list breaks whenever a route adds a read; keying by class does not.
    """
    async def _get(cls, _ident, **_kwargs):
        return rows.get(cls)
    return AsyncMock(side_effect=_get)


@pytest.fixture
def kpi_effective_role(monkeypatch):
    """F-017-12 / Bug-8728: the KPI draft-visibility gates now decide privilege
    from the caller's EFFECTIVE project/model binding via ``caller_has_role``,
    which issues a ``user_access_bindings`` lookup. Unit tests here mock the db
    with strict positional ``side_effect`` sequences that cannot answer that
    extra query, so patch ``caller_has_role`` to derive privilege from the token
    role — reproducing the exact privilege decision these tests already assert,
    without weakening any assertion. The REAL binding-vs-token behaviour is
    covered end-to-end by ``test_kpi_draft_visibility`` (which does not use this
    shim); binding-specific cases elsewhere override the patch. Mirrors the
    ``_default_effective_role`` fixture in ``test_named_sets_draft_visibility``.
    """
    async def _caller_has_role(_db, current_user, _project_id, _role, _model_id=None):
        return getattr(current_user, "role", None) in {
            "modeler", "admin", "tenant_admin", "system_admin",
        }

    monkeypatch.setattr("src.api.kpis.caller_has_role", _caller_has_role)


@pytest.fixture
def preview_author(override_auth):
    """Author previews (``deployed_only=false``) are builder-only, so the
    default caller is the modeller editing the definition. Tests that need
    another identity install their own ``get_current_user`` override."""
    override_auth.role = "modeler"


def routed_execute(*, selected_rows=None, fallback=None, **rows_by_table):
    """Build an ``AsyncSession.execute`` side_effect that answers per STATEMENT.

    ``selected_rows`` can key an exact ORM entity SELECT (not a projection)
    to rows, while ``fallback`` preserves another fixture's existing answers.
    Ownership boundaries themselves require real-DB tests.

    Each keyword is the SELECTED-FROM table name (``named_sets=[...]``,
    ``dimensions=[...]``); a statement with no matching FROM gets an EMPTY
    ``FakeResult``. Prefer this over a positional ``side_effect=[...]`` list: a
    positional list silently misaligns the moment a route gains or loses a
    query, which is how the RBAC binding lookup in ``caller_has_role`` ended up
    being handed a route's own rows.

    Matching is on ``FROM <table>``, not a bare substring, because a bare
    substring is ambiguous: ``select(NamedSet)`` renders the column
    ``named_sets.dimensions``, so ``"dimensions" in str(stmt)`` is True for the
    named-set query too and the answer would depend on keyword ORDER.

    An empty answer for ``user_access_bindings`` means "this caller has no
    binding", so ``caller_has_role`` returns False (F-021-04 hard cutover,
    decision #9, removed the zero-binding bootstrap-admin grant). Tests that
    need a privileged decision either shim ``caller_has_role`` (see
    ``kpi_effective_role`` / the named-set ``_default_effective_role``) or
    provide a matching binding row for the ``user_access_bindings`` query.
    """
    async def _execute(statement, *args, **kwargs):
        descriptions = getattr(statement, "column_descriptions", ())
        if len(descriptions) == 1:
            for entity, rows in (selected_rows or {}).items():
                if descriptions[0].get("expr") is entity:
                    return FakeResult(rows)
        text = str(statement)
        for table, rows in rows_by_table.items():
            if f"FROM {table}" in text:
                return FakeResult(rows)
        if fallback is not None:
            return await fallback(statement, *args, **kwargs)
        return FakeResult([])
    return _execute


# ---------------------------------------------------------------------------
# ORM object factories (SimpleNamespace — no SQLAlchemy needed)
# ---------------------------------------------------------------------------

def make_project(
    project_id: uuid.UUID = TEST_PROJECT_ID,
    slug: str = "test-project",
    display_name: str = "Test Project",
    is_active: bool = True,
) -> types.SimpleNamespace:
    return types.SimpleNamespace(
        id=project_id,
        slug=slug,
        display_name=display_name,
        is_active=is_active,
        created_at=NOW,
        updated_at=NOW,
    )


def make_model(
    model_id: uuid.UUID = TEST_MODEL_ID,
    project_id: uuid.UUID = TEST_PROJECT_ID,
    slug: str = "test-model",
    display_name: str = "Test Model",
    status: str = "active",
    aggregations_enabled: bool = True,
    max_aggregates: int = 50,
    require_persona: bool = False,
) -> types.SimpleNamespace:
    return types.SimpleNamespace(
        id=model_id,
        project_id=project_id,
        slug=slug,
        display_name=display_name,
        description=None,
        target_id=None,
        refresh_strategy="scheduled",
        status=status,
        aggregations_enabled=aggregations_enabled,
        seed="abc123def456",
        require_persona=require_persona,
        max_aggregates=max_aggregates,
        miss_threshold_daily=3,
        miss_threshold_weekly=5,
        schema_drift_interval_hours=24,
        canvas_layout=None,
        deployed_version_id=None,
        last_deployed_at=None,
        deploy_epoch=0,
        data_refreshed_at=None,
        dependency_revision=0,
        created_at=NOW,
        updated_at=NOW,
    )


def make_aggregate(
    agg_id: uuid.UUID = TEST_AGG_ID,
    model_id: uuid.UUID = TEST_MODEL_ID,
    status: str = "active",
    estimated_hit_rate: float | None = None,
    creation_reason: str = "manual",
) -> types.SimpleNamespace:
    target_id = uuid.uuid4()
    return types.SimpleNamespace(
        id=agg_id,
        model_id=model_id,
        target_id=target_id,
        physical_table_name="agg_abc123",
        target_schema="public",
        status=status,
        grain=["country"],
        source_row_count=None,
        agg_row_count=None,
        estimated_hit_rate=estimated_hit_rate,
        creation_reason=creation_reason,
        include_quantiles=False,
        created_at=NOW,
        updated_at=NOW,
        last_refreshed_at=None,
        retired_at=None,
    )
