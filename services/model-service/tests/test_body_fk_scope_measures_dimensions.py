"""Body-supplied foreign keys on the measures / dimensions surfaces must be
proven to belong to the PATH project + model before they are persisted.

The defect class: ``require_role`` (``src/auth/rbac.py``) reads ``project_id``
from the URL PATH and checks the caller's binding for it. It never looks at the
request BODY. A modeller bound to project A could therefore name project B's
``model_tables.id`` / ``model_columns.id`` / ``measures.id`` in the body and
bind their own entity to it — and, through ``resolve_column``, could make the
server CREATE a ``ModelColumn`` inside a foreign project's table.

Three properties are asserted for every guarded site, because each one catches
a different regression:

* DENIAL, by REASON not merely by status. A bare "assert 422" passes for the
  wrong reason whenever the pre-fix handler already rejected the payload for
  something unrelated, so every denial case pins ``detail["error_code"]`` and
  ``detail["field"]``.
* POSITIVE. A guard that denies everything is also a defect (that is what
  Bug-8864 was), and only a positive case can see it.
* NO EXISTENCE ORACLE. An id that does not exist anywhere and an id that
  exists in another project must be indistinguishable — same status, same
  error_code, same message shape. This is Bug-7253's lesson: ``glossary.py``
  had to be patched separately because its two branches answered differently
  and thereby confirmed which foreign UUIDs were real.

Near misses are included deliberately: a sibling row in the SAME project is
tested alongside a row in a foreign project, because a guard that checks only
the project (and not the model) passes the far case and fails the near one.

The session double (``tests/scope_fake_db.ScopedFakeDB``) really evaluates the
ownership predicate from the values the route bound into the statement, and
REFUSES any ownership SELECT that arrives without both a model and a project
predicate — so neutering ``scoped_select`` turns these red rather than quietly
widening them.
"""
from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException

from shared.db.models import ModelColumn
from shared.schemas.pydantic_models import DimensionCreate, DimensionUpdate
from src.api import dimensions
from src.api._column_helpers import resolve_column
from .conftest import TEST_MODEL_ID, TEST_PROJECT_ID, async_gen_from
from .scope_fake_db import ScopedFakeDB

pytestmark = pytest.mark.unit

MEASURES = f"/api/v1/projects/{TEST_PROJECT_ID}/models/{TEST_MODEL_ID}/measures"
DIMENSIONS = f"/api/v1/projects/{TEST_PROJECT_ID}/models/{TEST_MODEL_ID}/dimensions"


def _db() -> ScopedFakeDB:
    """A store holding three worlds: the caller's model, a SIBLING model in the
    same project (the near miss), and a model in a FOREIGN project."""
    db = ScopedFakeDB(project_id=TEST_PROJECT_ID, model_id=TEST_MODEL_ID)
    db.sibling_model_id = uuid.uuid4()
    db.register_model(db.sibling_model_id, TEST_PROJECT_ID)
    db.foreign_project_id = uuid.uuid4()
    db.foreign_model_id = uuid.uuid4()
    db.register_model(db.foreign_model_id, db.foreign_project_id)

    db.own_table = db.add_table(model_id=TEST_MODEL_ID, alias="own")
    db.sibling_table = db.add_table(model_id=db.sibling_model_id, alias="sib")
    db.foreign_table = db.add_table(model_id=db.foreign_model_id, alias="fgn")
    db.own_column = db.add_column(table_id=db.own_table.id, column_name="amount")
    db.own_date_column = db.add_column(
        table_id=db.own_table.id, column_name="order_date", data_type="date",
    )
    db.foreign_column = db.add_column(
        table_id=db.foreign_table.id, column_name="secret",
    )
    return db


def _patch(module: str, db):
    return patch(f"src.api.{module}.get_tenant_db", async_gen_from(db))


def _detail(response) -> dict:
    body = response.json()["detail"]
    assert isinstance(body, dict), body
    return body


def _shape(detail: dict, echoed_id) -> dict:
    """The parts of a rejection that must NOT vary between an unknown id and a
    foreign one. The echo of the caller's own id is removed — echoing back what
    the client sent discloses nothing; a differing status/code/message would."""
    return {
        "error_code": detail["error_code"],
        "field": detail["field"],
        "message": detail["message"].replace(str(echoed_id), "<ID>"),
    }


# ===========================================================================
# The shared engine: resolve_column
# ===========================================================================


@pytest.mark.asyncio
async def test_resolve_column_refuses_to_create_a_column_in_a_foreign_table():
    """The engine defect, isolated. ``resolve_column`` CREATES a ModelColumn in
    whatever table it is handed; without the model context that is a write into
    another project's table, reachable from five call sites."""
    db = _db()

    with pytest.raises(Exception) as exc:
        await resolve_column(
            db, db.foreign_table.id, "smuggled",
            model_id=TEST_MODEL_ID, project_id=TEST_PROJECT_ID,
        )
    assert exc.value.status_code == 422
    assert exc.value.detail["error_code"] == "TABLE_NOT_IN_MODEL"
    # The point of the guard: nothing was fabricated in the foreign table.
    assert db.added == []


@pytest.mark.asyncio
async def test_resolve_column_refuses_a_sibling_model_in_the_same_project():
    """The near miss. A guard that proved only "same project" would accept
    this, and a modeller could still bind across models."""
    db = _db()

    with pytest.raises(Exception) as exc:
        await resolve_column(
            db, db.sibling_table.id, "smuggled",
            model_id=TEST_MODEL_ID, project_id=TEST_PROJECT_ID,
        )
    assert exc.value.status_code == 422
    assert exc.value.detail["error_code"] == "TABLE_NOT_IN_MODEL"
    assert db.added == []


@pytest.mark.asyncio
async def test_resolve_column_resolves_inside_the_model():
    db = _db()

    existing = await resolve_column(
        db, db.own_table.id, "amount",
        model_id=TEST_MODEL_ID, project_id=TEST_PROJECT_ID,
    )
    assert existing.id == db.own_column.id


@pytest.mark.asyncio
async def test_resolve_column_hides_whether_a_foreign_table_id_exists():
    """No existence oracle: an unknown table id and a real table in another
    project must be refused identically."""
    db = _db()
    unknown_id = uuid.uuid4()

    details = []
    for candidate in (db.foreign_table.id, unknown_id):
        with pytest.raises(Exception) as exc:
            await resolve_column(
                db, candidate, "probe",
                model_id=TEST_MODEL_ID, project_id=TEST_PROJECT_ID,
            )
        assert exc.value.status_code == 422
        details.append(dict(exc.value.detail))

    assert _shape(details[0], db.foreign_table.id) == _shape(
        details[1], unknown_id
    )


@pytest.mark.asyncio
async def test_resolve_column_cannot_be_called_without_the_model_context():
    """The signature is the guard. A caller that forgets the scope must fail
    loudly at call time rather than fall through to an unscoped write."""
    db = _db()
    with pytest.raises(TypeError):
        await resolve_column(db, db.own_table.id, "amount")


# ===========================================================================
# POST /measures
# ===========================================================================


def _measure_body(**over) -> dict:
    body = {
        "name": "revenue",
        "source_table_id": None,
        "source_column_name": "amount",
        "data_type": "numeric",
        "default_agg": "sum",
    }
    body.update(over)
    return body


@pytest.mark.asyncio
@pytest.mark.parametrize("which", ["foreign_table", "sibling_table"])
async def test_create_measure_rejects_a_source_table_outside_the_model(
    client, which,
):
    db = _db()
    body = _measure_body(source_table_id=str(getattr(db, which).id))
    with _patch("measures", db):
        resp = await client.post(MEASURES, json=body)

    assert resp.status_code == 422, resp.text
    detail = _detail(resp)
    assert detail["error_code"] == "TABLE_NOT_IN_MODEL"
    assert detail["field"] == "source_table_id"
    assert db.committed is False


@pytest.mark.asyncio
@pytest.mark.parametrize("column_name", ["amount", "new_amount"])
async def test_create_measure_uses_registered_column_without_retyping(client, column_name):
    """Bug-14186. A measure's result type cannot define a source column."""
    db = _db()
    db.own_column.data_type = "unknown"
    body = _measure_body(source_table_id=str(db.own_table.id), source_column_name=column_name)
    with _patch("measures", db):
        resp = await client.post(MEASURES, json=body)

    if column_name == "amount":
        assert resp.status_code == 201, resp.text
        assert resp.json()["source_column_id"] == str(db.own_column.id)
    else:
        assert resp.status_code == 422, resp.text
        assert _detail(resp)["error_code"] == "COLUMN_NOT_IN_TABLE"
        assert not db.committed
    assert db.own_column.data_type == "unknown"
    assert not any(isinstance(row, ModelColumn) for row in db.added)


@pytest.mark.asyncio
async def test_measure_save_refuses_a_plain_definition_without_backing(client):
    """Bug-13713. A create or source removal cannot save an unbound measure."""
    db = _db()
    measure = db.add_measure(model_id=TEST_MODEL_ID, source_column_id=db.own_column.id)
    with _patch("measures", db):
        created = await client.post(MEASURES, json={"name": "Missing source"})
        half_bound = await client.post(MEASURES, json=_measure_body())
        changed = await client.patch(f"{MEASURES}/{measure.id}", json={
            "source_table_id": None, "source_column_name": None,
        })

    assert created.status_code == changed.status_code == 422
    assert "no source mapping" in created.json()["detail"]
    assert "no source mapping" in changed.json()["detail"]
    assert half_bound.status_code == 400
    assert "must be supplied together" in half_bound.json()["detail"]
    assert not db.committed and not db.added


@pytest.mark.asyncio
@pytest.mark.parametrize("name", [None, "  ", 'Sales "net"', "x" * 256])
async def test_unusable_measure_names_are_refused_on_create_and_patch(client, name):
    """Bug-13712. A rejected name never reaches the rename or a storage constraint."""
    db = _db()
    measure = db.add_measure(model_id=TEST_MODEL_ID, source_column_id=db.own_column.id)
    with _patch("measures", db):
        created = await client.post(MEASURES, json=_measure_body(name=name, source_table_id=str(db.own_table.id)))
        changed = await client.patch(f"{MEASURES}/{measure.id}", json={"name": name})
    for response in (created, changed):
        assert response.status_code == 422, response.text
        assert response.json()["detail"][0]["loc"][-1] == "name"
    assert not db.committed and not db.added


@pytest.mark.asyncio
async def test_create_measure_rejects_a_foreign_semi_additive_account_column(
    client,
):
    # #10: ``by_account`` is no longer authorable, but the body-FK scope guard on
    # ``semi_additive_account_column_id`` fires unconditionally (measures.py
    # scopes it BEFORE any branch), so a foreign column id must still be refused
    # regardless of behaviour. Set the account column WITHOUT by_account.
    db = _db()
    body = _measure_body(
        source_table_id=str(db.own_table.id),
        semi_additive_account_column_id=str(db.foreign_column.id),
    )
    with _patch("measures", db):
        resp = await client.post(MEASURES, json=body)

    assert resp.status_code == 422, resp.text
    detail = _detail(resp)
    assert detail["error_code"] == "REF_NOT_IN_MODEL"
    assert detail["field"] == "semi_additive_account_column_id"
    assert db.committed is False


@pytest.mark.asyncio
async def test_create_measure_accepts_an_in_model_semi_additive_account_column(
    client,
):
    # An in-model account column id is accepted by the scope guard. (by_account
    # itself is no longer authorable — that is proven separately in the enum
    # gate; here we only pin the FK scope behaviour.)
    db = _db()
    body = _measure_body(
        source_table_id=str(db.own_table.id),
        semi_additive_account_column_id=str(db.own_date_column.id),
    )
    with _patch("measures", db):
        resp = await client.post(MEASURES, json=body)

    assert resp.status_code == 201, resp.text
    assert resp.json()["semi_additive_account_column_id"] == str(
        db.own_date_column.id
    )


def _eligible_default_date():
    return patch(
        "src.api.measures.validate_default_date", AsyncMock(return_value=None),
    )


@pytest.mark.asyncio
async def test_create_measure_rejects_a_foreign_date_dimension_column(client):
    db = _db()
    body = _measure_body(
        source_table_id=str(db.own_table.id),
        date_dimension_column_id=str(db.foreign_column.id),
    )
    with _patch("measures", db):
        resp = await client.post(MEASURES, json=body)

    assert resp.status_code == 422, resp.text
    detail = _detail(resp)
    assert detail["error_code"] == "REF_NOT_IN_MODEL"
    assert detail["field"] == "date_dimension_column_id"


@pytest.mark.asyncio
async def test_create_measure_accepts_an_in_model_date_dimension_column(client):
    db = _db()
    body = _measure_body(
        source_table_id=str(db.own_table.id),
        date_dimension_column_id=str(db.own_date_column.id),
    )
    # Bug-10929: after the scope guard, the chosen date must also be an
    # eligible date dimension. That rule needs real joins and types and is
    # proven in tests/integration/test_default_date_dimension_db.py; this test
    # keeps its subject, the scope guard accepting an owned column.
    with _patch("measures", db), _eligible_default_date():
        resp = await client.post(MEASURES, json=body)

    assert resp.status_code == 201, resp.text
    assert resp.json()["date_dimension_column_id"] == str(db.own_date_column.id)


@pytest.mark.asyncio
async def test_create_measure_hides_whether_a_foreign_column_id_exists(client):
    """No existence oracle on the measures surface either."""
    db = _db()
    unknown_id = uuid.uuid4()
    shapes = []
    for candidate in (db.foreign_column.id, unknown_id):
        body = _measure_body(
            source_table_id=str(db.own_table.id),
            date_dimension_column_id=str(candidate),
        )
        with _patch("measures", db):
            resp = await client.post(MEASURES, json=body)
        assert resp.status_code == 422, resp.text
        shapes.append(_shape(_detail(resp), candidate))

    assert shapes[0] == shapes[1]


@pytest.mark.asyncio
async def test_create_measure_rejects_a_cross_model_measure_from_another_model(
    client,
):
    """``cross_model_source_model_id`` is validated against the project, but the
    MEASURE it names was never checked to live in that model."""
    db = _db()
    stray = db.add_measure(model_id=db.foreign_model_id, name="foreign_total")
    body = {
        "name": "revenue",
        "cross_model_source_model_id": str(db.sibling_model_id),
        "cross_model_source_measure_id": str(stray.id),
    }
    with _patch("measures", db):
        resp = await client.post(MEASURES, json=body)

    assert resp.status_code == 422, resp.text
    detail = _detail(resp)
    assert detail["error_code"] == "REF_NOT_IN_MODEL"
    assert detail["field"] == "cross_model_source_measure_id"


@pytest.mark.asyncio
async def test_create_measure_accepts_a_cross_model_measure_in_that_model(
    client,
):
    db = _db()
    sibling_column = db.add_column(table_id=db.sibling_table.id)
    sibling_measure = db.add_measure(
        model_id=db.sibling_model_id, name="sibling_total", source_column_id=sibling_column.id,
    )
    body = {
        "name": "revenue",
        "cross_model_source_model_id": str(db.sibling_model_id),
        "cross_model_source_measure_id": str(sibling_measure.id),
    }
    with _patch("measures", db):
        resp = await client.post(MEASURES, json=body)

    assert resp.status_code == 201, resp.text
    assert resp.json()["cross_model_source_measure_id"] == str(
        sibling_measure.id
    )


@pytest.mark.asyncio
async def test_time_comparison_uses_its_base_attribute_description(client):
    db = _db()
    own = _own_uda(db, "Local field description")
    foreign = SimpleNamespace(
        id=uuid.uuid4(), model_id=db.foreign_model_id, table_id=db.foreign_table.id,
        name="external_field", description="Private field description",
    )
    db.rows["user_defined_attributes"].append(foreign)
    db.by_id[foreign.id] = foreign
    base = db.add_measure(model_id=TEST_MODEL_ID, name="sales", user_defined_attribute_id=own.id)

    with (
        _patch("measures", db),
        patch("src.api.measures._check_variant_eligibility", new=AsyncMock(return_value=None)),
    ):
        response = await client.post(MEASURES, json={
            "name": "sales_previous_period",
            "variant_kind": "lag",
            "variant_of_measure_id": str(base.id),
            "user_defined_attribute_id": str(foreign.id),
        })

    assert response.status_code == 201, response.text
    assert response.json()["user_defined_attribute_id"] == str(own.id)
    assert response.json()["description"] == own.description
    assert foreign.description not in response.text


# ===========================================================================
# PATCH /measures/{id}
# ===========================================================================


@pytest.mark.asyncio
async def test_update_measure_rejects_a_source_table_outside_the_model(client):
    db = _db()
    measure = db.add_measure(
        model_id=TEST_MODEL_ID, name="revenue",
        source_column_id=db.own_column.id,
    )
    with _patch("measures", db):
        resp = await client.patch(
            f"{MEASURES}/{measure.id}",
            json={
                "source_table_id": str(db.foreign_table.id),
                "source_column_name": "smuggled",
            },
        )

    assert resp.status_code == 422, resp.text
    detail = _detail(resp)
    assert detail["error_code"] == "TABLE_NOT_IN_MODEL"
    assert detail["field"] == "source_table_id"
    assert db.added == []


@pytest.mark.asyncio
async def test_update_measure_rejects_a_foreign_semi_additive_account_column(
    client,
):
    db = _db()
    measure = db.add_measure(
        model_id=TEST_MODEL_ID, name="balance",
        source_column_id=db.own_column.id,
    )
    # #10: by_account is no longer authorable; the account-column FK scope guard
    # on PATCH is behaviour-independent, so send the account column alone.
    with _patch("measures", db):
        resp = await client.patch(
            f"{MEASURES}/{measure.id}",
            json={
                "semi_additive_account_column_id": str(db.foreign_column.id),
            },
        )

    assert resp.status_code == 422, resp.text
    detail = _detail(resp)
    assert detail["error_code"] == "REF_NOT_IN_MODEL"
    assert detail["field"] == "semi_additive_account_column_id"


@pytest.mark.asyncio
async def test_update_measure_rejects_a_foreign_date_dimension_column(client):
    db = _db()
    measure = db.add_measure(
        model_id=TEST_MODEL_ID, name="revenue",
        source_column_id=db.own_column.id,
    )
    with _patch("measures", db):
        resp = await client.patch(
            f"{MEASURES}/{measure.id}",
            json={"date_dimension_column_id": str(db.foreign_column.id)},
        )

    assert resp.status_code == 422, resp.text
    detail = _detail(resp)
    assert detail["error_code"] == "REF_NOT_IN_MODEL"
    assert detail["field"] == "date_dimension_column_id"


@pytest.mark.asyncio
async def test_update_measure_accepts_an_in_model_date_dimension_column(client):
    db = _db()
    measure = db.add_measure(
        model_id=TEST_MODEL_ID, name="revenue",
        source_column_id=db.own_column.id,
    )
    with (
        _patch("measures", db),
        _eligible_default_date(),
        patch("src.api.measures.revalidate_model", new_callable=AsyncMock),
    ):
        resp = await client.patch(
            f"{MEASURES}/{measure.id}",
            json={"date_dimension_column_id": str(db.own_date_column.id)},
        )

    assert resp.status_code == 200, resp.text
    assert measure.date_dimension_column_id == db.own_date_column.id


@pytest.mark.asyncio
async def test_update_measure_rejects_a_cross_model_measure_from_another_model(
    client,
):
    db = _db()
    measure = db.add_measure(
        model_id=TEST_MODEL_ID, name="revenue",
        source_column_id=db.own_column.id,
        cross_model_source_model_id=None,
    )
    stray = db.add_measure(model_id=db.foreign_model_id, name="foreign_total")
    with _patch("measures", db):
        resp = await client.patch(
            f"{MEASURES}/{measure.id}",
            json={
                "source_table_id": None,
                "source_column_name": None,
                "cross_model_source_model_id": str(db.sibling_model_id),
                "cross_model_source_measure_id": str(stray.id),
            },
        )

    assert resp.status_code == 422, resp.text
    detail = _detail(resp)
    assert detail["error_code"] == "REF_NOT_IN_MODEL"
    assert detail["field"] == "cross_model_source_measure_id"


@pytest.mark.asyncio
async def test_update_measure_rejects_a_calendar_alias_outside_the_model(client):
    db = _db()
    measure = db.add_measure(
        model_id=TEST_MODEL_ID, name="revenue",
        source_column_id=db.own_column.id,
    )
    foreign_alias = db.add_table(
        model_id=db.foreign_model_id, calendar_table_id=uuid.uuid4(),
    )
    with _patch("measures", db):
        resp = await client.patch(
            f"{MEASURES}/{measure.id}",
            json={"calendar_model_table_id": str(foreign_alias.id)},
        )

    assert resp.status_code == 422, resp.text
    detail = _detail(resp)
    assert detail["error_code"] == "CALENDAR_ALIAS_TABLE_NOT_IN_MODEL"
    assert detail["field"] == "calendar_model_table_id"


@pytest.mark.asyncio
async def test_update_measure_accepts_a_calendar_alias_inside_the_model(client):
    db = _db()
    measure = db.add_measure(
        model_id=TEST_MODEL_ID, name="revenue",
        source_column_id=db.own_column.id,
    )
    own_alias = db.add_table(
        model_id=TEST_MODEL_ID, calendar_table_id=uuid.uuid4(), alias="cal",
    )
    with (
        _patch("measures", db),
        patch("src.api.measures.revalidate_model", new_callable=AsyncMock),
    ):
        resp = await client.patch(
            f"{MEASURES}/{measure.id}",
            json={"calendar_model_table_id": str(own_alias.id)},
        )

    assert resp.status_code == 200, resp.text
    assert measure.calendar_model_table_id == own_alias.id


# ===========================================================================
# POST / PATCH /dimensions
# ===========================================================================


_DIRECT_CALC_REFUSAL = (
    "calc_expression cannot be set directly. Create a validated "
    "user-defined attribute and set user_defined_attribute_id instead."
)


@pytest.mark.asyncio
@pytest.mark.parametrize("expression", ["sqrt(amount)", "", " "])
@pytest.mark.parametrize("boundary", ["route", "shared"])
async def test_dimension_create_refuses_direct_expression_without_writes(
    client, boundary, expression,
):
    db = _db()
    db.flush = AsyncMock(wraps=db.flush)
    body = {"name": "Root", "calc_expression": expression}
    if boundary == "route":
        with _patch("dimensions", db):
            response = await client.post(DIMENSIONS, json=body)
        assert response.status_code == 422, response.text
        assert response.json() == {"detail": _DIRECT_CALC_REFUSAL}
    else:
        with pytest.raises(HTTPException) as exc:
            await dimensions.create_dimension_in_session(
                db, TEST_PROJECT_ID, TEST_MODEL_ID,
                DimensionCreate(**body), SimpleNamespace(),
            )
        assert (exc.value.status_code, exc.value.detail) == (422, _DIRECT_CALC_REFUSAL)
    assert db.added == []
    assert db.committed is False
    db.flush.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("expression", ["sqrt(amount)", "", " "])
@pytest.mark.parametrize("boundary", ["route", "shared"])
@pytest.mark.parametrize("backing", ["source", "uda"])
async def test_dimension_update_refuses_direct_expression_before_any_mutation(
    client, boundary, backing, expression,
):
    db = _db()
    dim = db.add_dimension(
        model_id=TEST_MODEL_ID, name="Original", description="Original definition",
        source_column_id=db.own_column.id, calc_expression=None,
    )
    before = vars(dim).copy()
    body = {"name": "Changed", "description": "Changed definition", "calc_expression": expression}
    if backing == "source":
        body.update(source_table_id=str(db.own_table.id), source_column_name="must_not_be_created")
    else:
        body["user_defined_attribute_id"] = str(_own_uda(db, "Root").id)
    db.flush = AsyncMock(wraps=db.flush)
    if boundary == "route":
        with _patch("dimensions", db):
            response = await client.patch(f"{DIMENSIONS}/{dim.id}", json=body)
        assert response.status_code == 422, response.text
        assert response.json() == {"detail": _DIRECT_CALC_REFUSAL}
    else:
        with pytest.raises(HTTPException) as exc:
            await dimensions.update_dimension_in_session(
                db, TEST_PROJECT_ID, TEST_MODEL_ID, dim.id,
                DimensionUpdate(**body), SimpleNamespace(),
            )
        assert (exc.value.status_code, exc.value.detail) == (422, _DIRECT_CALC_REFUSAL)
    assert vars(dim) == before
    assert db.added == []
    assert db.committed is False
    db.flush.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("which", ["foreign_table", "sibling_table"])
async def test_create_dimension_rejects_a_source_table_outside_the_model(
    client, which,
):
    db = _db()
    with _patch("dimensions", db):
        resp = await client.post(
            DIMENSIONS,
            json={
                "name": "customer",
                "source_table_id": str(getattr(db, which).id),
                "source_column_name": "smuggled",
            },
        )

    assert resp.status_code == 422, resp.text
    detail = _detail(resp)
    assert detail["error_code"] == "TABLE_NOT_IN_MODEL"
    assert detail["field"] == "source_table_id"
    assert db.added == []


@pytest.mark.asyncio
@pytest.mark.parametrize("column_name", ["amount", "new_amount"])
async def test_create_dimension_accepts_a_source_table_inside_the_model(client, column_name):
    db = _db()
    with _patch("dimensions", db):
        resp = await client.post(
            DIMENSIONS,
            json={
                "name": "customer",
                "source_table_id": str(db.own_table.id),
                "source_column_name": column_name,
            },
        )

    assert resp.status_code == 201, resp.text
    column = db.by_id[uuid.UUID(resp.json()["source_column_id"])]
    assert column.column_name == column_name
    assert column.model_table_id == db.own_table.id
    if column_name == "amount":
        assert column.id == db.own_column.id
    else:
        assert isinstance(column, ModelColumn) and column in db.added


@pytest.mark.asyncio
async def test_create_dimension_hides_whether_a_foreign_table_id_exists(client):
    db = _db()
    unknown_id = uuid.uuid4()
    shapes = []
    for candidate in (db.foreign_table.id, unknown_id):
        with _patch("dimensions", db):
            resp = await client.post(
                DIMENSIONS,
                json={
                    "name": "customer",
                    "source_table_id": str(candidate),
                    "source_column_name": "probe",
                },
            )
        assert resp.status_code == 422, resp.text
        shapes.append(_shape(_detail(resp), candidate))

    assert shapes[0] == shapes[1]


@pytest.mark.asyncio
async def test_update_dimension_rejects_a_source_table_outside_the_model(
    client,
):
    db = _db()
    dim = db.add_dimension(model_id=TEST_MODEL_ID, name="customer")
    with _patch("dimensions", db):
        resp = await client.patch(
            f"{DIMENSIONS}/{dim.id}",
            json={
                "source_table_id": str(db.foreign_table.id),
                "source_column_name": "smuggled",
            },
        )

    assert resp.status_code == 422, resp.text
    detail = _detail(resp)
    assert detail["error_code"] == "TABLE_NOT_IN_MODEL"
    assert detail["field"] == "source_table_id"
    assert db.added == []


@pytest.mark.asyncio
@pytest.mark.parametrize("calculated", [False, True])
async def test_update_dimension_refuses_to_rebind_a_conformed_dimension_key(client, calculated):
    """Bug-14537: a bound dimension keeps its complete backing identity."""
    db = _db()
    replacement = db.add_column(
        table_id=db.own_table.id, column_name="customer_key_v2", data_type="text",
    )
    old_column_id, old_uda_id = db.own_column.id, None
    payload = {
        "source_table_id": str(db.own_table.id),
        "source_column_name": replacement.column_name,
    }
    if calculated:
        old_column_id, old_uda_id = None, uuid.uuid4()
        attribute = SimpleNamespace(id=uuid.uuid4(), model_id=TEST_MODEL_ID)
        db.rows["user_defined_attributes"] = [attribute]
        payload = {"user_defined_attribute_id": str(attribute.id)}
    dim = db.add_dimension(
        model_id=TEST_MODEL_ID, name="customer",
        source_column_id=old_column_id, user_defined_attribute_id=old_uda_id,
    )
    db.rows["fact_group_dimension_bindings"] = [
        SimpleNamespace(id=uuid.uuid4(), model_id=TEST_MODEL_ID, dimension_id=dim.id)
        for _ in range(2)
    ]
    with _patch("dimensions", db):
        response = await client.patch(f"{DIMENSIONS}/{dim.id}", json=payload)

    assert response.status_code == 409, response.text
    assert "conformed binding" in response.json()["detail"]
    assert (dim.source_column_id, dim.user_defined_attribute_id) == (old_column_id, old_uda_id)


@pytest.mark.asyncio
async def test_update_dimension_refuses_source_column_id_instead_of_ignoring_it(client):
    """Bug-10442: a PATCH carrying source_column_id used to answer 200 and change
    nothing. It is now refused with the supported way to remap, and the
    dimension keeps its source column."""
    db = _db()
    dim = db.add_dimension(
        model_id=TEST_MODEL_ID, name="customer", source_column_id=db.own_column.id,
    )
    with _patch("dimensions", db):
        resp = await client.patch(
            f"{DIMENSIONS}/{dim.id}",
            json={"source_column_id": str(db.own_date_column.id)},
        )

    assert resp.status_code == 422, resp.text
    assert "source_table_id and source_column_name" in resp.json()["detail"]
    assert dim.source_column_id == db.own_column.id
    assert db.added == []


def _own_uda(db, description):
    uda = SimpleNamespace(
        id=uuid.uuid4(), model_id=TEST_MODEL_ID, table_id=db.own_table.id,
        name="year_month", expression="1", description=description,
        output_data_type="integer", validated=True,
    )
    db.rows.setdefault("user_defined_attributes", []).append(uda)
    db.by_id[uda.id] = uda
    return uda


@pytest.mark.asyncio
@pytest.mark.parametrize("given", [None, "Own words"])
async def test_a_dimension_made_from_a_calculated_field_carries_its_description(client, given):
    """Bug-10640: the field's description reaches the dimension (and from there
    the agent and BI catalogues) unless the request supplies its own."""
    db = _db()
    uda = _own_uda(db, "Year and month as YYYYMM")
    body = {"name": "year_month", "user_defined_attribute_id": str(uda.id)}
    if given is not None:
        body["description"] = given
    with _patch("dimensions", db):
        resp = await client.post(DIMENSIONS, json=body)

    assert resp.status_code == 201, resp.text
    (dim,) = [o for o in db.added if getattr(o, "name", None) == "year_month"]
    assert dim.description == (given or "Year and month as YYYYMM")
    assert resp.json()["data_type"] == "integer"


@pytest.mark.asyncio
@pytest.mark.parametrize("output_data_type", ["numeric", "integer", "varchar", "date"])
async def test_dimension_editing_response_uses_its_uda_declared_type(client, output_data_type):
    db = _db()
    uda = _own_uda(db, "Declared result type")
    uda.output_data_type = output_data_type
    with _patch("dimensions", db):
        resp = await client.post(DIMENSIONS, json={
            "name": "Calculated", "user_defined_attribute_id": str(uda.id),
            "calc_expression": None,
        })
    assert resp.status_code == 201, resp.text
    assert resp.json()["user_defined_attribute_id"] == str(uda.id)
    assert resp.json()["source_table_id"] == str(db.own_table.id)
    assert resp.json()["data_type"] == output_data_type
    assert resp.json()["calc_expression"] is None
