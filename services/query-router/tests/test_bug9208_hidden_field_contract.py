"""Bug-9208 — hidden fields are CURATION; access is persona and CLS.

DECISION (2026-09-01, Option A): keep ``is_hidden`` as curation. Do not convert
presentation metadata into authorization policy. These tests record that
decision as executable contract so it is not re-litigated from first principles
by the next reviewer who notices that a hidden field is readable.

Two properties are pinned here, and it is the COMBINATION that Bug-9208
reported as an engine-security defect:

1. An explicitly named hidden measure resolves on the business view. Naming a
   field is not discovery, and curation does not gate it.
2. No persona bound means no allow-list enforcement — because an unassigned
   caller is unrestricted BY DESIGN, not because enforcement was skipped.

Together those read like a bypass, and they are not one. The property that
makes them safe lives in the resolver and is pinned in
``shared/tests/test_bug9208_persona_assignment_contract.py``: an ASSIGNED
persona applies whether or not the caller asks for one, so the base catalogue
cannot be used to shed a restriction.

The real defect Bug-9208 identified was product LANGUAGE that sold curation as
a security boundary. That is fixed in the help pages and the UI strings, not
here.
"""
from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from src.security.persona_gate import apply_persona_gate


@pytest.mark.asyncio
async def test_bug9208_no_persona_means_no_allow_list_enforcement():
    """Contract, not a gap. An unassigned caller is unrestricted by design.

    ``apply_persona_gate`` returning immediately for a falsy persona id is the
    documented matrix ("no assignment -> everything in the model"). Restriction
    comes from ASSIGNING a persona, or from CLS/RLS — never from the absence of
    an assignment, and never from hiding a field.
    """
    db = AsyncMock()
    bound = object()
    for empty in (None, ""):
        assert await apply_persona_gate(
            db, model_id="m1", persona_id=empty, bound=bound
        ) is None
    db.execute.assert_not_awaited()
