"""Tests for the shared physical-retirement completion ordering."""
from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from shared.physical_retirement import complete_physical_retirement


@pytest.mark.asyncio
async def test_success_calls_success_bookkeeping_after_delete() -> None:
    events: list[str] = []

    async def delete() -> None:
        events.append("delete")

    async def success() -> None:
        events.append("success")

    result = await complete_physical_retirement(delete, on_success=success)

    assert result is True
    assert events == ["delete", "success"]


@pytest.mark.asyncio
async def test_deletion_exception_calls_failure_and_not_success() -> None:
    failure = AsyncMock()
    success = AsyncMock()
    error = RuntimeError("target unavailable")

    async def delete() -> None:
        raise error

    with pytest.raises(RuntimeError, match="target unavailable") as raised:
        await complete_physical_retirement(
            delete,
            on_success=success,
            on_failure=failure,
        )

    assert raised.value is error
    failure.assert_awaited_once_with(error)
    success.assert_not_awaited()


@pytest.mark.asyncio
async def test_false_deletion_calls_failure_and_not_success() -> None:
    failure = AsyncMock()
    success = AsyncMock()

    async def delete() -> bool:
        return False

    result = await complete_physical_retirement(
        delete,
        on_success=success,
        on_failure=failure,
    )

    assert result is False
    failure.assert_awaited_once_with(None)
    success.assert_not_awaited()


@pytest.mark.asyncio
async def test_success_callback_failure_is_not_disguised() -> None:
    error = RuntimeError("bookkeeping failed")
    success = AsyncMock(side_effect=error)

    async def delete() -> None:
        return None

    with pytest.raises(RuntimeError, match="bookkeeping failed") as raised:
        await complete_physical_retirement(delete, on_success=success)

    assert raised.value is error


@pytest.mark.asyncio
async def test_failure_callback_failure_is_not_disguised() -> None:
    error = RuntimeError("retry bookkeeping failed")
    failure = AsyncMock(side_effect=error)

    async def delete() -> None:
        raise RuntimeError("drop failed")

    with pytest.raises(RuntimeError, match="retry bookkeeping failed") as raised:
        await complete_physical_retirement(delete, on_failure=failure)

    assert raised.value is error
