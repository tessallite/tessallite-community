"""Body-parameter foreign-key scope for agent-service routes.

DEFECT CLASS: "unscoped body foreign key". A route authorises the CALLER for
the project named in the URL PATH (``src/auth/project_access.py``) and then
writes an id taken from the REQUEST BODY into a persisted row without proving
that the referenced entity belongs to that project. Caller authorisation is
necessary and never sufficient: a modeller legitimately bound to project A can
submit project B's UUID and have it persisted, after which project A's agent
runs on project B's LLM provider credentials, judges with project B's rubric,
or reports project B's persona name back to the caller.

Every entity this service references from a request body is PROJECT-owned —
``LLMProviderConfig``, ``AgentJudgeRubric``, ``ProjectPersona``, ``Model``.
The shared project_scope module verifies ownership. This adapter retains
the agent API's validation messages and permits body references to Model.

The existing idiom, and what changed
------------------------------------
Before this module the service had four hand-written copies of
``row = await db.get(Entity, body_id); if row is None or row.project_id !=
project_id: raise HTTPException(...)``:

* ``conversations._validate_pinned_model`` — 422
* ``conversations.create_conversation``'s inline persona check — 422
* ``agent_config.replace_allow_list`` — 400
* ``agent_config.upsert_model_context`` — 400

Four copies of one rule had already produced the failure mode this codebase
knows well: the copies drifted on status code, and the surfaces that were
never given a copy at all (``PATCH /config``, ``PUT /config``,
``PATCH /conversations/{id}``'s ``persona_id``) were simply open. The two 400
sites were later aligned (Bug-8934): ``replace_allow_list`` uses this helper
(422), and ``upsert_model_context`` addresses its model in the PATH, so a
model outside the project is a 404 there.

STATUS CODE: 422. The addressed PATH resource exists and the caller is
authorised for it; what is wrong is the submitted PAYLOAD. Answering 404 would
misreport the path resource. This matches ``conversations.py``'s existing
choice for exactly this shape.

ERROR SHAPE: a plain STRING ``detail``, deliberately, and NOT the structured
``{error_code, field, ids, message}`` dict that model-service's ``_scope``
family raises. Three SPA screens (``ProjectLLMScreen``, ``ProjectAgentTabs``,
``ModelLLMFunctions``) read ``err.response.data.detail`` and render it
straight into an MUI ``<Alert>`` typed as ``string``; handing them an object
renders nothing useful at best and throws in React at worst. The message TEXT
is aligned with ``_scope``'s wording so the two services read the same to a
user even though the envelope differs.

ANTI-ORACLE: "no such row anywhere" and "a row in another project" produce the
SAME status and the SAME message. The ownership predicate is inside the
SELECT, so there is one outcome for both and the code cannot accidentally
branch on existence. Echoing the offending id back is safe: it is the client's
own input.

CALL IT BEFORE THE WRITE — before ``db.add``, before any ``setattr`` loop, and
before any side effect the request would otherwise perform on its way to being
refused.
"""
from __future__ import annotations

import re
from typing import Any, Optional
from uuid import UUID

from fastapi import HTTPException, status

from shared.auth.project_scope import project_reference


def _entity_noun(entity: type) -> str:
    """"LLMProviderConfig" -> "an LLM provider config". Wording only.

    Runs of capitals are kept intact so an acronym class does not reach the end
    user as "a l l m provider config", and the article follows the first letter.
    """
    name = getattr(entity, "__name__", "row")
    words = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", name)
    words = re.sub(r"(?<=[A-Z])(?=[A-Z][a-z])", " ", words)
    words = " ".join(w if w.isupper() else w.lower() for w in words.split())
    article = "an" if words[:1].lower() in "aeio" else "a"
    return f"{article} {words}"


def _as_uuid(value: Any) -> Optional[UUID]:
    """Normalise a client-supplied id to ``UUID`` (``None`` passes through).

    Route schemas type these fields as ``UUID`` already; this exists so the
    helper can never compare ``str`` to ``UUID`` and silently match nothing.
    """
    if value is None:
        return None
    if isinstance(value, UUID):
        return value
    try:
        return UUID(str(value))
    except (AttributeError, TypeError, ValueError):
        return None


def _not_in_project(*, field_name: str, ref_id: str, noun: str) -> HTTPException:
    """The one rejection every guard in this module raises.

    Identical for "no such row anywhere" and "a row in another project" — see
    ANTI-ORACLE above.
    """
    shown = ref_id if len(ref_id) <= 64 else ref_id[:64] + "..."
    return HTTPException(
        status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
        detail=(
            f"{field_name} does not reference {noun} in this project: {shown}."
        ),
    )


async def ensure_ref_in_project(
    db,
    entity: type,
    *,
    ref_id: Any | None,
    project_id: UUID,
    field_name: str,
    required: bool = False,
    noun: str | None = None,
):
    """Prove a body-supplied foreign key points at a row THIS PROJECT owns.

    WHAT IT PROVES, in one query: a row with id ``ref_id`` exists in
    ``entity`` and its ``project_id`` is the project named in the URL PATH.
    Nothing else — it makes no statement about the row's state; assert extra
    state at the call site.

    ``project_id`` MUST come from the URL path. A body-supplied project_id
    makes the predicate self-referential and proves nothing.

    ``None`` NEVER means "not validated". The helper returns ``None`` in
    exactly one case — the caller supplied no id — and RAISES in every failure
    case, so a caller cannot mistake a rejected reference for an absent one.
    An absent OPTIONAL foreign key is not a scope violation, which is why the
    default is permissive; that is also what lets a caller apply the guard
    unconditionally on a PATCH field that is PRESENT-but-null (an explicit
    unbind) instead of wrapping it in ``if body.x:`` and losing the guard on
    the other branch.

    Pass ``required=True`` when the business rule needs the reference present.

    Every id argument is keyword-only so a transposed ``(ref_id, project_id)``
    pair — which would be a silently-passing authorisation check — is
    unexpressible.

    ``Model`` is an ACCEPTED entity here, unlike in model-service's
    ``_scope.ensure_ref_in_project`` which refuses it. That is a deliberate
    difference, not drift: model-service's project-addressed routes always
    carry a path ``model_id``, so a body-supplied model id there is a hazard
    the helper should not legitimise. This service's ``/projects/{id}/agent``
    routes carry NO path model, and ``primary_model_id`` / ``pinned_model_id``
    are genuine body references to a model inside the path project — refusing
    ``Model`` here would only push those two back into a hand-rolled check.
    """
    label = noun or _entity_noun(entity)
    if ref_id is None:
        if required:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=f"{field_name} is required and must name {label}.",
            )
        return None
    parsed = _as_uuid(ref_id)
    row = await project_reference(db, entity, project_id=project_id, ref_id=parsed)
    if row is None:
        raise _not_in_project(
            field_name=field_name, ref_id=str(parsed if parsed is not None else ref_id), noun=label
        )
    return row
