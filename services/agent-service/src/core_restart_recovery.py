"""Finish agent turns interrupted by a restart of the agent service."""
from __future__ import annotations

from datetime import datetime

from shared.agent.turn_ownership import recover_abandoned_turns
from shared.db.session import get_tenant_session_factory


async def recover(exited_at: datetime | None) -> dict[str, int]:
    """Close every unfinished turn all of whose agent processes have ended.

    Runs at every start, before this agent process serves any request, whether
    or not a Core exit was recorded (``exited_at`` is not needed: ownership,
    not time, decides). A turn any of whose owning processes is still alive,
    here or on another replica, keeps running. A turn with no recorded owner
    was written before ownership was recorded and is closed here. The
    scheduler's recurring reconciliation runs the owner closure for a process
    that ends after this start (``shared/agent/turn_ownership.py``).
    """
    return await recover_abandoned_turns(get_tenant_session_factory, unowned=True)
