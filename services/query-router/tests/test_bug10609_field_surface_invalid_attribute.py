"""Bug-10609: one invalid attribute no longer takes the whole model offline.

Live (2026-10-01): the inventory model's calendar attributes read
``dim_date.date_key``, a column its source table does not have, so each was
marked invalid. The router refuses any query over an invalid user-defined
attribute, including the whole-model star the field surface binds, so
``GET /field-surface`` answered 422 and every XMLA request for the model 503.

Test escape: the field-surface tests covered only a star refused for
fact-group coverage; no test had a model with one invalid attribute.
Guard: a star refused because a field's attribute is invalid falls back to the
governed per-field probes without that field, keeps every other field, and a
query naming the omitted field is still refused with the router's message.
Other refusals (row security, no invalid attribute) are not masked.
Tier: T2.

Bug-13112: the persisted ``validated`` flag describes the live (draft)
definition. After an undeployed edit whose new dependency drifts away, the
deployed definition is still valid: queries over it are not refused and its
field stays listed, while a deployed definition that is itself invalid is
still refused. Test escape: every case had live and deployed definitions
equal. Guard: the split-definition tests below. Tier: T3.
"""
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import HTTPException

from src.api import routes
from src.api._sql_disclosure import ROW_SECURITY_MISCONFIGURED_ERROR_TYPE
from src.routing.router import _ensure_valid_user_defined_attributes

import src.api.field_surface as qr_field_surface
import src.api.query_explain as qr_query_explain

BROKEN_UDA = uuid4()
GOOD_UDA = uuid4()
INVALID_MESSAGE = (
    "User-defined attribute 'received_date_calendar_year' is invalid: Source "
    "column 'date_key' no longer exists in table 'inventory_analytics.dim_date'."
)


class _Rows:
    def __init__(self, rows):
        self._rows = rows

    def scalars(self):
        return SimpleNamespace(all=lambda: list(self._rows))


class _Db:
    """Answers the UDA lookup with the persisted rows and their ``validated`` flags."""

    def __init__(self, udas):
        self.udas = udas

    async def execute(self, _stmt):
        return _Rows(list(self.udas))


TABLE = uuid4()
BROKEN_EXPRESSION = "EXTRACT(YEAR FROM date_key)"
GOOD_EXPRESSION = "CASE WHEN qty > 10 THEN 'big' ELSE 'small' END"


def _uda(uda_id, name, expression, validated, error=None):
    return SimpleNamespace(id=uda_id, name=name, expression=expression, table_id=TABLE,
                           validated=validated, validation_error=error)


def _udas():
    return [
        _uda(BROKEN_UDA, "received_date_calendar_year", BROKEN_EXPRESSION, False,
             INVALID_MESSAGE.split("is invalid: ")[1]),
        _uda(GOOD_UDA, "product_band", GOOD_EXPRESSION, True),
    ]


def _deployed_rows(udas):
    """The deployed snapshot rows, as the serialiser writes them."""
    return [
        {"id": str(u.id), "name": u.name, "expression": u.expression,
         "table_id": str(u.table_id), "validated": u.validated,
         "validation_error": u.validation_error}
        for u in udas
    ]


def _shape(deployed_udas=None):
    return SimpleNamespace(
        user_defined_attribute_rows=_deployed_rows(
            _udas() if deployed_udas is None else deployed_udas
        ),
        hierarchy_rows=[], hidden_column_ids=set(),
        measures=[SimpleNamespace(id="m1", name="quantity", measure_type="standard",
                                  default_agg="sum", user_defined_attribute_id=None)],
        dimensions=[
            SimpleNamespace(id="d1", name="vendor_name", user_defined_attribute_id=None),
            SimpleNamespace(id="d2", name="product_band", user_defined_attribute_id=GOOD_UDA),
            SimpleNamespace(id="dx", name="received_date_calendar_year",
                            user_defined_attribute_id=BROKEN_UDA),
        ],
        fact_groups=[],
    )


def _setup(monkeypatch, shape):
    routes._field_surface_cache.clear()
    routes._field_surface_locks.clear()
    principal = routes.Principal(user_identity="u@example.test")
    monkeypatch.setattr(routes.Principal, "from_current_user", lambda *_: principal)
    monkeypatch.setattr('src.routing.router._persona_restricted_column_ids', AsyncMock(return_value=frozenset()))
    monkeypatch.setattr('src.security.compile_row_security', AsyncMock(return_value=None))
    monkeypatch.setattr("src.api.field_surface_key._row_security_state", AsyncMock(return_value=[]))
    monkeypatch.setattr('src.semantic.snapshot_resolver.resolve_deployed_shape', AsyncMock(return_value=shape))
    monkeypatch.setattr('src.api.field_surface._bound_hierarchy_ids', AsyncMock(return_value=[]))
    model = SimpleNamespace(id="model", slug="inventory", deployed_version_id="v1")
    user = SimpleNamespace(tenant_id="tenant", email="u@example.test", role="viewer")
    return model, user


def _router_like_explain(shape, probes):
    """The router refuses the star and any query naming the broken field."""

    async def explain(body, *_args, **_kwargs):
        sql = body.raw_query
        probes.append(sql)
        if "*" in sql or '"received_date_calendar_year"' in sql:
            raise HTTPException(status_code=422, detail=INVALID_MESSAGE)
        measures = [m for m in shape.measures if m.name in sql]
        dims = [d for d in shape.dimensions if f'"{d.name}"' in sql]
        return SimpleNamespace(field_surface=routes.FieldSurface(
            measures=[m.id for m in measures], dimensions=[d.id for d in dims],
            hierarchies=[], measure_names=[m.name for m in measures],
            dimension_names=[d.name for d in dims],
        ))

    return explain


@pytest.mark.asyncio
async def test_invalid_attribute_is_left_out_and_the_rest_stays_usable(monkeypatch):
    shape = _shape()
    model, user = _setup(monkeypatch, shape)
    probes: list[str] = []
    monkeypatch.setattr(qr_query_explain, "_handle_explain",
                        AsyncMock(side_effect=_router_like_explain(shape, probes)))

    surface, cacheable = await routes.persona_field_surface(
        _Db(_udas()), current_user=user, model=model, persona=None,
    )

    assert surface.measures == ["m1"]
    assert surface.dimensions == ["d1", "d2"]
    assert "dx" not in surface.dimensions
    assert "received_date_calendar_year" not in surface.dimension_names
    # The omitted field is not probed at all (it is refused for every caller).
    assert not any("received_date_calendar_year" in sql for sql in probes if "*" not in sql)
    assert cacheable is True
    routes._field_surface_cache.clear()


@pytest.mark.asyncio
async def test_query_naming_the_omitted_attribute_is_still_refused():
    dim = SimpleNamespace(name="received_date_calendar_year",
                          user_defined_attribute_id=BROKEN_UDA)
    bound = SimpleNamespace(
        resolved_dimensions=[dim], resolved_measures=[], resolved_filters=[],
        resolved_dimensions_by_name={dim.name: dim}, model=SimpleNamespace(id="model"),
    )
    with pytest.raises(ValueError) as exc:
        await _ensure_valid_user_defined_attributes(bound, _Db(_udas()))
    assert str(exc.value) == INVALID_MESSAGE


@pytest.mark.asyncio
async def test_star_refusal_without_an_invalid_attribute_is_not_masked(monkeypatch):
    shape = _shape()
    model, user = _setup(monkeypatch, shape)
    monkeypatch.setattr(qr_query_explain, "_handle_explain", AsyncMock(
        side_effect=HTTPException(status_code=422, detail="bind failed"),
    ))
    fallback = AsyncMock()
    monkeypatch.setattr(qr_field_surface, "_multi_fact_field_surface", fallback)
    healthy = [_uda(u.id, u.name, u.expression, True) for u in _udas()]

    with pytest.raises(HTTPException) as exc:
        await routes.persona_field_surface(_Db(healthy), current_user=user, model=model, persona=None)

    assert exc.value.detail == "bind failed"
    fallback.assert_not_awaited()


@pytest.mark.asyncio
async def test_row_security_refusal_is_not_masked_by_an_invalid_attribute(monkeypatch):
    shape = _shape()
    model, user = _setup(monkeypatch, shape)
    detail = {"error_type": ROW_SECURITY_MISCONFIGURED_ERROR_TYPE}
    monkeypatch.setattr(qr_query_explain, "_handle_explain", AsyncMock(
        side_effect=HTTPException(status_code=422, detail=detail),
    ))
    fallback = AsyncMock()
    monkeypatch.setattr('src.api.field_surface._multi_fact_field_surface', fallback)

    with pytest.raises(HTTPException) as exc:
        await routes.persona_field_surface(_Db(_udas()), current_user=user, model=model, persona=None)

    assert exc.value.detail == detail
    fallback.assert_not_awaited()


def _draft_edit_drifted():
    """``product_band`` deployed valid; its undeployed edit reads a dropped column."""
    deployed = [_uda(GOOD_UDA, "product_band", GOOD_EXPRESSION, True)]
    live = [_uda(GOOD_UDA, "product_band", "CASE WHEN draft_only_qty > 10 THEN 'big' END",
                 False, "Source column 'draft_only_qty' no longer exists in table 'facts'.")]
    return deployed, live


def _bound_over(dim_name, uda_id, shape):
    dim = SimpleNamespace(name=dim_name, user_defined_attribute_id=uda_id)
    return SimpleNamespace(
        resolved_dimensions=[dim], resolved_measures=[], resolved_filters=[],
        resolved_dimensions_by_name={dim.name: dim}, model=SimpleNamespace(id="model"),
        deployed_shape=shape,
    )


@pytest.mark.asyncio
async def test_draft_only_drift_does_not_refuse_the_deployed_attribute():
    deployed, live = _draft_edit_drifted()
    shape = _shape(deployed)

    await _ensure_valid_user_defined_attributes(
        _bound_over("product_band", GOOD_UDA, shape), _Db(live),
    )


@pytest.mark.asyncio
async def test_draft_only_drift_keeps_the_deployed_field_listed():
    deployed, live = _draft_edit_drifted()

    assert await routes._fields_over_invalid_attributes(_Db(live), _shape(deployed)) == {}


@pytest.mark.asyncio
async def test_an_invalid_deployed_definition_is_refused_after_a_draft_edit():
    deployed = [_uda(BROKEN_UDA, "received_date_calendar_year", BROKEN_EXPRESSION, False,
                     INVALID_MESSAGE.split("is invalid: ")[1])]
    live = [_uda(BROKEN_UDA, "received_date_calendar_year", "EXTRACT(YEAR FROM order_date)",
                 True)]

    with pytest.raises(ValueError) as exc:
        await _ensure_valid_user_defined_attributes(
            _bound_over("received_date_calendar_year", BROKEN_UDA, _shape(deployed)),
            _Db(live),
        )
    assert str(exc.value) == INVALID_MESSAGE


@pytest.mark.asyncio
async def test_a_filter_on_a_hidden_field_is_judged_by_its_deployed_attribute():
    """A filter-only field is not on the projected surface. The binder's filter
    map from the deployed snapshot names its attribute; no draft row is read."""
    deployed = [_uda(BROKEN_UDA, "received_date_calendar_year", BROKEN_EXPRESSION, False,
                     INVALID_MESSAGE.split("is invalid: ")[1])]
    hidden = SimpleNamespace(name="received_date_calendar_year",
                             user_defined_attribute_id=BROKEN_UDA)
    bound = SimpleNamespace(
        resolved_dimensions=[], resolved_measures=[],
        resolved_filters=[SimpleNamespace(dimension_name=hidden.name)],
        resolved_dimensions_by_name={},
        resolved_filter_dimensions_by_name={hidden.name: hidden},
        model=SimpleNamespace(id="model"), deployed_shape=_shape(deployed),
    )

    with pytest.raises(ValueError) as exc:
        await _ensure_valid_user_defined_attributes(bound, _Db(deployed))
    assert str(exc.value) == INVALID_MESSAGE
