"""Current row-population proof for stored model-wide values."""

from __future__ import annotations

from shared.security import RowSecurityCompileError, compile_row_security
from shared.security.predicate_compiler import Principal


async def effective_row_security_narrows(
    db, *, model_id, current_user, bypasses_rls: bool,
) -> bool:
    """Ask the existing policy compiler whether this caller's rows are narrowed."""
    if bypasses_rls:
        return False
    from src.api.row_security import _resolve_model_connector

    connector, connector_note = await _resolve_model_connector(db, model_id)
    compiled = await compile_row_security(
        model_id, Principal.from_current_user(current_user), db,
        connector=connector,
    )
    if compiled is None:
        # A preview dialect fallback only matters when there is a predicate.
        return False
    if connector_note is not None:
        raise RowSecurityCompileError(connector_note)
    return True
