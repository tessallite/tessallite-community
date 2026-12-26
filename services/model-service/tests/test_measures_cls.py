"""Bug-6141 — CLS restricted-column hiding must hold on the MEASURES surface.

The dimensions list/get already fail-closed on CLS-restricted columns; measures
did not — the list/get echoed a restricted ``source_column_name`` and the
redundant-partner hint's ``partner_column_name`` to a restricted persona. These
tests lock the mirrored fix in ``api/measures.py``.
"""
from __future__ import annotations

import types
import uuid
from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

import pytest

from src.api.measures import _build_response
from src.auth.middleware import CurrentUser, get_current_user
from src.main import app

from .conftest import (
    TEST_MODEL_ID,
    TEST_PROJECT_ID,
    TEST_TENANT,
    async_gen_from,
    bound_catalogue,
    make_mock_db,
)

pytestmark = pytest.mark.unit

PREFIX = f"/api/v1/projects/{TEST_PROJECT_ID}/models/{TEST_MODEL_ID}/measures"

NOW = datetime.now(timezone.utc)


def _measure(*, source_column_id, name="Amount"):
    return types.SimpleNamespace(
        id=uuid.uuid4(),
        model_id=TEST_MODEL_ID,
        name=name,
        display_name=name,
        description=None,
        display_folder=None,
        source_column_id=source_column_id,
        user_defined_attribute_id=None,
        measure_type="standard",
        expression=None,
        calc_agg_mode=None,
        data_type="numeric",
        default_agg="sum",
        format=None,
        variant_kind=None,
        variant_of_measure_id=None,
        variant_n=None,
        is_additive=True,
        semi_additive_behavior=None,
        semi_additive_account_column_id=None,
        calendar_model_table_id=None,
        hierarchy_id=None,
        date_dimension_column_id=None,
        is_invalid=False,
        invalid_reason=None,
        cross_model_source_model_id=None,
        cross_model_source_measure_id=None,
        created_at=NOW,
        updated_at=NOW,
    )


def _col(col_id, name):
    return types.SimpleNamespace(
        id=col_id, column_name=name, display_name=name.replace("_", " ").title(),
        data_type="numeric", model_table_id=uuid.uuid4(), is_hidden=False,
    )


# ---------------------------------------------------------------------------
# _build_response — redundant-partner hint must not leak a restricted column
# ---------------------------------------------------------------------------


def _partner_inputs():
    src_col_id = uuid.uuid4()
    partner_col_id = uuid.uuid4()
    source_col = _col(src_col_id, "visible_amount")
    measure = _measure(source_column_id=src_col_id)
    hint = types.SimpleNamespace(
        partner_column_id=partner_col_id,
        partner_column_name="SECRET_SALARY",
        partner_table_name="fact", partner_physical_table="fact",
        join_type="inner", reason="Equivalent to fact.SECRET_SALARY",
    )
    partners = {src_col_id: hint}

    db = AsyncMock()

    db.scalar = AsyncMock(return_value=source_col)
    return db, measure, partners, partner_col_id


@pytest.mark.asyncio
async def test_measure_partner_hint_suppressed_when_restricted():
    db, measure, partners, partner_col_id = _partner_inputs()
    resp = await _build_response(
        db, measure, partners, glossary_texts={},
        restricted_cols={partner_col_id},
    )
    assert resp.redundant_partner is None


@pytest.mark.asyncio
async def test_measure_partner_hint_present_when_partner_clear():
    db, measure, partners, _partner_col_id = _partner_inputs()
    resp = await _build_response(
        db, measure, partners, glossary_texts={}, restricted_cols=set(),
    )
    assert resp.redundant_partner is not None
    assert resp.redundant_partner.partner_column_name == "SECRET_SALARY"


# ---------------------------------------------------------------------------
# Route reproduce — list_measures must not leak a restricted column name
# ---------------------------------------------------------------------------


@pytest.fixture
def as_viewer(monkeypatch):
    monkeypatch.setattr("src.api._field_surface.caller_has_role", AsyncMock(return_value=False))
    user = CurrentUser(
        user_id="v@example.com", tenant_id=TEST_TENANT,
        email="v@example.com", role="viewer",
    )
    app.dependency_overrides[get_current_user] = lambda: user
    yield user
    app.dependency_overrides.pop(get_current_user, None)


@pytest.mark.asyncio
async def test_list_measures_hides_restricted_column_measure(client, as_viewer):
    """Lane 15.3 replaces local CLS closure with the router's bound IDs.

    A restricted measure absent from that verdict cannot disclose its name or
    source column through the model-service list.
    """
    restricted_col = uuid.uuid4()
    visible_col = uuid.uuid4()
    restricted_measure = _measure(source_column_id=restricted_col, name="Salary")
    visible_measure = _measure(source_column_id=visible_col, name="Amount")

    persona = types.SimpleNamespace(
        id=uuid.uuid4(), included_measure_ids=[], included_dimension_ids=[],
    )

    db = make_mock_db()
    with (
        patch("src.api.measures.get_tenant_db", async_gen_from(db)),
        patch("src.api.measures.ensure_model_in_project", new=AsyncMock()),
        bound_catalogue(
            "measures", [vars(restricted_measure), vars(visible_measure)], [visible_measure.id],
            other_rows={"columns": [vars(_col(visible_col, "amount_col")), vars(_col(restricted_col, "salary_col"))]},
            persona_id=persona.id,
        ),
    ):
        resp = await client.get(PREFIX)

    assert resp.status_code == 200, resp.text
    body = resp.json()
    names = {m["name"] for m in body}
    assert "Salary" not in names  # restricted measure hidden
    assert "Amount" in names
    # The restricted column name must not appear anywhere in the payload.
    assert all(m["source_column_name"] != "salary_col" for m in body)


@pytest.mark.asyncio
async def test_get_measure_404_for_restricted_column(client, as_viewer):
    """The single measure GET must fail-closed (404) when the measure is backed
    by a restricted column — it would otherwise echo source_column_name."""
    restricted_col = uuid.uuid4()
    measure = _measure(source_column_id=restricted_col, name="Salary")
    persona = types.SimpleNamespace(
        id=uuid.uuid4(), included_measure_ids=[], included_dimension_ids=[],
    )
    db = make_mock_db()
    with (
        patch("src.api.measures.get_tenant_db", async_gen_from(db)),
        patch("src.api.measures.ensure_model_in_project", new=AsyncMock()),
        bound_catalogue("measures", [vars(measure)], [], persona_id=persona.id),
    ):
        resp = await client.get(f"{PREFIX}/{measure.id}")

    assert resp.status_code == 404, resp.text


@pytest.mark.asyncio
async def test_enriched_drill_through_omits_restricted_column(client, as_viewer):
    """Bug-14194 and Bug-14548. Both reads follow the bound projection."""
    measure, visible_col, restricted_col = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    first, visible_dim, restricted_dim = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    row = {"id": str(measure), "measure_type": "standard"}
    snapshot = {
        "drill_through_sets": [{
            "id": str(uuid.uuid4()), "measure_id": str(measure),
            "detail_columns": [str(restricted_col), str(visible_col)],
        }],
        "columns": [
            {"id": str(visible_col), "column_name": "amount_col"},
            {"id": str(restricted_col), "column_name": "salary_col"},
        ],
        "dimensions": [
            {"id": str(first), "source_column_id": str(visible_col), "name": "Internal amount alias"},
            {"id": str(visible_dim), "source_column_id": str(visible_col), "name": "Public amount"},
            {"id": str(restricted_dim), "source_column_id": str(restricted_col), "name": "Salary"},
        ],
    }
    with (
        patch("src.api.measures.get_tenant_db", async_gen_from(make_mock_db())),
        patch("src.api.measures.ensure_model_in_project", new=AsyncMock()),
        bound_catalogue(
            "measures", [row], [measure], other_rows=snapshot,
            persona_id=uuid.uuid4(), visible_columns=[visible_col],
        ) as bound,
    ):
        bound.return_value["dimensions"] = [str(visible_dim)]
        plain = await client.get(f"{PREFIX}/{measure}/drill-through-set")
        enriched = await client.get(f"{PREFIX}/{measure}/drill-through-set/enriched")

    assert plain.status_code == enriched.status_code == 200
    assert plain.json()["detail_columns"] == [str(visible_col)]
    assert [(col["id"], col["name"]) for col in enriched.json()["detail_columns"]] == [
        (str(visible_col), "Public amount"),
    ]

@pytest.mark.asyncio
@pytest.mark.parametrize("suffix", [
    "/available-variants", "/drill-through-set", "/drill-through-set/enriched",
    pytest.param(f"/drill-through-set/join-paths?source_table_id={uuid.uuid4()}", id="join-paths"),
])
async def test_measure_subroutes_return_404_for_an_unbound_measure(client, as_viewer, suffix):
    measure = uuid.uuid4()
    with (
        patch("src.api.measures.get_tenant_db", async_gen_from(make_mock_db())),
        patch("src.api.measures.ensure_model_in_project", new=AsyncMock()),
        bound_catalogue(
            "measures", [{"id": str(measure), "name": "Salary"}], [], persona_id=uuid.uuid4(),
        ),
    ):
        response = await client.get(f"{PREFIX}/{measure}{suffix}")
    assert (response.status_code, response.json()) == (404, {"detail": "Measure not found"})


@pytest.mark.asyncio
async def test_available_variants_links_only_admitted_variant_ids(client, as_viewer):
    base_id, visible_id, excluded_id = (str(uuid.uuid4()) for _ in range(3))
    rows = [
        {"id": base_id, "name": "Amount", "default_agg": "sum"},
        {"id": visible_id, "variant_of_measure_id": base_id, "variant_kind": "ytd"},
        {"id": excluded_id, "variant_of_measure_id": base_id, "variant_kind": "mtd"},
    ]
    with (
        patch("src.api.measures.get_tenant_db", async_gen_from(make_mock_db())),
        patch("src.api.measures.ensure_model_in_project", new=AsyncMock()),
        bound_catalogue("measures", rows, [base_id, visible_id], persona_id=uuid.uuid4()),
    ):
        response = await client.get(f"{PREFIX}/{base_id}/available-variants")
    assert response.status_code == 200, response.text
    links = {item["kind"]: item["existing_measure_id"] for item in response.json()["variants"]}
    assert links["ytd"] == str(visible_id)
    assert links["mtd"] is None
    assert str(excluded_id) not in response.text


def _calc_measure(*, name, expression, source_column_id=None):
    """Build a calculated measure SimpleNamespace with an expression."""
    return types.SimpleNamespace(
        id=uuid.uuid4(),
        model_id=TEST_MODEL_ID,
        name=name,
        display_name=name,
        description=None,
        display_folder=None,
        source_column_id=source_column_id,
        user_defined_attribute_id=None,
        measure_type="calculated",
        expression=expression,
        calc_agg_mode=None,
        data_type="numeric",
        default_agg="sum",
        format=None,
        variant_kind=None,
        variant_of_measure_id=None,
        variant_n=None,
        is_additive=True,
        semi_additive_behavior=None,
        semi_additive_account_column_id=None,
        calendar_model_table_id=None,
        hierarchy_id=None,
        date_dimension_column_id=None,
        is_invalid=False,
        invalid_reason=None,
        cross_model_source_model_id=None,
        cross_model_source_measure_id=None,
        created_at=NOW,
        updated_at=NOW,
    )


class TestMeasureCLSHiding:
    """The measures listing for a persona is the router's bound surface."""

    @pytest.mark.asyncio
    async def test_list_measures_hides_transitive_chain(self, client, as_viewer):
        """Lane 15.3 takes the router's transitive CLS verdict as authority.

        The local closure this test pinned was deliberately removed; only the
        bound unrelated measure ID can appear in the list.
        """
        restricted_col = uuid.uuid4()
        visible_col = uuid.uuid4()
        a = _measure(source_column_id=restricted_col, name="A_Hidden")
        b = _calc_measure(name="B_DerivedFromA", expression='measure("A_Hidden") + 1')
        c = _calc_measure(
            name="C_DerivedFromB", expression='measure("B_DerivedFromA") * 2',
        )
        visible = _measure(source_column_id=visible_col, name="Visible")

        persona = types.SimpleNamespace(
            id=uuid.uuid4(), included_measure_ids=[],
            included_dimension_ids=[],
        )

        all_measures = [a, b, c, visible]

        db = make_mock_db()
        with (
            patch("src.api.measures.get_tenant_db", async_gen_from(db)),
            patch("src.api.measures.ensure_model_in_project", new=AsyncMock()),
            bound_catalogue("measures", [vars(row) for row in all_measures], [visible.id], persona_id=persona.id),
        ):
            resp = await client.get(PREFIX)

        assert resp.status_code == 200, resp.text
        body = resp.json()
        names = {m["name"] for m in body}
        # A is directly restricted, B references A, C references B — all hidden.
        assert "A_Hidden" not in names
        assert "B_DerivedFromA" not in names
        assert "C_DerivedFromB" not in names
        # Unrelated measure stays visible.
        assert "Visible" in names


@pytest.mark.asyncio
async def test_published_calculated_variants_respect_private_input_statistics(client, as_viewer):
    base, helper, table, column, day, group = (str(uuid.uuid4()) for _ in range(6))
    rows = [
        {"id": base, "name": "Index", "measure_type": "calculated", "default_agg": "sum",
         "expression": 'measure("PrivateCustomers") * 1', "date_dimension_column_id": day,
         "calc_agg_mode": "expression_as_written"},
        {"id": helper, "name": "PrivateCustomers", "default_agg": "count_distinct",
         "source_column_id": column, "date_dimension_column_id": day},
    ]
    model = {
        "tables": [{"id": table}], "columns": [{"id": column, "model_table_id": table}],
        "fact_groups": [{"id": group, "table_bindings": [{"model_table_id": table}]}],
    }
    with (
        patch("src.api.measures.get_tenant_db", async_gen_from(make_mock_db())),
        patch("src.api.measures.ensure_model_in_project", new=AsyncMock()),
        bound_catalogue("measures", rows, [base], other_rows=model, persona_id=uuid.uuid4()),
    ):
        response = await client.get(f"{PREFIX}/{base}/available-variants")
    assert response.status_code == 200, response.text
    options = {item["kind"]: item for item in response.json()["variants"]}
    assert options["lag"]["eligible"]
    assert not options["trailing_n"]["eligible"]
    assert "distinct count" in options["trailing_n"]["reason"]
    assert helper not in response.text and "PrivateCustomers" not in response.text
