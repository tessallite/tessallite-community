"""Isolate the cross-store lock dependency in mocked-database unit suites."""
from unittest.mock import AsyncMock

import pytest


@pytest.fixture(autouse=True)
def isolate_authority_fence_for_unit_tests(request, monkeypatch):
    """Real ordering is tested by the publication DB owner, without this stub.

    Other unit tests retain their own SQL/CRUD assertions; a mock tenant session
    cannot acquire a real cross-database transaction lock.
    """
    if request.node.get_closest_marker("integration") or "integration" in request.node.path.parts:
        return
    from shared.auth import authority_fence

    monkeypatch.setattr(authority_fence, "acquire_authority_fence", AsyncMock(return_value=None))
    monkeypatch.setattr(authority_fence, "lock_system_authority", AsyncMock(return_value=None))
    monkeypatch.setattr(authority_fence, "lock_calendar_storage", AsyncMock(return_value=None))
