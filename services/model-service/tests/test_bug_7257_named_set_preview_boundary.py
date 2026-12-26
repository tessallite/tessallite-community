"""Bug-7257: fixedMembers preview count/truncation at the 100-member boundary.

The preview endpoint returns at most a 100-row slice of the declared members,
but ``total_count`` and ``truncated`` describe the FULL declared set, not the
slice. The pre-fix code derived both from the slice (``total_count = len(items)``,
``truncated = len(items) >= 100``), which:

  * lost any real total above 100 (a 250-member set reported 100), and
  * mis-flagged an exactly-100-member set as truncated.

``fixedMembers`` previews are computed in-process by ``_preview_from_builder``,
so these tests drive the real route code end to end with no router stub — the
count/truncation logic under test is exercised for real, not mocked.

Boundary: 100 -> not truncated, total 100; 101 -> truncated, total 101, preview
capped at 100; 250 -> total 250 (never 100), preview capped at 100.
"""
from __future__ import annotations

import types
import uuid
from unittest.mock import AsyncMock, patch

import pytest

from .conftest import (
    NOW,
    TEST_MODEL_ID,
    TEST_PROJECT_ID,
    async_gen_from,
    client,  # noqa: F401 -- pytest fixture
    make_mock_db,
    make_model,
)

pytestmark = pytest.mark.unit

PREFIX = f"/api/v1/projects/{TEST_PROJECT_ID}/models/{TEST_MODEL_ID}/named-sets"

NS_ID = uuid.uuid4()

PREVIEW_CAP = 100  # server-side preview slice size the endpoint returns


def _members(n: int) -> list[str]:
    """A declared fixedMembers list of *n* distinct string members."""
    return [f"M{i:04d}" for i in range(n)]


def _live_set(members: list[str]):
    return types.SimpleNamespace(
        id=NS_ID,
        model_id=TEST_MODEL_ID,
        name="Members",
        display_name="Members",
        description=None,
        display_folder=None,
        scope=1,
        expression="{ [Dim].[M0000] }",
        dimensions="Dim",
        builder_definition={"type": "fixedMembers", "dimension": "Dim", "members": members},
        list_type="fixed",
        certification_status="draft",
        replacement_id=None,
        owner_user_id="owner@acme.com",
        created_at=NOW,
        updated_at=NOW,
    )


def _db(members: list[str]):
    """``ensure_model_in_project`` -> Model, then the live named-set row."""
    db = make_mock_db()
    db.get = AsyncMock(side_effect=[make_model(), _live_set(members)])
    return db


async def _preview(client, members: list[str]):  # noqa: F811
    """Drive the live (non-deployed) preview path for a fixedMembers set."""
    db = _db(members)
    with (
        patch("src.api.named_sets.get_tenant_db", async_gen_from(db)),
        patch("src.api.named_sets.caller_has_role", new=AsyncMock(return_value=True)),
        patch(
            "src.api.named_sets.resolve_effective_persona",
            new=AsyncMock(return_value=None),
        ),
    ):
        resp = await client.post(f"{PREFIX}/{NS_ID}/preview")
    assert resp.status_code == 200, resp.text
    return resp.json()


@pytest.mark.asyncio
async def test_exactly_100_members_is_not_truncated(client):  # noqa: F811
    """Bug-7257: exactly 100 is the full set, so truncated MUST be False.

    Fail-before: the slice-based code returned ``len(items) >= 100`` -> True.
    """
    payload = await _preview(client, _members(100))

    assert payload["total_count"] == 100
    assert payload["truncated"] is False
    assert len(payload["items"]) == 100


@pytest.mark.asyncio
async def test_101_members_is_truncated_and_reports_the_full_count(client):  # noqa: F811
    """Bug-7257: 101 overflows the preview, so total_count MUST be 101, not 100.

    Fail-before: the slice-based code reported ``total_count = len(items) = 100``.
    """
    payload = await _preview(client, _members(101))

    assert payload["total_count"] == 101
    assert payload["truncated"] is True
    assert len(payload["items"]) == PREVIEW_CAP


@pytest.mark.asyncio
async def test_large_set_reports_full_count_not_the_preview_cap(client):  # noqa: F811
    """Bug-7257: a 250-member set MUST report 250, never the 100-row cap.

    Fail-before: the slice-based code reported ``total_count = 100``.
    """
    payload = await _preview(client, _members(250))

    assert payload["total_count"] == 250
    assert payload["truncated"] is True
    assert len(payload["items"]) == PREVIEW_CAP


@pytest.mark.asyncio
async def test_calculated_list_editor_can_preview_every_member(client):  # noqa: F811
    members = _members(101)
    named_list = _live_set(members)
    named_list.list_type = "sql_fixed"
    named_list.builder_definition = {"type": "sql_query", "query": "SELECT Customer FROM Sales", "data_type": "string"}
    db = make_mock_db()
    db.get = AsyncMock(side_effect=[make_model(), named_list])
    with (
        patch("src.api.named_sets.get_tenant_db", async_gen_from(db)),
        patch("src.api.named_sets.caller_has_role", new=AsyncMock(return_value=True)),
        patch("src.api.named_sets.resolve_effective_persona", new=AsyncMock(return_value=None)),
        patch("src.api.named_sets._execute_via_router", new=AsyncMock(return_value={
            "rows": [{"Customer": member} for member in members],
        })),
    ):
        response = await client.post(f"{PREFIX}/{NS_ID}/preview?full_members=true")

    assert response.status_code == 200, response.text
    payload = response.json()
    assert [item["key"] for item in payload["items"]] == members
    assert payload["total_count"] == len(members) and not payload["truncated"]


@pytest.mark.asyncio
async def test_fixed_sql_list_editor_can_preview_every_member_while_ordinary_and_restricted_previews_stay_capped(client):  # noqa: F811
    members = _members(101)

    def _fixed_sql_list():
        named_list = _live_set(members)
        named_list.list_type = "sql_fixed"
        named_list.builder_definition = {
            "type": "fixedMembers",
            "dimension": "Customer",
            "data_type": "string",
            "members": members,
        }
        return named_list

    # Authorized modeller requesting full_members=true on draft receives all 101 ordered keys.
    db_full = make_mock_db()
    db_full.get = AsyncMock(side_effect=[make_model(), _fixed_sql_list()])
    with (
        patch("src.api.named_sets.get_tenant_db", async_gen_from(db_full)),
        patch("src.api.named_sets.caller_has_role", new=AsyncMock(return_value=True)),
        patch("src.api.named_sets.resolve_effective_persona", new=AsyncMock(return_value=None)),
        patch("src.api.named_sets._member_cap", return_value=500),
    ):
        full_resp = await client.post(f"{PREFIX}/{NS_ID}/preview?full_members=true&deployed_only=false")

    assert full_resp.status_code == 200, full_resp.text
    full_payload = full_resp.json()
    assert [item["key"] for item in full_payload["items"]] == members
    assert full_payload["total_count"] == 101
    assert full_payload["truncated"] is False

    # Ordinary preview (full_members=false) stays capped at 100 and marks truncated=True.
    db_default = make_mock_db()
    db_default.get = AsyncMock(side_effect=[make_model(), _fixed_sql_list()])
    with (
        patch("src.api.named_sets.get_tenant_db", async_gen_from(db_default)),
        patch("src.api.named_sets.caller_has_role", new=AsyncMock(return_value=True)),
        patch("src.api.named_sets.resolve_effective_persona", new=AsyncMock(return_value=None)),
        patch("src.api.named_sets._member_cap", return_value=500),
    ):
        default_resp = await client.post(f"{PREFIX}/{NS_ID}/preview?full_members=false&deployed_only=false")

    assert default_resp.status_code == 200, default_resp.text
    default_payload = default_resp.json()
    assert [item["key"] for item in default_payload["items"]] == members[:PREVIEW_CAP]
    assert default_payload["total_count"] == 101
    assert default_payload["truncated"] is True

    # Deployed-only consumption preview stays capped at 100 even when full_members=true is passed.
    deployed_list = _fixed_sql_list()
    served = types.SimpleNamespace(surface=None, deployed_version_id=uuid.uuid4())
    db_deployed = make_mock_db()
    db_deployed.get = AsyncMock(side_effect=[make_model()])
    with (
        patch("src.api.named_sets.get_tenant_db", async_gen_from(db_deployed)),
        patch(
            "src.api.named_sets._load_visible_named_set",
            new=AsyncMock(return_value=(deployed_list, served, None, True)),
        ),
        patch("src.api.named_sets._member_cap", return_value=500),
    ):
        deployed_resp = await client.post(f"{PREFIX}/{NS_ID}/preview?full_members=true&deployed_only=true")

    assert deployed_resp.status_code == 200, deployed_resp.text
    deployed_payload = deployed_resp.json()
    assert [item["key"] for item in deployed_payload["items"]] == members[:PREVIEW_CAP]
    assert deployed_payload["total_count"] == 101
    assert deployed_payload["truncated"] is True

    # Viewer requesting full_members=true stays capped at 100.
    db_viewer = make_mock_db()
    db_viewer.get = AsyncMock(side_effect=[make_model()])
    with (
        patch("src.api.named_sets.get_tenant_db", async_gen_from(db_viewer)),
        patch(
            "src.api.named_sets._load_visible_named_set",
            new=AsyncMock(return_value=(_fixed_sql_list(), served, None, False)),
        ),
        patch("src.api.named_sets._member_cap", return_value=500),
    ):
        viewer_resp = await client.post(f"{PREFIX}/{NS_ID}/preview?full_members=true")

    assert viewer_resp.status_code == 200, viewer_resp.text
    viewer_payload = viewer_resp.json()
    assert [item["key"] for item in viewer_payload["items"]] == members[:PREVIEW_CAP]
    assert viewer_payload["total_count"] == 101
    assert viewer_payload["truncated"] is True
