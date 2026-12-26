"""The one place model-service picks the credential it forwards to query-router.

Bug-10251: this was implemented six times (four ``_extract_bearer`` copies, the
named-set ``_forward_token`` and four inline KPI expressions); Bug-10216 arose
from one copy drifting. Both helpers return the credential authentication
selected for this request (``shared.auth.credential.select_credential``: the
``Authorization`` header or the ``access_token`` cookie).
"""
from __future__ import annotations

from fastapi import HTTPException, Request

from shared.auth.credential import select_credential


def forward_token(request: Request) -> str:
    """The selected credential of ``request``; 401 when there is none."""
    token = select_credential(request).token
    if token:
        return token
    raise HTTPException(status_code=401, detail="Bearer token required")


def forward_user_token(current_user: object) -> str:
    """The selected credential the auth dependency stored on the user
    (``raw_token``, set from the same ``select_credential``)."""
    return getattr(current_user, "raw_token", None) or ""
