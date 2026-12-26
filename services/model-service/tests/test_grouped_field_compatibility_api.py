"""The matrix consumes the router's group surface, including overlapping measures."""
from __future__ import annotations

import types
import uuid
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from shared.semantic.field_compatibility import evaluate_field_compatibility
from src.auth.middleware import CurrentUser, get_current_user
from src.main import app
from .test_field_compatibility_api import (
    MODEL_ID, PROJECT_ID, _field, _mock_db, _snapshot_from_rows,
    _two_joined_dimensions, _yield_db,
)

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]


def fixture():
    rows = _two_joined_dimensions()
    other, shared = uuid.uuid4(), uuid.uuid4()
    rows["measures"].extend([
        _field(other, "other_amount", "Other amount", rows["teacher_dim_id"]),
        _field(shared, "school_count", "School count", rows["dimensions"][0].source_column_id),
    ])
    # The other measure reads the other table's physical column.
    rows["measures"][1].source_column_id = rows["dimensions"][1].source_column_id
    groups = [uuid.uuid4(), uuid.uuid4()]
    version_id = uuid.uuid4()
    model = types.SimpleNamespace(id=MODEL_ID, project_id=PROJECT_ID, deployed_version_id=version_id)
    snapshot = _snapshot_from_rows(rows)
    snapshot["fact_groups"] = [{"id": str(group)} for group in groups]
    version = types.SimpleNamespace(id=version_id, model_id=MODEL_ID, snapshot_json=snapshot)
    surface = {
        "model_id": str(MODEL_ID), "deployed_version_id": str(version_id), "persona_id": None,
        "fact_group_id": None, "measures": [str(field.id) for field in rows["measures"]],
        "dimensions": [str(field.id) for field in rows["dimensions"]],
        "hierarchies": [], "columns": [], "user_defined_attributes": [], "targets": [],
        "grouping": {"mode": "multiple", "fact_groups": [
            {"id": str(group), "name": name,
             "measures": [{"id": str(field.id), "name": field.name} for field in fields],
             "dimensions": [{"id": str(dimension.id), "name": dimension.name}]}
            for group, name, fields, dimension in (
                (groups[0], "First", [rows["measures"][0], rows["measures"][2]], rows["dimensions"][0]),
                (groups[1], "Second", rows["measures"][1:], rows["dimensions"][1]),
            )], "conformed_dimensions": []},
    }
    return rows, model, version, surface


async def request_matrix(rows, model, version, surface, *, params=(), persona=None,
                         probe=None, probe_status=200, method="GET"):
    db = _mock_db(rows, model=model, version=version)
    user = CurrentUser(user_id="modeler@example.test", tenant_id="tenant", email="modeler@example.test",
                       role="modeler", raw_token="test-token")
    app.dependency_overrides[get_current_user] = lambda: user
    real_client = httpx.AsyncClient
    requests = []
    def reply(request):
        requests.append(request)
        if request.url.path.endswith("/explain/batch"):
            return httpx.Response(probe_status, json=probe(request))
        return httpx.Response(200, json=surface)
    def router_client(*args, **kwargs):
        return real_client(*args, **kwargs, transport=httpx.MockTransport(reply))
    try:
        async with real_client(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
            with (
                patch("src.api.field_compatibility.get_tenant_db", lambda tenant_id: _yield_db(db)),
                patch("src.api._field_surface.httpx.AsyncClient", router_client),
                patch("src.api.field_compatibility.resolve_effective_persona", AsyncMock(return_value=persona)),
            ):
                path = f"/api/v1/projects/{PROJECT_ID}/models/{MODEL_ID}/field-compatibility"
                if method == "POST":
                    selection = {}
                    for name, value in params:
                        selection.setdefault(name, []).append(value)
                    response = await client.post(path, json=selection)
                else:
                    response = await client.get(path, params=params)
    finally:
        app.dependency_overrides.pop(get_current_user, None)
    if probe is None:
        assert len(requests) == 1
    assert requests[0].headers["authorization"] == "Bearer test-token"
    if persona:
        assert requests[0].url.params["persona_id"] == str(persona.id)
    return response


@pytest.mark.parametrize("has_persona, method", [(False, "GET"), (True, "GET"), (True, "POST")])
async def test_bug11084_offers_only_dimensions_proved_with_this_measure(has_persona, method):
    """The POST carries the ids of a model that a web address cannot hold (Bug-19523)."""
    rows, model, version, surface = fixture()
    old = evaluate_field_compatibility(model_id=MODEL_ID, measures=rows["measures"],
        dimensions=rows["dimensions"], tables=rows["tables"], columns=rows["columns"], joins=rows["joins"])
    assert set(old.measures[rows["measure_id"]].compatible_dimension_ids) == {
        rows["school_dim_id"], rows["teacher_dim_id"]}
    persona = types.SimpleNamespace(id=uuid.uuid4(), includes_hidden_columns=False) if has_persona else None
    response = await request_matrix(rows, model, version, surface, persona=persona, method=method, params=[
        ("measure_ids", str(rows["measures"][0].id)), ("measure_ids", str(rows["measures"][1].id)),
        ("dimension_ids", str(rows["school_dim_id"])), ("dimension_ids", str(rows["teacher_dim_id"])),
    ])
    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "incompatible"
    entry = payload["measures"][str(rows["measure_id"])]
    assert entry["compatible_dimension_ids"] == [str(rows["school_dim_id"])]
    assert entry["incompatible_dimensions"][str(rows["teacher_dim_id"])]["code"] == "NO_JOIN_PATH"
    assert "Teacher" in entry["incompatible_dimensions"][str(rows["teacher_dim_id"])]["message"]
    assert entry["incompatible_dimensions"][str(rows["teacher_dim_id"])]["compatible_dimension_names"] == ["School"]
    assert payload["multi_measure"]["common_dimension_ids"] == []
    assert len(payload["multi_measure"]["conflicts_by_measure"]) == 2


async def test_a_shared_field_pairs_with_the_measures_of_the_groups_it_is_bound_in():
    """Bug-19486: measures of different groups can be broken down by it together."""
    rows, model, version, surface = fixture()
    first, second, _ = rows["measures"]
    shared, partial = str(uuid.uuid4()), str(uuid.uuid4())
    groups = surface["grouping"]["fact_groups"]
    # One field is bound in both groups, the other in the first group only.
    surface["grouping"]["conformed_dimensions"] = [
        {"id": identity, "name": name, "bindings": [
            {"fact_group_id": group["id"], "dimension": group["dimensions"][0]} for group in bound
        ]} for identity, name, bound in ((shared, "Shared", groups), (partial, "Partial", groups[:1]))
    ]
    response = await request_matrix(rows, model, version, surface, params=[
        ("measure_ids", str(first.id)), ("measure_ids", str(second.id)), ("dimension_ids", shared),
    ])
    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "compatible"
    assert payload["multi_measure"]["common_dimension_ids"] == [shared]
    assert set(payload["measures"][str(first.id)]["compatible_dimension_ids"]) == {
        str(rows["school_dim_id"]), shared, partial}
    assert set(payload["measures"][str(second.id)]["compatible_dimension_ids"]) == {
        str(rows["teacher_dim_id"]), shared}


async def test_field_outside_callers_surface_stays_unknown():
    rows, model, version, surface = fixture()
    surface["dimensions"] = [str(rows["school_dim_id"])]
    response = await request_matrix(rows, model, version, surface, params=[
        ("measure_ids", str(rows["measure_id"])), ("dimension_ids", str(rows["teacher_dim_id"])),
    ])
    assert response.status_code == 200
    issue = response.json()["measures"][str(rows["measure_id"])]["incompatible_dimensions"][str(rows["teacher_dim_id"])]
    assert issue["code"] == "UNKNOWN_FIELD"
    assert "Teacher" not in issue["message"]
    assert issue["compatible_dimension_names"] == ["School"]


@pytest.mark.parametrize("selected", [False, True])
async def test_composite_compatibility_uses_same_persona_and_deployment_bind_proofs(selected):
    import json
    import sqlglot
    from sqlglot import exp

    rows, model, version, surface = fixture()
    model.slug = "budget_vs_actual"
    composite_id = uuid.uuid4()
    composite = _field(composite_id, "variance", "Variance", None)
    composite.measure_type = "composite"
    composite.composite_program = {"operands": [
        {"id": "budget", "model_id": str(MODEL_ID), "measure_id": str(rows["measures"][0].id)},
        {"id": "actual", "model_id": str(MODEL_ID), "measure_id": str(rows["measures"][1].id)},
    ], "combine": {"op": "sub", "args": [
        {"ref": {"operand_id": "budget", "measure_id": str(rows["measures"][0].id)}},
        {"ref": {"operand_id": "actual", "measure_id": str(rows["measures"][1].id)}},
    ]}}
    rows["measures"].append(composite)
    surface["measures"].append(str(composite_id))
    version.snapshot_json = _snapshot_from_rows(rows)
    version.snapshot_json["fact_groups"] = [
        {"id": group["id"]} for group in surface["grouping"]["fact_groups"]
    ]
    persona = types.SimpleNamespace(id=uuid.uuid4(), includes_hidden_columns=False)
    params = [("dimension_ids", str(rows["school_dim_id"])),
              ("dimension_ids", str(rows["teacher_dim_id"]))]
    if selected:
        params.append(("measure_ids", str(composite_id)))

    def probe(request):
        payload = json.loads(request.content)
        assert payload["model_id"] == str(MODEL_ID)
        assert payload["persona_id"] == str(persona.id)
        assert payload["expected_deployed_version_id"] == str(model.deployed_version_id)
        assert payload["require_verdicts"] is True
        statements = [sqlglot.parse_one(sql, read="postgres")
                      for sql in payload["statements"]]
        assert len(statements) == 2
        verdicts = []
        for statement in statements:
            names = {column.name for column in statement.find_all(exp.Column)}
            assert composite.name in names
            assert len(names & {rows["dimensions"][0].name, rows["dimensions"][1].name}) == 1
            verdicts.append(rows["dimensions"][0].name in names)
        return {"verdicts": verdicts}

    response = await request_matrix(
        rows, model, version, surface, persona=persona, params=params, probe=probe,
    )
    assert response.status_code == 200
    entry = response.json()["measures"][str(composite_id)]
    assert entry["compatible_dimension_ids"] == [str(rows["school_dim_id"])]
    issue = entry["incompatible_dimensions"][str(rows["teacher_dim_id"])]
    assert issue["code"] == "NO_JOIN_PATH"
    assert issue["compatible_dimension_names"] == ["School"]

    # Bug-19530: a caller that only lists the fields asks for no such proof.
    listing = await request_matrix(rows, model, version, surface, persona=persona,
                                   params=[("field_surface_only", "true")])
    assert listing.json()["field_surface"] == surface


async def test_shared_measure_consumes_both_proved_group_surfaces():
    rows, model, version, surface = fixture()
    response = await request_matrix(rows, model, version, surface)
    assert response.status_code == 200
    shared = response.json()["measures"][str(rows["measures"][2].id)]
    assert set(shared["compatible_dimension_ids"]) == {str(rows["school_dim_id"]), str(rows["teacher_dim_id"])}
    assert shared["incompatible_dimensions"] == {}


@pytest.mark.parametrize("grouping", [None, {}, {"mode": "multiple", "fact_groups": "invalid"}])
async def test_missing_group_verdict_fails_closed(grouping):
    rows, model, version, surface = fixture()
    surface["grouping"] = grouping
    response = await request_matrix(rows, model, version, surface)
    assert response.status_code == 503
    assert response.json() == {"detail": "Governed group surface unavailable"}


@pytest.mark.parametrize("selected_group", [False, True])
async def test_a_dimension_reached_through_a_group_alias_is_compatible(selected_group):
    """Bug-11084: router-proved alias pairs work with or without a group choice."""
    rows, model, version, surface = fixture()
    fact, teacher_table = rows["tables"][0], rows["tables"][2]
    for index, column in enumerate(rows["columns"]):
        column.column_name, column.data_type = f"column_{index}", "text"
    for table in rows["tables"]:
        table.model_id, table.source_id, table.physical_name, table.alias_of_table_id = MODEL_ID, PROJECT_ID, f"t_{table.id}", None
    alias = types.SimpleNamespace(**{**vars(teacher_table), "id": uuid.uuid4(), "alias": "group_teachers",
                                     "alias_of_table_id": teacher_table.id})
    rows["tables"].append(alias)
    rows["columns"].extend(
        types.SimpleNamespace(**{**vars(column), "id": uuid.uuid4(), "model_table_id": alias.id,
                                 "alias_of_column_id": column.id})
        for column in list(rows["columns"]) if column.model_table_id == teacher_table.id)
    # The fact is joined to the alias only; the dimension keeps its canonical column.
    next(j for j in rows["joins"] if j.right_table_id == teacher_table.id).right_table_id = alias.id
    group = surface["grouping"]["fact_groups"][0]
    group["dimensions"].append({"id": str(rows["teacher_dim_id"]), "name": "teacher"})
    version.snapshot_json = _snapshot_from_rows(rows)
    version.snapshot_json["fact_groups"] = [
        {"id": group["id"], "table_bindings": [{"model_table_id": str(t.id)} for t in (fact, rows["tables"][1], alias)]},
        {"id": surface["grouping"]["fact_groups"][1]["id"], "table_bindings": []},
    ]
    if selected_group:
        surface["fact_group_id"] = group["id"]
    response = await request_matrix(rows, model, version, surface, params=[
        *([("fact_group_id", group["id"])] if selected_group else []),
        ("measure_ids", str(rows["measure_id"])),
        ("dimension_ids", str(rows["teacher_dim_id"])),
    ])
    assert response.status_code == 200
    entry = response.json()["measures"][str(rows["measure_id"])]
    assert str(rows["teacher_dim_id"]) in entry["compatible_dimension_ids"]
    assert not entry["incompatible_dimensions"]


@pytest.mark.parametrize("contextual", [False, True])
async def test_bug11516_contextual_measure_pairs_only_with_its_proved_dimensions(contextual):
    """A measure proved only next to one dimension is not offered with the rest of its group."""
    rows, model, version, surface = fixture()
    group = surface["grouping"]["fact_groups"][1]
    other = rows["measures"][1]
    group["dimensions"].append({"id": str(rows["school_dim_id"]), "name": "school"})
    if contextual:
        group["contextual_measure_dimensions"] = {str(other.id): [str(rows["teacher_dim_id"])]}
    response = await request_matrix(rows, model, version, surface, params=[
        ("measure_ids", str(other.id)),
        ("dimension_ids", str(rows["school_dim_id"])), ("dimension_ids", str(rows["teacher_dim_id"])),
    ])
    assert response.status_code == 200
    entry = response.json()["measures"][str(other.id)]
    if contextual:
        assert entry["compatible_dimension_ids"] == [str(rows["teacher_dim_id"])]
        assert entry["incompatible_dimensions"][str(rows["school_dim_id"])]["code"] == "NO_JOIN_PATH"
    else:
        assert set(entry["compatible_dimension_ids"]) == {str(rows["school_dim_id"]), str(rows["teacher_dim_id"])}


@pytest.mark.parametrize("malformed", [
    ["not", "a", "map"], [], "", 0, None, False,
    # Bug-11633: a falsy value is malformed too, never "no restriction".
    {str(uuid.uuid4()): str(uuid.uuid4())}, {str(uuid.uuid4()): None},
])
async def test_malformed_contextual_co_use_fails_closed(malformed):
    rows, model, version, surface = fixture()
    surface["grouping"]["fact_groups"][0]["contextual_measure_dimensions"] = malformed
    response = await request_matrix(rows, model, version, surface)
    assert response.status_code == 503
    assert response.json() == {"detail": "Governed group surface unavailable"}


@pytest.mark.parametrize("active", [False, True])
async def test_active_measure_filter_enters_grouped_binding_proof(active):
    import json
    import sqlglot
    from sqlglot import exp

    rows, model, version, surface = fixture()
    model.slug = "payments"
    shared = rows["measures"][2]
    filter_measure = rows["measures"][0]
    region = rows["dimensions"][0]
    for group in surface["grouping"]["fact_groups"]:
        group["contextual_measure_dimensions"] = {str(shared.id): [str(region.id)]}

    params = [
        ("measure_ids", str(shared.id)),
        ("dimension_ids", str(region.id)),
        ("context_dimension_ids", str(region.id)),
    ]
    if active:
        params.append(("measure_filters", json.dumps({
            "measureId": str(filter_measure.id), "operator": "gt", "values": ["0"],
            "effectiveAggregation": filter_measure.default_agg or "sum",
        })))

    def probe(request):
        payload = json.loads(request.content)
        tree = sqlglot.parse_one(payload["statements"][0], read="postgres")
        selected_names = {column.name for column in tree.find_all(exp.Column)}
        assert {shared.name, region.name} <= selected_names
        if active:
            assert filter_measure.name in selected_names
            assert tree.args.get("having") is None
            assert payload["measure_filters"] == [{
                "measure_id": str(filter_measure.id), "operator": "gt", "values": ["0"],
                "effective_aggregation": filter_measure.default_agg or "sum",
            }]
            return {"verdicts": [True] * len(payload["statements"])}
        assert tree.args.get("having") is None
        return {"verdicts": [False]}

    response = await request_matrix(rows, model, version, surface, params=params, probe=probe)
    assert response.status_code == 200
    entry = response.json()["measures"][str(shared.id)]
    if active:
        assert str(region.id) in entry["compatible_dimension_ids"]
    else:
        assert entry["incompatible_dimensions"][str(region.id)]["code"] == "NO_JOIN_PATH"


async def test_filter_only_measure_without_contextual_map_proves_values_plus_having():
    import json
    import sqlglot
    from sqlglot import exp

    rows, model, version, surface = fixture()
    model.slug = "two_facts"
    value_measure = rows["measures"][0]
    filter_measure = rows["measures"][1]
    dimension = rows["dimensions"][0]
    assert all("contextual_measure_dimensions" not in group for group in surface["grouping"]["fact_groups"])
    params = [
        ("measure_ids", str(value_measure.id)),
        ("context_dimension_ids", str(dimension.id)),
        ("measure_filters", json.dumps({
            "measureId": str(filter_measure.id), "operator": "gt", "values": ["0"],
            "effectiveAggregation": filter_measure.default_agg or "sum",
        })),
    ]

    def denied_probe(request):
        payload = json.loads(request.content)
        trees = [sqlglot.parse_one(sql, read="postgres") for sql in payload["statements"]]
        query_tree = trees[0]
        columns = {column.name for column in query_tree.find_all(exp.Column)}
        assert {value_measure.name, filter_measure.name, dimension.name} <= columns
        assert query_tree.args.get("having") is None
        assert payload["measure_filters"][0]["measure_id"] == str(filter_measure.id)
        assert payload["measure_filters"][0]["values"] == ["0"]
        return {"verdicts": [False] * len(trees)}

    denied = await request_matrix(
        rows, model, version, surface, params=params, probe=denied_probe,
    )
    assert denied.status_code == 200
    denied_payload = denied.json()
    assert denied_payload["status"] == "incompatible"
    assert denied_payload["query_combination_compatible"] is False
    assert denied_payload["filter_measure_ids"] == [str(filter_measure.id)]
    assert str(filter_measure.id) in denied_payload["measures"]

    restored = await request_matrix(
        rows, model, version, surface,
        params=[("measure_ids", str(value_measure.id)), ("context_dimension_ids", str(dimension.id))],
    )
    assert restored.status_code == 200
    assert restored.json()["query_combination_compatible"] is None
    assert restored.json()["filter_measure_ids"] == []
    assert str(filter_measure.id) not in restored.json()["measures"]


@pytest.mark.parametrize("companion", ["dimension", "measure", "filter"])
@pytest.mark.parametrize("binds", [True, False])
async def test_complete_report_context_controls_prospective_dimensions(companion, binds):
    """Bug-11856: isolated pair limits remain, full selections use Explain."""
    import json
    import sqlglot
    from sqlglot import exp

    rows, model, version, surface = fixture()
    model.slug = "schools"
    measure = rows["measures"][2]
    school, teacher = rows["dimensions"]
    for group in surface["grouping"]["fact_groups"]:
        group["contextual_measure_dimensions"] = {str(measure.id): [str(school.id)]}
    params = [("measure_ids", str(measure.id)), ("dimension_ids", str(teacher.id))]
    if companion == "measure":
        params.append(("measure_ids", str(rows["measures"][0].id)))
    else:
        params.append(("context_dimension_ids" if companion == "dimension" else "filter_dimension_ids", str(school.id)))
    def probe(request):
        payload = json.loads(request.content)
        assert payload["model_id"] == str(MODEL_ID)
        assert payload["require_verdicts"] is True
        assert request.headers["authorization"] == "Bearer test-token"
        assert len(payload["statements"]) == 1
        tree = sqlglot.parse_one(payload["statements"][0], read="postgres")
        names = {column.name for column in tree.find_all(exp.Column)}
        assert {teacher.name, measure.name} <= names
        assert (rows["measures"][0].name if companion == "measure" else school.name) in names
        if companion == "filter":
            assert school.name in {c.name for c in tree.args["where"].find_all(exp.Column)}
            assert school.name not in {c.name for c in tree.args["group"].find_all(exp.Column)}
        return {"verdicts": [binds]}
    response = await request_matrix(rows, model, version, surface, params=params, probe=probe)
    assert response.status_code == 200
    entry = response.json()["measures"][str(measure.id)]
    if binds:
        assert str(teacher.id) in entry["compatible_dimension_ids"]
        assert str(teacher.id) not in entry["incompatible_dimensions"]
    else:
        assert str(teacher.id) not in entry["compatible_dimension_ids"]
        assert entry["incompatible_dimensions"][str(teacher.id)]["code"] == "NO_JOIN_PATH"


@pytest.mark.parametrize(("operator", "values", "expected"), [
    ("contains", ["50%_\\"], "like"),
    ("notContains", ["50%_\\"], "not_like"),
    ("inDateRange", ["2026-01-01", "2026-01-31"], "between"),
    ("set", ["10", "20"], "in"),
])
async def test_contextual_measure_filter_aliases_match_governed_predicate_semantics(
    operator, values, expected,
):
    import json
    import sqlglot

    rows, model, version, surface = fixture()
    model.slug = "payments"
    measure = rows["measures"][2]
    region = rows["dimensions"][0]
    surface["grouping"]["fact_groups"][0]["contextual_measure_dimensions"] = {
        str(measure.id): [str(region.id)],
    }
    params = [
        ("measure_ids", str(measure.id)),
        ("dimension_ids", str(region.id)),
        ("context_dimension_ids", str(region.id)),
        ("measure_filters", json.dumps({
            "measureId": str(measure.id), "operator": operator, "values": values,
            "effectiveAggregation": measure.default_agg or "sum",
        })),
    ]

    def probe(request):
        payload = json.loads(request.content)
        assert payload["measure_filters"] == [{
            "measure_id": str(measure.id), "operator": operator, "values": values,
            "effective_aggregation": measure.default_agg or "sum",
        }]
        # Alias normalization and literal validation belong to execution's
        # canonical filter contract; the preflight must carry the input intact.
        assert all(sqlglot.parse_one(sql).args.get("having") is None
                   for sql in payload["statements"])
        return {"verdicts": [True] * len(payload["statements"])}

    response = await request_matrix(rows, model, version, surface, params=params, probe=probe)
    assert response.status_code == 200
    assert response.json()["query_combination_compatible"] is True


@pytest.mark.parametrize("redeploy_change", ["removed_dimension", "fact_group_membership"])
async def test_redeploy_between_field_surface_and_contextual_explain_returns_409(
    redeploy_change,
):
    import json

    rows, model, version, surface = fixture()
    model.slug = "payments"
    measure = rows["measures"][2]
    region = rows["dimensions"][0]
    original_version = model.deployed_version_id
    surface["grouping"]["fact_groups"][0]["contextual_measure_dimensions"] = {
        str(measure.id): [str(region.id)],
    }
    params = [
        ("measure_ids", str(measure.id)),
        ("dimension_ids", str(region.id)),
        ("context_dimension_ids", str(region.id)),
    ]

    def redeployed_probe(request):
        payload = json.loads(request.content)
        assert payload["expected_deployed_version_id"] == str(original_version)
        assert len(payload["statements"]) == 1
        # The field-surface read came from the prior version; model the newly
        # deployed state that invalidates that old candidate/verdict pair.
        model.deployed_version_id = uuid.uuid4()
        if redeploy_change == "removed_dimension":
            surface["dimensions"].remove(str(region.id))
        else:
            surface["grouping"]["fact_groups"][0]["dimensions"] = []
        return {"detail": "Deployed model changed; reload its field surface"}

    response = await request_matrix(
        rows, model, version, surface, params=params,
        probe=redeployed_probe, probe_status=409,
    )
    assert response.status_code == 409
    assert response.json()["detail"] == "Deployed model changed; reload its field surface"


async def test_unavailable_complete_context_verdict_is_not_incompatibility():
    rows, model, version, surface = fixture()
    model.slug = "schools"
    measure = rows["measures"][2]
    surface["grouping"]["fact_groups"][0]["contextual_measure_dimensions"] = {str(measure.id): []}
    response = await request_matrix(rows, model, version, surface, params=[
        ("measure_ids", str(measure.id)), ("context_dimension_ids", str(rows["school_dim_id"])),
    ], probe=lambda request: {}, probe_status=503)
    assert response.status_code == 503
    assert response.json() == {"detail": "Governed compatibility unavailable"}


@pytest.mark.parametrize("schema_version, expected_status", [(14, 200), (17, 409)])
async def test_grouped_compatibility_handles_unlinked_alias_by_snapshot_contract(
    schema_version, expected_status,
):
    rows, model, version, surface = fixture()
    snapshot = version.snapshot_json
    snapshot["schema_version"] = schema_version
    for index, column in enumerate(snapshot["columns"]):
        column.setdefault("column_name", f"column_{index}")
        column.setdefault("data_type", "text")
    canonical = snapshot["tables"][1]
    canonical.update(
        model_id=MODEL_ID, source_id=uuid.uuid4(),
        physical_name="school", alias_of_table_id=None,
    )
    canonical_column = next(
        column for column in snapshot["columns"]
        if column["model_table_id"] == canonical["id"]
    )
    canonical_column.update(column_name="school_name", data_type="text")
    alias_id = uuid.uuid4()
    snapshot["tables"].append({
        **canonical, "id": alias_id, "alias_of_table_id": canonical["id"],
    })
    snapshot["columns"].append({
        **canonical_column, "id": uuid.uuid4(), "model_table_id": alias_id,
        "alias_of_column_id": None,
    })
    group_id = surface["grouping"]["fact_groups"][0]["id"]
    snapshot["fact_groups"][0]["table_bindings"] = [
        {"model_table_id": str(rows["tables"][0].id)},
        {"model_table_id": str(alias_id)},
    ]

    response = await request_matrix(
        rows, model, version, surface, params=[("fact_group_id", group_id)],
    )
    assert response.status_code == expected_status, response.json()
    if expected_status == 409:
        assert "invalid table alias" in response.json()["detail"]
