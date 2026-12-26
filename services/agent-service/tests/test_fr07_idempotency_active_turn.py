"""FR-07: same-key retry of an active turn must not start duplicate execution.

When a retry arrives with the same idempotency key while the original turn
is still streaming, the reservation must return is_duplicate=True so the
caller does NOT re-run the pipeline.

A stale streaming turn (older than 10 minutes) is treated as dead/orphaned
and allows re-execution (is_duplicate=False).

Acceptance:
  1. Recent streaming + same key -> is_duplicate=True (no re-run)
  2. Stale streaming + same key -> is_duplicate=False (recover)
  3. Completed + same key -> is_duplicate=True (replay)
  4. No existing turn -> is_duplicate=False (first run)
"""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.api.conversations import _reserve_turn, _TurnReservation


def _mock_turn(*, status="streaming", idempotency_key="key-1",
               created_minutes_ago=1):
    turn = MagicMock()
    turn.id = uuid.uuid4()
    turn.turn_index = 0
    turn.status = status
    turn.idempotency_key = idempotency_key
    turn.created_at = datetime.now(timezone.utc) - timedelta(minutes=created_minutes_ago)
    return turn


def _mock_db(existing_turn=None):
    db = AsyncMock()
    result = MagicMock()
    result.scalar_one_or_none.return_value = existing_turn
    db.execute.return_value = result
    db.scalar.return_value = 0
    return db


@pytest.mark.asyncio
async def test_recent_streaming_same_key_is_duplicate():
    """A retry while the original is still streaming must not re-run."""
    turn = _mock_turn(status="streaming", created_minutes_ago=1)
    db = _mock_db(existing_turn=turn)

    reservation = await _reserve_turn(
        db, uuid.uuid4(),
        user_message="hello",
        idempotency_key="key-1",
    )

    assert reservation.is_duplicate is True
    assert reservation.existing_turn_id == turn.id
    assert reservation.existing_status == "streaming"


@pytest.mark.asyncio
@pytest.mark.parametrize("joined", [1, 0])
async def test_stale_streaming_same_key_allows_rerun(joined):
    """A dead/orphaned streaming turn (>10 min) allows re-execution once the
    re-running process has joined its owners; a turn that finished before the
    join is replayed instead of re-run."""
    turn = _mock_turn(status="streaming", created_minutes_ago=15)
    db = _mock_db(existing_turn=turn)
    db.execute.return_value.rowcount = joined

    with patch("shared.agent.turn_ownership.current_owner", return_value=uuid.uuid4()):
        reservation = await _reserve_turn(
            db, uuid.uuid4(),
            user_message="hello",
            idempotency_key="key-1",
        )

    assert reservation.is_duplicate is (not joined)
    assert reservation.existing_turn_id == turn.id
    db.commit.assert_awaited()


@pytest.mark.asyncio
async def test_completed_same_key_replays():
    """A completed turn with the same key replays without re-running."""
    turn = _mock_turn(status="ok", created_minutes_ago=5)
    db = _mock_db(existing_turn=turn)

    reservation = await _reserve_turn(
        db, uuid.uuid4(),
        user_message="hello",
        idempotency_key="key-1",
    )

    assert reservation.is_duplicate is True
    assert reservation.existing_turn_id == turn.id
    assert reservation.existing_status == "ok"
