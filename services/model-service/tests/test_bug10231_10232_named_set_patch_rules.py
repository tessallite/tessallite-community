"""Named-set PATCH rules (round-3 review).

Bug-10231: converting an existing set to sql_fixed without renaming it must
pass the shared @-namespace check (it used to run only on rename).
Bug-10232: changing certification to a privileged status is decided by the
caller's effective binding (caller_has_role), not by the token's coarse role.
"""
from __future__ import annotations

import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from shared.db.models import Model, NamedSet
from shared.schemas.domains.governance_advanced import NamedSetUpdate
from shared.tests.scoped_records import scoped_scalar
from src.auth.middleware import CurrentUser
from tests.conftest import TEST_MODEL_ID, TEST_PROJECT_ID
from tests.test_named_sets_validation import _model, _named_set

pytestmark = pytest.mark.unit


def _db(ns):
    db = MagicMock()
    rows = {Model: _model(), NamedSet: ns}
    db.get = AsyncMock(side_effect=lambda entity, _id, **_kw: rows.get(entity))
    result = MagicMock()
    result.first.return_value = None
    result.scalar_one_or_none.return_value = None
    result.scalars.return_value.all.return_value = []
    db.execute = AsyncMock(return_value=result)
    db.scalar = AsyncMock(side_effect=scoped_scalar(db))
    db.commit = AsyncMock()
    db.rollback = AsyncMock()
    db.refresh = AsyncMock()
    db.flush = AsyncMock()
    db.add = MagicMock()
    return db


async def _patch(db, body, user, *, admin: bool = False, collision=None):
    from src.api import named_sets

    async def _tenant_db(_t):
        yield db

    with (
        patch.object(named_sets, "get_tenant_db", _tenant_db),
        patch.object(named_sets, "acquire_model_definition_lock", AsyncMock()),
        patch.object(named_sets, "caller_has_role", AsyncMock(return_value=admin)) as role,
        patch.object(named_sets, "_check_parameter_namespace_collision",
                     AsyncMock(side_effect=collision)) as ns_check,
        patch.object(named_sets, "_create_version", AsyncMock(return_value=1)),
        patch.object(named_sets, "_model_source_system", AsyncMock(return_value=None)),
    ):
        try:
            await named_sets.update_named_set(
                TEST_PROJECT_ID, TEST_MODEL_ID, uuid.uuid4(), body, user,
            )
        except HTTPException as exc:
            return exc, role, ns_check
    return None, role, ns_check


_FIXED = {
    "type": "fixedMembers", "dimension": "country", "data_type": "string",
    "members": ["GB"],
}
_MEMBER = CurrentUser(user_id="m@x.com", tenant_id="t", email="m@x.com", role="member")


@pytest.mark.asyncio
async def test_type_only_conversion_into_sql_fixed_runs_the_namespace_check():
    ns = _named_set(name="Region", list_type="advanced_mdx")
    collision = HTTPException(status_code=409, detail="A model parameter called '@Region' already exists")
    body = NamedSetUpdate(list_type="sql_fixed", builder_definition=_FIXED)
    exc, _role, ns_check = await _patch(_db(ns), body, _MEMBER, collision=collision)
    ns_check.assert_awaited_once()
    assert ns_check.await_args.args[2] == "Region"
    assert exc is not None and exc.status_code == 409


@pytest.mark.asyncio
async def test_echoed_unchanged_name_on_conversion_is_still_checked():
    ns = _named_set(name="Region", list_type="advanced_mdx")
    body = NamedSetUpdate(name="Region", list_type="sql_fixed", builder_definition=_FIXED)
    _exc, _role, ns_check = await _patch(_db(ns), body, _MEMBER)
    ns_check.assert_awaited_once()


@pytest.mark.asyncio
async def test_existing_quoted_sql_list_allows_unchanged_name_and_refuses_invalid_rename_or_conversion():
    quoted = _named_set(
        name="Top 10 Channels by Volume", list_type="sql_fixed", expression="",
        builder_definition=_FIXED,
    )
    exc, _role, ns_check = await _patch(
        _db(quoted),
        NamedSetUpdate(name="Top 10 Channels by Volume", description="Updated"),
        _MEMBER,
    )
    assert exc is None
    ns_check.assert_not_awaited()
    assert quoted.name == "Top 10 Channels by Volume"
    assert quoted.description == "Updated"

    rename_exc, _role, _ns_check = await _patch(
        _db(quoted),
        NamedSetUpdate(name="Another Spaced Name"),
        _MEMBER,
    )
    assert rename_exc is not None and rename_exc.status_code == 422

    mdx = _named_set(name="Top 10 Channels by Volume", list_type="advanced_mdx")
    convert_exc, _role, _ns_check = await _patch(
        _db(mdx),
        NamedSetUpdate(list_type="sql_fixed", builder_definition=_FIXED),
        _MEMBER,
    )
    assert convert_exc is not None and convert_exc.status_code == 422


@pytest.mark.asyncio
async def test_member_token_with_effective_admin_binding_may_certify():
    ns = _named_set(certification_status="draft")
    exc, role, _ns = await _patch(
        _db(ns), NamedSetUpdate(certification_status="certified"), _MEMBER, admin=True,
    )
    assert exc is None or exc.status_code != 403
    role.assert_awaited_once()
    assert role.await_args.args[3] == "admin"
    assert role.await_args.kwargs["model_id"] == TEST_MODEL_ID


@pytest.mark.asyncio
async def test_admin_token_with_only_modeler_binding_may_not_certify():
    ns = _named_set(certification_status="draft")
    admin_token = CurrentUser(user_id="a@x.com", tenant_id="t", email="a@x.com", role="admin")
    exc, _role, _ns = await _patch(
        _db(ns), NamedSetUpdate(certification_status="certified"), admin_token, admin=False,
    )
    assert exc is not None and exc.status_code == 403
    assert ns.certification_status == "draft"
