"""Refuse a Model Builder write made from a stale view of the model draft, and
let open editors see that someone else changed the model.

The draft is shared by every tab and every modeller that opens the model, and
each edit is written to it at once. The Model Builder therefore sends, on each
write to the model it has open, the draft revision it last saw in the
``X-Model-Revision`` header. The model service checks it under the per-model
definition lock (``shared.db.model_lock.acquire_model_definition_lock``), which
every model-scoped writer takes before its first write:

* when the draft has moved since that revision, the write is refused with 409
  and the response names the conflict in ``X-Model-Revision-Conflict``;
* otherwise the write moves the revision on by one, in the same transaction,
  and a successful response returns the new value in ``X-Model-Revision`` so
  the tab's next write carries it.

The header is an optional precondition, separate from recording the change.
The model update handler records its write with ``record_draft_change`` even
when the request carries no header (Explorer's rename and description dialog):
the revision moves on in the same transaction and nothing is checked, so an
open editor's next pending-changes read tells its modeller the model changed.

The model read and the pending-changes read return the current revision in the
same header, so the editor learns it when the model opens. No response body
carries it.

The revision is ``Model.dependency_revision``: draft control metadata that the
snapshot serialiser and rehydrator already exclude, so Save, revert and import
never restore it. Background work (optimizer, scheduler, query router) and
other writes without the header take the same lock for operational state and
neither check nor move the revision, so they never make an open editor stale.

``EditorRevisionMiddleware`` binds the record for one HTTP request. It closes
the record when the response starts, so work that runs after the response
(background tasks) cannot be refused or move the revision unseen.
"""
from __future__ import annotations

import re
from contextvars import ContextVar
from dataclasses import dataclass, field
from uuid import UUID

from fastapi import HTTPException, status
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.datastructures import Headers, MutableHeaders
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

MODEL_REVISION_HEADER = "X-Model-Revision"
MODEL_REVISION_CONFLICT_HEADER = "X-Model-Revision-Conflict"

STALE_REVISION_MESSAGE = (
    "This model was changed in another tab or by another modeller after you "
    "opened it, so your change was not saved. Reload the model to see the "
    "latest version, then make your change again."
)

_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
_MODEL_PATH = re.compile(r"/api/v1/projects/([^/]+)/models/([^/]+)(?:/|$)")
_REVISION_VALUE = re.compile(r"[0-9]{1,18}")


@dataclass
class EditorRevision:
    """The revision one model write request was made from, and what it moved to."""

    project_id: UUID
    model_id: UUID
    # Revisions this request may write over: the one the editor saw, then each
    # value this request itself produced. A request may take the lock in more
    # than one transaction; a rolled-back one leaves an earlier value in place.
    # Empty when the request carries no editor revision: nothing to check.
    accepted: set[int] = field(default_factory=set)
    # Whether the lock moves the revision: always with the header, and without
    # it once the handler calls ``record_draft_change``.
    record: bool = True
    latest: int | None = None
    open: bool = True


_editor_revision: ContextVar[EditorRevision | None] = ContextVar(
    "model_editor_revision", default=None,
)


def record_draft_change() -> None:
    """Record the current request's write to its model even without an editor
    revision: a change a modeller makes outside the Model Builder still moves
    the revision, so open editors learn the model changed. Call before the
    model definition lock is taken."""
    request = _editor_revision.get()
    if request is not None and request.open:
        request.record = True


def discard_draft_change() -> None:
    """The handler rolled back the model write it recorded and still answers
    with success (a save that changed nothing). The revision it moved to was
    never stored, so the response reports none and the editor keeps its own;
    reporting it would make the editor's next write look stale."""
    request = _editor_revision.get()
    if request is not None and request.open:
        request.latest = None


async def advance_editor_revision(db: AsyncSession, model_id: UUID) -> None:
    """Move the draft revision for the current recorded model write, after
    checking the editor revision it carries, if any.

    Called by ``acquire_model_definition_lock`` right after the lock is held,
    on the writer's own transaction, so the check, the move and the write they
    guard commit or roll back together. A no-op outside a recorded request.
    """
    request = _editor_revision.get()
    if request is None or not request.open or not request.record:
        return
    if model_id != request.model_id:
        # Another model the same write changes (a multi-model declaration):
        # its own editors must see the change, but the header speaks only for
        # the model in the request path.
        await db.execute(
            text(
                "UPDATE models SET dependency_revision = dependency_revision + 1 "
                "WHERE id = :model_id"
            ),
            {"model_id": model_id},
        )
        return
    revision = (
        await db.execute(
            text(
                "UPDATE models SET dependency_revision = dependency_revision + 1 "
                "WHERE id = :model_id AND project_id = :project_id "
                "RETURNING dependency_revision"
            ),
            {"model_id": model_id, "project_id": request.project_id},
        )
    ).scalar_one_or_none()
    if revision is None:
        # Not a model of the path project: the route's ownership check answers.
        return
    if request.accepted:
        if revision - 1 not in request.accepted:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=STALE_REVISION_MESSAGE,
                headers={MODEL_REVISION_CONFLICT_HEADER: str(revision - 1)},
            )
        request.accepted.add(revision)
    request.latest = revision


class EditorRevisionMiddleware:
    """Bind a model write request, and its ``X-Model-Revision`` if sent, for
    the lock to check and record."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["method"] in _SAFE_METHODS:
            await self.app(scope, receive, send)
            return
        raw = Headers(scope=scope).get(MODEL_REVISION_HEADER)
        match = _MODEL_PATH.search(scope["path"])
        if match is None:
            await self.app(scope, receive, send)
            return
        try:
            project_id, model_id = UUID(match.group(1)), UUID(match.group(2))
        except ValueError:
            # Not a model path (for example ``models/snapshot-import``).
            await self.app(scope, receive, send)
            return
        if raw is not None and not _REVISION_VALUE.fullmatch(raw):
            response = JSONResponse(
                {"detail": f"{MODEL_REVISION_HEADER} must be a whole number."},
                status_code=status.HTTP_400_BAD_REQUEST,
            )
            await response(scope, receive, send)
            return

        request = (
            EditorRevision(project_id, model_id, record=False) if raw is None
            else EditorRevision(project_id, model_id, accepted={int(raw)})
        )

        async def send_with_revision(message: Message) -> None:
            if message["type"] == "http.response.start":
                request.open = False
                # A refused write rolled its transaction back, so the revision
                # it moved to was never stored.
                if request.latest is not None and message["status"] < 400:
                    MutableHeaders(scope=message).append(
                        MODEL_REVISION_HEADER, str(request.latest),
                    )
            await send(message)

        token = _editor_revision.set(request)
        try:
            await self.app(scope, receive, send_with_revision)
        finally:
            _editor_revision.reset(token)
