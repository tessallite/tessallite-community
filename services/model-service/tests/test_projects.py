"""
Unit tests for project CRUD routes.

GET    /api/v1/projects
GET    /api/v1/projects/{id}
POST   /api/v1/projects
PATCH  /api/v1/projects/{id}
DELETE /api/v1/projects/{id}
"""
from __future__ import annotations

import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from .result_fakes import FakeScalarResult

from src.auth.middleware import CurrentUser

from .conftest import (
    TEST_PROJECT_ID,
    TEST_TENANT,
    TEST_USER_ID,
    client,
    make_mock_db,
    make_project,
    async_gen_from,
)

pytestmark = pytest.mark.unit

PREFIX = "/api/v1/projects"

# Creating a project is tenant_admin-only (Explorer RBAC matrix); tests that
# exercise POST /projects authenticate as a tenant admin via indirect override.
_TENANT_ADMIN_USER = CurrentUser(
    user_id=TEST_USER_ID, tenant_id=TEST_TENANT, email=TEST_USER_ID, role="tenant_admin"
)
_as_tenant_admin = pytest.mark.parametrize(
    "override_auth", [_TENANT_ADMIN_USER], indirect=True
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

class _ScalarResult:
    def __init__(self, items):
        self._items = items

    def scalars(self):
        return FakeScalarResult(self._items)

    def all(self):
        return self._items

    def scalar_one_or_none(self):
        return self._items[0] if self._items else None


# ---------------------------------------------------------------------------
# GET /projects — list
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_source_lock_reports_authenticated_tenant_policy(client, monkeypatch):
    monkeypatch.setenv("DEMO_SOURCE_LOCKED_TENANTS", f"another-tenant,{TEST_TENANT}")
    locked = await client.get(f"{PREFIX}/source-lock")
    assert locked.status_code == 200
    assert locked.json() == {"tenant_id": TEST_TENANT, "demo_source_locked": True}
    assert locked.headers["Cache-Control"] == "no-store"

    monkeypatch.setenv("DEMO_SOURCE_LOCKED_TENANTS", "another-tenant")
    unlocked = await client.get(f"{PREFIX}/source-lock")
    assert unlocked.status_code == 200
    assert unlocked.json() == {"tenant_id": TEST_TENANT, "demo_source_locked": False}


@pytest.mark.asyncio
async def test_list_projects(client):
    from .conftest import TEST_USER_ID

    project = make_project()
    mock_db = make_mock_db()

    # Two execute calls: first returns projects, second returns access
    # bindings. F-021-04 (decision #9) removed the zero-binding bootstrap
    # visibility, so the caller must hold a binding to see the project.
    execute_results = iter(
        [
            _ScalarResult([project]),
            _ScalarResult([(project.id, TEST_USER_ID, None, "modeler")]),
        ]
    )

    async def _execute(_stmt):
        return next(execute_results)

    mock_db.execute = AsyncMock(side_effect=_execute)

    with patch("src.api.projects.get_tenant_db", async_gen_from(mock_db)):
        resp = await client.get(PREFIX)

    assert resp.status_code == 200
    data = resp.json()
    assert isinstance(data, list)
    assert len(data) == 1
    assert data[0]["slug"] == "test-project"
    assert data[0]["caller_can_author"] is True


@pytest.mark.asyncio
async def test_list_projects_hides_zero_binding_project(client):
    """F-021-04 hard cutover (decision #9): a project with ZERO bindings is no
    longer visible to an ordinary caller in tenant discovery — the zero-binding
    bootstrap visibility was removed."""
    from .conftest import TEST_USER_ID

    bound_project = make_project(project_id=uuid.uuid4(), slug="bound-project")
    zero_binding_project = make_project(
        project_id=uuid.uuid4(), slug="zero-binding-project"
    )

    mock_db = make_mock_db()
    execute_results = iter(
        [
            _ScalarResult([bound_project, zero_binding_project]),
            _ScalarResult([(bound_project.id, TEST_USER_ID, None, "viewer")]),
        ]
    )

    async def _execute(_stmt):
        return next(execute_results)

    mock_db.execute = AsyncMock(side_effect=_execute)

    with patch("src.api.projects.get_tenant_db", async_gen_from(mock_db)):
        resp = await client.get(PREFIX)

    assert resp.status_code == 200
    slugs = {p["slug"] for p in resp.json()}
    assert "bound-project" in slugs
    assert "zero-binding-project" not in slugs  # no bootstrap visibility


@pytest.mark.asyncio
async def test_list_projects_hides_projects_user_has_no_binding_on(client):
    """Bug-F1 regression: only users with a matching binding can see a project
    in the tenant discovery list. F-021-04 (decision #9): a project the caller
    holds no binding on is hidden — regardless of whether OTHER users hold
    bindings on it."""
    visible_project = make_project(
        project_id=uuid.uuid4(), slug="visible-project"
    )
    hidden_project = make_project(
        project_id=uuid.uuid4(), slug="hidden-project"
    )
    model_bound_project = make_project(
        project_id=uuid.uuid4(), slug="model-bound-project"
    )

    mock_db = make_mock_db()

    # Bindings: the caller has a binding on visible_project; a different user
    # owns hidden_project (so the caller cannot see it).
    from .conftest import TEST_USER_ID

    bindings = [
        (visible_project.id, TEST_USER_ID, None, "viewer"),
        (hidden_project.id, "someone.else@example.com", None, "modeler"),
        (model_bound_project.id, TEST_USER_ID, uuid.uuid4(), "modeler"),
    ]

    execute_results = iter(
        [
            _ScalarResult([visible_project, hidden_project, model_bound_project]),
            _ScalarResult(bindings),
        ]
    )

    async def _execute(_stmt):
        return next(execute_results)

    mock_db.execute = AsyncMock(side_effect=_execute)

    with patch("src.api.projects.get_tenant_db", async_gen_from(mock_db)):
        resp = await client.get(PREFIX)

    assert resp.status_code == 200
    authoring = {p["slug"]: p["caller_can_author"] for p in resp.json()}
    assert authoring == {"visible-project": False, "model-bound-project": False}


# ---------------------------------------------------------------------------
# GET /projects/{id}
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_get_project_found(client):
    project = make_project()
    mock_db = make_mock_db()
    mock_db.get = AsyncMock(return_value=project)

    with patch("src.api.projects.get_tenant_db", async_gen_from(mock_db)):
        resp = await client.get(f"{PREFIX}/{TEST_PROJECT_ID}")

    assert resp.status_code == 200
    assert resp.json()["id"] == str(TEST_PROJECT_ID)


@pytest.mark.asyncio
async def test_get_project_not_found(client):
    mock_db = make_mock_db()
    mock_db.get = AsyncMock(return_value=None)

    with patch("src.api.projects.get_tenant_db", async_gen_from(mock_db)):
        resp = await client.get(f"{PREFIX}/{uuid.uuid4()}")

    assert resp.status_code == 404


# ---------------------------------------------------------------------------
# POST /projects
# ---------------------------------------------------------------------------

@_as_tenant_admin
@pytest.mark.asyncio
async def test_create_project(client):
    project = make_project(slug="new-proj", display_name="New")
    mock_db = make_mock_db()

    async def _refresh(obj):
        obj.id = project.id
        obj.created_at = project.created_at
        obj.updated_at = project.updated_at
        obj.is_active = True

    mock_db.refresh = _refresh

    with patch("src.api.projects.get_tenant_db", async_gen_from(mock_db)):
        resp = await client.post(PREFIX, json={"slug": "new-proj", "display_name": "New"})

    assert resp.status_code == 201
    assert resp.json()["slug"] == "new-proj"


@_as_tenant_admin
@pytest.mark.asyncio
async def test_create_project_creates_creator_admin_binding_atomically(client):
    """F-021-04 (decision #9): project creation atomically creates the creator's
    admin UserAccessBinding in the SAME transaction — a project is never
    persisted binding-less (there is no zero-binding bootstrap grant, so a
    binding-less project would lock everyone out)."""
    from shared.db.models import UserAccessBinding

    project = make_project(slug="atomic-proj", display_name="Atomic")
    mock_db = make_mock_db()

    added: list = []
    mock_db.add = MagicMock(side_effect=lambda obj: added.append(obj))

    commit_calls = {"n": 0}
    flushed_before_binding = {"ok": False}

    async def _commit():
        commit_calls["n"] += 1

    mock_db.commit = AsyncMock(side_effect=_commit)

    async def _flush():
        # Simulate the real flush applying Project.id's client-side default
        # (SQLAlchemy sets a ``default=uuid.uuid4`` PK at flush, not __init__),
        # then record that the binding is added AFTER flush (references project.id).
        from shared.db.models import Project as _Project

        for obj in added:
            if isinstance(obj, _Project) and getattr(obj, "id", None) is None:
                obj.id = project.id
                flushed_before_binding["ok"] = not any(
                    isinstance(o, UserAccessBinding) for o in added
                )

    mock_db.flush = AsyncMock(side_effect=_flush)

    async def _refresh(obj):
        obj.id = project.id
        obj.created_at = project.created_at
        obj.updated_at = project.updated_at
        obj.is_active = True

    mock_db.refresh = _refresh

    with patch("src.api.projects.get_tenant_db", async_gen_from(mock_db)):
        resp = await client.post(
            PREFIX, json={"slug": "atomic-proj", "display_name": "Atomic"}
        )

    assert resp.status_code == 201
    bindings = [o for o in added if isinstance(o, UserAccessBinding)]
    assert len(bindings) == 1, "exactly one creator binding must be created"
    binding = bindings[0]
    assert binding.role == "admin"
    assert binding.model_id is None  # project-wide binding
    assert binding.project_id == project.id
    assert binding.user_identity  # creator identity persisted
    # Atomic: flush ran before the binding was added, and there is a single
    # commit for the whole (project + binding) transaction.
    assert flushed_before_binding["ok"] is True
    assert commit_calls["n"] == 1


@_as_tenant_admin
@pytest.mark.asyncio
async def test_create_project_invalid_slug(client):
    # Slug must be lowercase alphanumeric+dash+underscore
    resp = await client.post(PREFIX, json={"slug": "UPPER CASE", "display_name": "Bad"})
    assert resp.status_code == 422
    # Bug-13347: two underscores in a row separate the parts of a catalogue name.
    resp = await client.post(PREFIX, json={"slug": "north__sales", "display_name": "Bad"})
    assert resp.status_code == 422
    assert "two underscores in a row" in resp.json()["detail"]


@_as_tenant_admin
@pytest.mark.asyncio
@pytest.mark.parametrize("slug, status", [("north__sales", 200), ("south__sales", 422), ("south_sales", 200)])
async def test_only_a_new_project_slug_is_checked_for_the_catalogue_separator(client, slug, status):
    """Bug-13347: an existing name with two underscores in a row stays editable."""
    project = make_project(slug="north__sales", display_name="North")
    mock_db = make_mock_db()
    mock_db.get = AsyncMock(return_value=project)
    mock_db.refresh = AsyncMock()
    with patch("src.api.projects.get_tenant_db", async_gen_from(mock_db)):
        resp = await client.patch(f"{PREFIX}/{TEST_PROJECT_ID}", json={"slug": slug, "display_name": "Renamed"})
    assert resp.status_code == status
    assert project.slug == (slug if status == 200 else "north__sales")
    assert project.display_name == ("Renamed" if status == 200 else "North")


@pytest.mark.asyncio
async def test_create_project_rejected_for_non_tenant_admin(client):
    """A normal member (no tenant-admin role) cannot create a project — the
    backend enforces the tenant-level gate, not just the Explorer UI."""
    resp = await client.post(PREFIX, json={"slug": "nope", "display_name": "Nope"})
    assert resp.status_code == 403


# ---------------------------------------------------------------------------
# PATCH /projects/{id}
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_update_project(client):
    project = make_project(display_name="Old Name")
    mock_db = make_mock_db()
    mock_db.get = AsyncMock(return_value=project)

    async def _refresh(obj):
        pass  # obj is mutated in-place by route

    mock_db.refresh = _refresh

    with patch("src.api.projects.get_tenant_db", async_gen_from(mock_db)):
        resp = await client.patch(
            f"{PREFIX}/{TEST_PROJECT_ID}",
            json={"display_name": "New Name"},
        )

    assert resp.status_code == 200
    # In-place mutation means project.display_name is now "New Name"
    assert resp.json()["display_name"] == "New Name"


@pytest.mark.asyncio
async def test_update_project_not_found(client):
    mock_db = make_mock_db()
    mock_db.get = AsyncMock(return_value=None)

    with patch("src.api.projects.get_tenant_db", async_gen_from(mock_db)):
        resp = await client.patch(
            f"{PREFIX}/{uuid.uuid4()}",
            json={"display_name": "x"},
        )

    assert resp.status_code == 404


# ---------------------------------------------------------------------------
# DELETE /projects/{id}
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_delete_project(client):
    project = make_project()
    mock_db = make_mock_db()
    mock_db.sync_session.get_transaction = MagicMock(return_value=None)
    mock_db.get = AsyncMock(return_value=project)

    with (
        patch("src.api.projects.get_tenant_db", async_gen_from(mock_db)),
        patch("src.api.projects.delete_project_cascade", new_callable=AsyncMock, return_value=[]) as mock_cascade,
    ):
        resp = await client.delete(f"{PREFIX}/{TEST_PROJECT_ID}")

    assert resp.status_code == 204
    mock_cascade.assert_called_once_with(mock_db, TEST_PROJECT_ID)


@pytest.mark.asyncio
@pytest.mark.parametrize("sqlstate", ["40P01", "40001"])
async def test_delete_project_transaction_conflict_returns_retryable_409(client, sqlstate):
    """Bug-13386: a deadlock in the shared cascade is a retryable 409, not a 500."""
    from sqlalchemy.exc import DBAPIError

    project = make_project()
    mock_db = make_mock_db()
    mock_db.get = AsyncMock(return_value=project)
    driver_error = Exception("transaction aborted")
    driver_error.sqlstate = sqlstate
    with (
        patch("src.api.projects.get_tenant_db", async_gen_from(mock_db)),
        patch("src.api.projects.delete_project_cascade", new_callable=AsyncMock,
              side_effect=DBAPIError("DELETE FROM model_versions", {}, driver_error)),
    ):
        resp = await client.delete(f"{PREFIX}/{TEST_PROJECT_ID}")

    assert resp.status_code == 409
    assert resp.json() == {
        "detail": "Project deletion conflicted with another operation. Please retry."
    }
    mock_db.rollback.assert_awaited_once()


@pytest.mark.asyncio
async def test_delete_project_not_found(client):
    mock_db = make_mock_db()
    mock_db.get = AsyncMock(return_value=None)

    with patch("src.api.projects.get_tenant_db", async_gen_from(mock_db)):
        resp = await client.delete(f"{PREFIX}/{uuid.uuid4()}")

    assert resp.status_code == 404
