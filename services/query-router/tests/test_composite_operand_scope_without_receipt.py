"""An operand's scope is read from its governed execution, not from its receipt.

The receipt draft is an internal log and may be absent. The tenant, project
and model an operand ran for are still checked.
"""
from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest

from src.composition.row_aligned_contract import _validate_child_scope

pytestmark = pytest.mark.unit

_MODEL, _PROJECT = uuid.uuid4(), uuid.uuid4()


def _evidence(*, tenant="tenant", project=_PROJECT, model=_MODEL, draft=None):
    return SimpleNamespace(
        bound=SimpleNamespace(model=SimpleNamespace(id=model, project_id=project)),
        tenant_id=tenant, receipt_draft=draft,
    )


def _check(evidence):
    return _validate_child_scope(
        SimpleNamespace(model_id=str(_MODEL)), evidence, tenant_id="tenant", project_id=_PROJECT,
    )


def test_a_matching_operand_with_no_receipt_draft_is_accepted():
    assert _check(_evidence()) == _MODEL


@pytest.mark.parametrize("other", [
    {"tenant": "another-tenant"},
    {"project": uuid.uuid4()},
    {"model": uuid.uuid4()},
])
def test_an_operand_of_another_scope_is_refused_with_or_without_a_receipt_draft(other):
    with pytest.raises(Exception, match="scope does not match"):
        _check(_evidence(**other))


def test_a_receipt_draft_that_disagrees_is_still_refused():
    draft = SimpleNamespace(tenant_id="another-tenant", project_id=_PROJECT, model_id=_MODEL)
    with pytest.raises(Exception, match="scope does not match"):
        _check(_evidence(draft=draft))
