"""Deploy-route contract for the fact-group assistant (revival plan Lane 3a, D1).

Deploy refuses structurally invalid fact grouping and returns evidence about
competing paths with warnings. The governed query path adjudicates ambiguity.
"""
from __future__ import annotations

import types
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from shared.db.models import Model, ModelVersion

import shared.semantic.join_path_validator as jpv

from .conftest import (
    get_by_class,
    NOW,
    TEST_MODEL_ID,
    TEST_PROJECT_ID,
    bound_model_session,
    client,  # noqa: F401 - fixture
    make_mock_db,
    make_model,
)

pytestmark = pytest.mark.unit

PREFIX = f"/api/v1/projects/{TEST_PROJECT_ID}/models/{TEST_MODEL_ID}"


def _snapshot(*, second_fact: bool) -> dict:
    t = {name: str(uuid.uuid4()) for name in ("f", "f2", "s", "r")}
    tables = [
        {"id": t["f"], "model_id": str(TEST_MODEL_ID), "table_type": "fact", "physical_name": "f"},
        {"id": t["s"], "model_id": str(TEST_MODEL_ID), "table_type": "dimension", "physical_name": "s"},
        {"id": t["r"], "model_id": str(TEST_MODEL_ID), "table_type": "dimension", "physical_name": "r"},
    ]
    columns = [{
        "id": str(uuid.uuid4()), "model_table_id": t["f"], "column_name": "amount", "data_type": "numeric",
    }]

    def join(left: str, right: str) -> dict:
        keys = []
        for table, name in ((left, f"{right}_id"), (right, "id")):
            columns.append({
                "id": str(uuid.uuid4()), "model_table_id": t[table], "column_name": name, "data_type": "integer",
            })
            keys.append({"kind": "physical", "id": columns[-1]["id"]})
        return {
            "id": str(uuid.uuid4()), "left_table_id": t[left], "right_table_id": t[right],
            "join_type": "left", "key_pairs": [{"left": keys[0], "right": keys[1]}],
        }

    if second_fact:
        tables.append({"id": t["f2"], "model_id": str(TEST_MODEL_ID), "table_type": "fact", "physical_name": "f2"})
        joins = [join("f2", "r")]
        members = [t["f"], t["f2"], t["r"]]
    else:
        joins = [join("f", "r"), join("f", "s"), join("s", "r")]
        members = [t["f"], t["s"], t["r"]]
    return {
        "schema_version": 13,
        "model": {"id": str(TEST_MODEL_ID)},
        "tables": tables,
        "columns": columns,
        "joins": joins,
        "measures": [],
        "dimensions": [{"id": str(uuid.uuid4()), "name": "region"}],
        "hierarchies": [],
        "fact_groups": [{
            "id": str(uuid.uuid4()), "model_id": str(TEST_MODEL_ID), "name": "Sales",
            "table_bindings": [{"model_table_id": m} for m in members],
        }],
    }


def _fixture(snapshot: dict):
    version_id = uuid.uuid4()
    model = make_model()
    model.deploy_epoch = 5
    version = types.SimpleNamespace(
        id=version_id, model_id=TEST_MODEL_ID, version_number=1, summary=None,
        snapshot_json=snapshot, created_at=NOW, created_by="user@example.com",
    )
    db = make_mock_db()
    db.get = get_by_class({Model: model, ModelVersion: version})
    db.refresh = AsyncMock()
    result = MagicMock()
    result.scalar_one_or_none.return_value = None
    result.scalars.return_value.all.return_value = []
    result.first.return_value = None
    db.execute = AsyncMock(return_value=result)
    return db, model, version_id


async def _deploy(client, db, version_id, differing=None):
    async def fake_prove(*, items, **_kwargs):
        verdicts = []
        for item in items:
            for pair in item.path_pairs:
                measured = differing is not None
                verdicts.append(jpv.PathVerdict(
                    pair, item.key, item.group_id, measured,
                    (differing == 0) if measured else None,
                    {"n_differing": differing} if measured else {},
                    "measured" if measured else "anchor_has_no_key",
                ))
        return verdicts

    with patch("src.api.versions.get_tenant_db", bound_model_session(db)), \
            patch("src.api.versions._validate_join_population_on_deploy", AsyncMock(return_value=[])), \
            patch.object(jpv, "prove_path_pairs", fake_prove):
        return await client.post(f"{PREFIX}/deploy", json={"version_id": str(version_id)})


@pytest.mark.asyncio
async def test_group_with_unlinked_facts_refuses_deploy(client):  # noqa: F811
    db, model, version_id = _fixture(_snapshot(second_fact=True))
    response = await _deploy(client, db, version_id)
    assert response.status_code == 409, response.text
    detail = response.json()["detail"]
    assert detail["code"] == "FACT_GROUP_ASSISTANT_BLOCKED"
    assert [i["kind"] for i in detail["items"]] == ["group_not_connected"]
    # Bug-14742: the refusal names the fact group and its tables.
    [item] = detail["items"]
    assert item["group_name"] == "Sales"
    assert sorted(item["table_names"]) == ["f", "f2"]
    assert model.deployed_version_id is None
    db.commit.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("differing", [0, 4, None])
async def test_ambiguous_paths_deploy_with_path_evidence(client, differing):  # noqa: F811
    """Bug-13707: the deploy response identifies competing paths, including a missing fact key."""
    db, model, version_id = _fixture(_snapshot(second_fact=False))
    response = await _deploy(client, db, version_id, differing=differing)
    assert response.status_code == 200, response.text
    assert model.deployed_version_id == version_id
    [item] = response.json()["fact_group_assistant"]["warnings"]
    assert item["situation"] == "direct_vs_indirect"
    assert item["options"][0]["code"] == "remove_indirect_join"
    assert item["severity"] == "warning" and not item["blocking"]
    assert item["path_pairs"][0]["proof"] == {
        "measured": differing is not None,
        "equivalent": None if differing is None else differing == 0,
        "metrics": {} if differing is None else {"n_differing": differing},
        "reason": "anchor_has_no_key" if differing is None else "measured",
    }
