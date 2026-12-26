"""Bug-8895: the quantile serving master is read where the operator sets it.

``quantile_routing.proof_mode`` is a system-level setting. The matcher read it
through the tenant session, which cannot see system settings, so it always got
the default ("off") and an operator's "enforce" was never applied. It is now
read from the system settings snapshot; the per-model override is still read
from the model.

Test escape: the serving tests patched ``_resolve_quantile_enforce`` itself.
Guard: this file, plus the repository-wide level check
``shared/config/tests/test_system_level_settings_reads.py`` (Bug-11176).
Tier: T1.
"""
from __future__ import annotations

import types
from unittest.mock import AsyncMock, patch

import pytest

from src.routing.aggregate_matcher import _resolve_quantile_enforce

pytestmark = pytest.mark.asyncio


def _bound():
    return types.SimpleNamespace(model=types.SimpleNamespace(id="model-1"))


@pytest.mark.parametrize(("system", "model", "expected"), [
    ("enforce", "enforce", True),
    ("enforce", "off", False),
    ("off", "enforce", False),
])
async def test_master_comes_from_the_system_snapshot(system, model, expected, caplog):
    model_reads = AsyncMock(return_value=model)
    with patch("shared.config.bootstrap.system_snapshot_get",
               side_effect=lambda key: system if key == "quantile_routing.proof_mode" else None), \
            patch("shared.config.resolver.get_setting", new=model_reads):
        assert await _resolve_quantile_enforce(_bound(), AsyncMock()) is expected
    # The model's own override is the only setting read through the tenant session.
    for call in model_reads.await_args_list:
        assert call.args[0] == "quantile_routing.model_proof_mode"
    assert not any(record.levelname == "WARNING" for record in caplog.records)


@pytest.mark.parametrize("failing_setting", [
    "quantile_routing.proof_mode", "quantile_routing.model_proof_mode",
])
async def test_failed_quantile_setting_is_disabled_and_safely_operator_visible(failing_setting, caplog):
    """Bug-8916: preserve the safe fallback and identify its failing owner
    without leaking exception text, which can contain configuration secrets."""
    failure = RuntimeError("secret credential in backend exception")
    with patch(
        "shared.config.bootstrap.system_snapshot_get",
        side_effect=failure if failing_setting == "quantile_routing.proof_mode" else None,
        return_value="enforce",
    ), patch("shared.config.resolver.get_setting", new=AsyncMock(side_effect=failure)):
        assert await _resolve_quantile_enforce(_bound(), AsyncMock()) is False
    assert any(record.levelname == "WARNING" for record in caplog.records)
    assert failing_setting in caplog.text
    assert "RuntimeError" in caplog.text
    assert "secret" not in caplog.text
