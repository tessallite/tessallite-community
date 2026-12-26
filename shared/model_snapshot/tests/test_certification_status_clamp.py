"""Certification imports preserve valid values and refuse invalid governance."""
from copy import deepcopy

import pytest

from shared.model_snapshot.rehydrator import (
    ModelImportError, SnapshotSchemaError, _clamp_certification_status,
    _clamp_imported_certification,
)


@pytest.mark.parametrize("value", ["draft", "shared", "certified", "deprecated"])
def test_declared_certification_is_preserved(value):
    row = {"certification_status": value}
    _clamp_certification_status(row, object_kind="kpis", object_id="k")
    assert row["certification_status"] == value


@pytest.mark.parametrize("value", [None, "pending", False])
def test_invalid_certification_refuses_without_changing_the_value(value):
    """Bug-12136/Bug-12141: explicit NULL cannot become a draft definition."""
    row = {"certification_status": value}
    with pytest.raises(SnapshotSchemaError, match="certification_status"):
        _clamp_certification_status(row, object_kind="kpis", object_id="k")
    assert row["certification_status"] is value


def test_non_admin_import_refuses_certified_governance_instead_of_downgrading():
    """Bug-12136: permission enforcement must not silently rewrite a bundle."""
    snapshot = {"kpis": [{"certification_status": "certified"}]}
    original = deepcopy(snapshot)
    with pytest.raises(ModelImportError) as error:
        _clamp_imported_certification(snapshot, is_admin=False)
    assert error.value.status_code == 403
    assert snapshot == original
    _clamp_imported_certification(snapshot, is_admin=True)
    assert snapshot == original
