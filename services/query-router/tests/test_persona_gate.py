"""Unit tests for the router persona allow-list gate — Phase 8.B.3."""
from __future__ import annotations

import types
import uuid

import pytest
from fastapi import HTTPException

from src.ir.logical_query import LogicalFilter
from src.security.persona_gate import (
    PersonaDefaultFilterInvalid,
    apply_persona_gate,
    enforce_persona,
    enforce_persona_gate,
    merge_default_filters,
)

from conftest import make_bound_query, make_dimension, make_measure


def _persona(
    *,
    measure_ids=None,
    dimension_ids=None,
    hierarchy_ids=None,
    default_filters=None,
    name: str = "Sales",
    model_id: str = "model-1",
    pid: uuid.UUID | None = None,
):
    return types.SimpleNamespace(
        id=pid or uuid.uuid4(),
        model_id=model_id,
        name=name,
        included_measure_ids=measure_ids or [],
        included_dimension_ids=dimension_ids or [],
        included_hierarchy_ids=hierarchy_ids or [],
        default_filters=default_filters or {},
    )


def test_empty_lists_allow_anything():
    measure = make_measure("revenue")
    dim = make_dimension("region")
    bound = make_bound_query(dimensions=[dim], measures=[measure])

    enforce_persona(_persona(), bound)


@pytest.mark.parametrize("statement", [
    "SELECT values_at_grain.* FROM (SELECT amount FROM test_model) AS values_at_grain",
    "WITH values_at_grain AS (SELECT SUM(amount) AS total FROM test_model) SELECT SQRT(total) FROM values_at_grain",
    "SELECT SQRT(SUM(left_model.amount)) FROM test_model AS left_model JOIN test_model AS right_model ON true",
    "SELECT SQRT(total) OVER () FROM (SELECT SUM(amount) AS total FROM test_model) AS values_at_grain",
])
def test_bug12157_unproved_complex_shapes_keep_existing_refusal(statement):
    from src.parsing.sql_parser import parse_sql_to_ir
    from src.rewrite.model_scope import completed_model_derivation

    query = parse_sql_to_ir(statement, "model-1")
    model = types.SimpleNamespace(id="model-1", slug="test_model")
    assert completed_model_derivation(query, model) is None


@pytest.mark.parametrize('relation', [
    '(VALUES (0), (1)) AS restored(k)',
    "(VALUES (NULL), ('member')) AS restored(k)",
])
def test_completed_model_derivation_admits_constant_cross_join(relation):
    """Bug-12540: constant row identities add no model or source read."""
    from src.parsing.sql_parser import parse_sql_to_ir
    from src.rewrite.model_scope import completed_model_derivation

    statement = ('SELECT completed.*, restored.k FROM '
                 '(SELECT SUM(amount) AS total FROM test_model) AS completed '
                 f'CROSS JOIN {relation}')
    proof = completed_model_derivation(parse_sql_to_ir(statement, 'model-1'),
                                      types.SimpleNamespace(id='model-1', slug='test_model'))
    assert proof is not None
    assert proof[2].from_tables == ['test_model']


@pytest.mark.parametrize('join', [
    'CROSS JOIN other_model AS restored',
    'CROSS JOIN test_model AS restored',
    'CROSS JOIN (SELECT 1 AS k) AS restored',
    'CROSS JOIN (VALUES (completed.total)) AS restored(k)',
    'CROSS JOIN (VALUES ((SELECT 1))) AS restored(k)',
    'CROSS JOIN (VALUES (RANDOM())) AS restored(k)',
    'CROSS JOIN LATERAL (VALUES (0)) AS restored(k)',
    'LEFT JOIN (VALUES (0)) AS restored(k) ON true',
    'JOIN (VALUES (0)) AS restored(k) ON true',
])
def test_completed_model_derivation_refuses_nonconstant_or_non_cross_joins(join):
    """Bug-12540: row restoration does not admit general joins or computations."""
    from src.parsing.sql_parser import parse_sql_to_ir
    from src.rewrite.model_scope import completed_model_derivation

    statement = ('SELECT completed.* FROM '
                 '(SELECT SUM(amount) AS total FROM test_model) AS completed ' + join)
    assert completed_model_derivation(parse_sql_to_ir(statement, 'model-1'),
                                      types.SimpleNamespace(id='model-1', slug='test_model')) is None


@pytest.mark.parametrize("setting", ["no_measure_access", "no_dimension_access"])
def test_no_access_setting_refuses_every_field_of_that_kind(setting):
    """An empty list is no restriction; only the setting means "none"."""
    measure = make_measure("revenue")
    dim = make_dimension("region")
    persona = _persona()
    setattr(persona, setting, True)
    with pytest.raises(HTTPException) as refused:
        enforce_persona(persona, make_bound_query(dimensions=[dim], measures=[measure]))
    assert refused.value.status_code == 403
    # The other kind alone is still answered.
    alone = {"measures": [measure], "dimensions": []} if setting == "no_dimension_access" else {
        "measures": [], "dimensions": [dim]}
    enforce_persona(persona, make_bound_query(**alone))


def test_no_hierarchy_access_refuses_a_hierarchy_level():
    from conftest import make_hierarchy_dimension

    level = make_hierarchy_dimension("year", hierarchy_id="h-date")
    persona = _persona()
    enforce_persona(persona, make_bound_query(dimensions=[level], measures=[make_measure("revenue")]))
    persona.no_hierarchy_access = True
    with pytest.raises(HTTPException) as refused:
        enforce_persona(persona, make_bound_query(dimensions=[level], measures=[make_measure("revenue")]))
    assert refused.value.status_code == 403


def test_measure_in_list_passes():
    measure = make_measure("revenue")
    dim = make_dimension("region")
    bound = make_bound_query(dimensions=[dim], measures=[measure])

    enforce_persona(
        _persona(measure_ids=[str(measure.id)]),
        bound,
    )


def test_measure_not_in_list_raises_403():
    # F-008-02: a persona-allow-list denial must NOT disclose the object name,
    # kind, or persona identity to the client — a restricted 403 is
    # indistinguishable from an unknown-object 403 (no existence oracle).
    measure = make_measure("revenue")
    other = uuid.uuid4()
    bound = make_bound_query(dimensions=[], measures=[measure])

    with pytest.raises(HTTPException) as exc:
        enforce_persona(_persona(measure_ids=[str(other)]), bound)

    assert exc.value.status_code == 403
    detail = exc.value.detail
    assert detail["error_code"] == "OBJECT_NOT_AVAILABLE"
    # The measure name / kind / persona must NOT leak in the client payload.
    assert "object_kind" not in detail
    assert "object_name" not in detail
    assert "persona_id" not in detail
    assert "revenue" not in detail.get("message", "")


def test_dimension_not_in_list_raises_403():
    # F-008-02: non-disclosing denial (see test_measure_not_in_list_raises_403).
    dim = make_dimension("region")
    other = uuid.uuid4()
    bound = make_bound_query(dimensions=[dim], measures=[])

    with pytest.raises(HTTPException) as exc:
        enforce_persona(_persona(dimension_ids=[str(other)]), bound)

    assert exc.value.status_code == 403
    detail = exc.value.detail
    assert detail["error_code"] == "OBJECT_NOT_AVAILABLE"
    assert "object_kind" not in detail
    assert "region" not in detail.get("message", "")


def test_hierarchy_filter_uses_dimension_hierarchy_id():
    h_id = uuid.uuid4()
    other_h = uuid.uuid4()
    dim = make_dimension("region")
    dim.hierarchy_id = other_h
    bound = make_bound_query(dimensions=[dim], measures=[])

    with pytest.raises(HTTPException) as exc:
        enforce_persona(_persona(hierarchy_ids=[str(h_id)]), bound)

    # F-008-02: denied, but non-disclosing (no object_kind / name in payload).
    assert exc.value.status_code == 403
    assert exc.value.detail["error_code"] == "OBJECT_NOT_AVAILABLE"
    assert "object_kind" not in exc.value.detail


def test_hierarchy_filter_skips_dimensions_without_hierarchy():
    h_id = uuid.uuid4()
    dim = make_dimension("flat_dim")
    # no hierarchy_id attr set → should not raise
    bound = make_bound_query(dimensions=[dim], measures=[])

    enforce_persona(_persona(hierarchy_ids=[str(h_id)]), bound)


# ---------------------------------------------------------------------------
# SELECT * — persona filters instead of rejecting
# ---------------------------------------------------------------------------


def test_select_star_filters_disallowed_measures():
    m_ok = make_measure("revenue")
    m_deny = make_measure("cost")
    bound = make_bound_query(
        dimensions=[], measures=[m_ok, m_deny], select_star=True,
    )

    enforce_persona(_persona(measure_ids=[str(m_ok.id)]), bound)

    assert len(bound.resolved_measures) == 1
    assert bound.resolved_measures[0].name == "revenue"
    assert bound.persona_narrowed_star is True


def test_select_star_filters_disallowed_dimensions():
    d_ok = make_dimension("region")
    d_deny = make_dimension("secret_field")
    bound = make_bound_query(
        dimensions=[d_ok, d_deny], measures=[], select_star=True,
    )

    enforce_persona(_persona(dimension_ids=[str(d_ok.id)]), bound)

    assert len(bound.resolved_dimensions) == 1
    assert bound.resolved_dimensions[0].name == "region"
    assert bound.persona_narrowed_star is True


def test_select_star_no_narrowing_when_all_allowed():
    m = make_measure("revenue")
    bound = make_bound_query(dimensions=[], measures=[m], select_star=True)

    enforce_persona(_persona(measure_ids=[str(m.id)]), bound)

    assert len(bound.resolved_measures) == 1
    assert bound.persona_narrowed_star is False


def test_explicit_query_still_rejects_disallowed_measure():
    """Non-star queries must still raise 403 on disallowed objects."""
    m = make_measure("revenue")
    other = uuid.uuid4()
    bound = make_bound_query(dimensions=[], measures=[m], select_star=False)

    with pytest.raises(HTTPException) as exc:
        enforce_persona(_persona(measure_ids=[str(other)]), bound)

    assert exc.value.status_code == 403


# ---------------------------------------------------------------------------
# apply_persona_gate (DB-loading wrapper)
# ---------------------------------------------------------------------------


def _undeployed(bound):
    """Bug-10564: the gate reads live rows only for an UNDEPLOYED model; a
    deployed one is judged from ``bound.deployed_shape``. The tests that drive
    the live-row lookups through a fake session therefore bind an undeployed
    model."""
    bound.model.deployed_version_id = None
    return bound


class _FakeDB:
    def __init__(self, persona, *, execute_error: BaseException | None = None):
        self._persona = persona
        self._execute_error = execute_error

    async def execute(self, stmt):
        if self._execute_error is not None:
            raise self._execute_error

        persona = self._persona
        params = stmt.compile().params
        matches = persona and {persona.id, persona.model_id} <= set(params.values())

        class _R:
            def scalar_one_or_none(self):
                return persona if matches else None

            def all(self):
                return []

        return _R()


@pytest.mark.asyncio
async def test_apply_returns_none_when_header_absent():
    model_id = uuid.uuid4()
    bound = make_bound_query(dimensions=[], measures=[])
    db = _FakeDB(persona=None)

    result = await apply_persona_gate(
        db, model_id=str(model_id), persona_id=None, bound=bound
    )
    assert result is None


@pytest.mark.asyncio
async def test_apply_400_when_invalid_uuid():
    model_id = uuid.uuid4()
    bound = make_bound_query(dimensions=[], measures=[])
    db = _FakeDB(persona=None)

    with pytest.raises(HTTPException) as exc:
        await apply_persona_gate(
            db, model_id=str(model_id), persona_id="not-a-uuid", bound=bound
        )
    assert exc.value.status_code == 400
    assert exc.value.detail["error_code"] == "PERSONA_INVALID"


@pytest.mark.asyncio
async def test_apply_404_when_persona_missing():
    model_id = uuid.uuid4()
    bound = make_bound_query(dimensions=[], measures=[])
    db = _FakeDB(persona=None)

    with pytest.raises(HTTPException) as exc:
        await apply_persona_gate(
            db,
            model_id=str(model_id),
            persona_id=str(uuid.uuid4()),
            bound=bound,
        )
    assert exc.value.status_code == 404
    assert exc.value.detail["error_code"] == "PERSONA_NOT_FOUND"


@pytest.mark.asyncio
async def test_apply_404_when_persona_belongs_to_other_model():
    """A foreign persona id must return the same 404 payload as an unknown id."""
    model_id = uuid.uuid4()
    bound = make_bound_query(dimensions=[], measures=[])
    p = _persona(model_id=uuid.uuid4())
    db = _FakeDB(persona=p)

    with pytest.raises(HTTPException) as foreign_exc:
        await apply_persona_gate(
            db, model_id=str(model_id), persona_id=str(p.id), bound=bound
        )
    with pytest.raises(HTTPException) as missing_exc:
        await apply_persona_gate(
            _FakeDB(persona=None),
            model_id=str(model_id),
            persona_id=str(p.id),
            bound=bound,
        )
    assert foreign_exc.value.status_code == 404
    assert foreign_exc.value.status_code == missing_exc.value.status_code
    assert foreign_exc.value.detail == missing_exc.value.detail


@pytest.mark.asyncio
async def test_apply_returns_persona_on_pass():
    model_id = uuid.uuid4()
    measure = make_measure("revenue")
    bound = _undeployed(make_bound_query(dimensions=[], measures=[measure]))
    p = _persona(model_id=model_id, measure_ids=[str(measure.id)])
    db = _FakeDB(persona=p)

    result = await apply_persona_gate(
        db, model_id=str(model_id), persona_id=str(p.id), bound=bound
    )
    assert result is p


# ---------------------------------------------------------------------------
# merge_default_filters (Phase 8.B.4)
# ---------------------------------------------------------------------------


_DEFAULT_FILTER_IDS = {name: str(uuid.uuid4()) for name in ("year", "region", "amount", "x")}


def _filter_query(*, filters=None, names=None):
    bound = make_bound_query(dimensions=[], measures=[], filters=filters or [])
    bound.deployed_shape = types.SimpleNamespace(dimensions=[
        types.SimpleNamespace(id=dim_id, name=(names or {}).get(name, name))
        for name, dim_id in _DEFAULT_FILTER_IDS.items()
    ])
    return bound


def test_filter_uses_the_name_of_its_published_dimension_identity():
    """Bug-14663: publication can rename the field without rewriting the policy."""
    bound = _filter_query(names={"year": "fiscal_year"})
    p = _persona(default_filters={_DEFAULT_FILTER_IDS["year"]: 2026})

    merged = merge_default_filters(p, bound)

    assert merged == ["fiscal_year"]
    assert len(bound.resolved_filters) == 1
    f = bound.resolved_filters[0]
    assert f.dimension_name == "fiscal_year"
    assert f.operator == "eq"
    assert f.value == 2026


def test_default_filter_refuses_an_unresolved_identity_or_value_without_disclosure():
    """Bug-14090 and Bug-14133: a filter whose dimension identity is not
    published, or whose operand cannot be read, refuses the query with one
    generic message and leaves the bound predicates untouched."""
    refusals = []
    for key, value in (("region", "EMEA"), ("year", {})):
        bound = _filter_query()
        if key == "region":
            # A replacement dimension with the old name cannot satisfy the filter.
            region = next(d for d in bound.deployed_shape.dimensions if d.name == "region")
            region.id = str(uuid.uuid4())
        persona = _persona(
            default_filters={_DEFAULT_FILTER_IDS[key]: value}, name="Sales Audience",
        )

        with pytest.raises(PersonaDefaultFilterInvalid) as exc:
            merge_default_filters(persona, bound)

        assert exc.value.status_code == 403
        assert exc.value.detail["error_code"] == "PERSONA_DEFAULT_FILTER_INVALID"
        assert bound.resolved_filters == []
        refusals.append(exc.value.detail)

    assert refusals[0] == refusals[1]
    assert all(
        value not in refusals[0]["message"]
        for value in ("Sales Audience", "region", "year", "EMEA", _DEFAULT_FILTER_IDS["region"])
    )


def test_merge_uses_in_for_list_value():
    bound = _filter_query()
    p = _persona(default_filters={_DEFAULT_FILTER_IDS["region"]: ["EMEA", "APAC"]})

    merge_default_filters(p, bound)

    assert bound.resolved_filters[0].operator == "in"
    assert bound.resolved_filters[0].value == ["EMEA", "APAC"]


def test_merge_default_filter_is_mandatory_not_overridable():
    """F-008-01: a persona default filter is a MANDATORY security predicate,
    never overridable by a user filter on the same dimension. Both the user's
    filter and the persona default are present and AND-composed at render time,
    so a user assigned to EMEA who requests APAC gets EMEA AND APAC (their scope
    is inescapable). The prior behaviour ('user filter wins, skip the persona
    default') let an EMEA user read out-of-persona rows."""
    bound = _filter_query(filters=[LogicalFilter("year", "eq", 2025)])
    p = _persona(default_filters={_DEFAULT_FILTER_IDS["year"]: 2026, _DEFAULT_FILTER_IDS["region"]: "EMEA"})

    merged = merge_default_filters(p, bound)

    # Both persona defaults are appended (mandatory), even the colliding one.
    assert set(merged) == {"year", "region"}
    # The user's year filter is retained AND the persona's year default is added
    # — they AND together, so the user cannot escape the persona's year scope.
    year_filters = [f for f in bound.resolved_filters if f.dimension_name == "year"]
    assert len(year_filters) == 2
    assert {f.value for f in year_filters} == {2025, 2026}
    # The user's filter is the question. The appended defaults belong to the
    # persona model query and must not be lifted by a later derivation.
    assert bound.resolved_filters[0].mandatory is False
    assert all(f.mandatory for f in bound.resolved_filters[1:])


def test_merge_supports_dict_operator_form():
    bound = _filter_query()
    p = _persona(default_filters={_DEFAULT_FILTER_IDS["amount"]: {"gte": 100}})

    merge_default_filters(p, bound)

    assert bound.resolved_filters[0].operator == "gte"
    assert bound.resolved_filters[0].value == 100


@pytest.mark.parametrize(
    "raw",
    [
        {"bogus_op": 1},          # operator outside the canonical set
        {},                       # no operator at all
        {"eq": 1, "neq": 2},      # ambiguous multi-key dict
        {"between": []},
        {"between": [1]},
        {"between": [1, 2, 3]},
        {"between": "1,2"},
    ],
    ids=["unknown_operator", "empty_dict", "multi_key_dict", "no_bounds",
         "one_bound", "three_bounds", "non_sequence_bounds"],
)
def test_invalid_default_filter_is_refused_without_policy_details(raw):
    """Bug-9261 and Bug-14133: a default filter the gate cannot read is a
    security predicate that would not be applied, so the query is refused
    without disclosing the persona or its policy, and no partial filter set
    is appended."""
    bound = _filter_query()
    p = _persona(
        default_filters={_DEFAULT_FILTER_IDS["region"]: "EMEA", _DEFAULT_FILTER_IDS["x"]: raw},
        name="Sales Audience",
    )

    with pytest.raises(PersonaDefaultFilterInvalid) as exc:
        merge_default_filters(p, bound)

    detail = exc.value.detail
    assert exc.value.status_code == 403
    assert detail["error_code"] == "PERSONA_DEFAULT_FILTER_INVALID"
    assert all(
        value not in detail["message"]
        for value in ("Sales Audience", "EMEA", _DEFAULT_FILTER_IDS["x"])
    )
    assert bound.resolved_filters == []
    assert isinstance(exc.value, HTTPException)


def test_supported_operators_merge_as_mandatory_filters():
    """Every operator the API accepts is still merged (the refusal is only for
    values the shared validator would also reject)."""
    from shared.schemas.domains.aggregates_security import (
        PERSONA_FILTER_OPERATORS,
        persona_filter_value_is_valid,
    )

    for op in sorted(PERSONA_FILTER_OPERATORS):
        value = [1, 2] if op == "between" else 1
        assert persona_filter_value_is_valid({op: value})
        bound = _filter_query()
        p = _persona(default_filters={_DEFAULT_FILTER_IDS["x"]: {op: value}})
        assert merge_default_filters(p, bound) == ["x"]
        assert bound.resolved_filters[0].operator == op
        assert bound.resolved_filters[0].value == value
        assert bound.resolved_filters[0].mandatory is True


def test_merge_noop_when_default_filters_empty():
    bound = _filter_query()
    p = _persona(default_filters={})

    assert merge_default_filters(p, bound) == []
    assert bound.resolved_filters == []


def test_merge_skips_at_parameter_keys():
    """Bug-7662: @-prefixed keys in default_filters are parameter overrides
    consumed by _bind_query_parameters, NOT dimension filters. Treating them
    as dimension names appends an unresolvable LogicalFilter that breaks
    every query for this persona."""
    bound = _filter_query()
    p = _persona(default_filters={"@region": "APAC", _DEFAULT_FILTER_IDS["year"]: 2026})

    merged = merge_default_filters(p, bound)

    # Only the real dimension filter is merged; @region is skipped.
    assert merged == ["year"]
    assert len(bound.resolved_filters) == 1
    assert bound.resolved_filters[0].dimension_name == "year"


def test_merge_skips_all_at_prefixed_keys():
    """Bug-7662: verify ALL @-prefixed keys are skipped, not just the first."""
    bound = _filter_query()
    p = _persona(default_filters={"@p1": "x", "@p2": ["a", "b"]})

    merged = merge_default_filters(p, bound)

    assert merged == []
    assert bound.resolved_filters == []


# ---------------------------------------------------------------------------
# Constitution 1.3a / Bug-13084 — advanced SQL is decided like any statement
# ---------------------------------------------------------------------------


def _decision(persona, bound):
    try:
        enforce_persona(persona, bound)
    except HTTPException as exc:
        return exc.status_code, exc.detail.get("error_code")
    return None


@pytest.mark.parametrize("shape", ["complex", "passthrough"])
@pytest.mark.parametrize("persona_kwargs", [
    {},
    {"measure_ids": [str(uuid.uuid4())]},
    {"dimension_ids": [str(uuid.uuid4())]},
    {"default_filters": {"region": "EMEA"}},
    {"default_filters": {"@fx_rate": 1.1}},
])
def test_advanced_sql_is_decided_like_the_same_plain_statement(shape, persona_kwargs):
    """The gate decides a persona's fields, not the form of the SQL: a
    subquery, CTE or row-level expression gets the decision the same
    statement gets without that form. The statement then binds over the
    persona's model, where the default filters are its row predicates."""
    def bound(advanced):
        query = make_bound_query(
            dimensions=[make_dimension("region")], measures=[],
            raw_sql="SELECT region, SUM(1) FROM (SELECT region FROM test_model) t GROUP BY region",
        )
        if shape == "complex":
            query.logical_query.has_complex_sql = advanced
        else:
            query.has_passthrough_expressions = advanced
        return query

    persona = _persona(**persona_kwargs)
    assert _decision(persona, bound(True)) == _decision(persona, bound(False))


def test_count_star_allowed_under_measure_allow_list():
    """COUNT(*) binds to the synthetic __row_count measure, which has no
    ``id`` and references no modeled measure. A persona measure allow list
    must neither crash (live 500 found during B1 verification: business
    persona + ``SELECT region_code, count(*)`` raised AttributeError) nor
    block it."""
    allowed = make_measure("revenue")
    row_count = types.SimpleNamespace(
        name="__row_count", default_agg="count", is_additive=True,
        source_column_id=None,
    )
    bound = make_bound_query(dimensions=[], measures=[allowed, row_count])

    enforce_persona(_persona(measure_ids=[str(allowed.id)]), bound)  # must not raise


def test_count_star_survives_star_narrowing():
    """Star narrowing keeps the synthetic row-count measure."""
    allowed = make_measure("revenue")
    blocked = make_measure("cost")
    row_count = types.SimpleNamespace(
        name="__row_count", default_agg="count", is_additive=True,
        source_column_id=None,
    )
    bound = make_bound_query(
        dimensions=[], measures=[allowed, blocked, row_count], select_star=True,
    )

    enforce_persona(_persona(measure_ids=[str(allowed.id)]), bound)

    names = [m.name for m in bound.resolved_measures]
    assert "revenue" in names
    assert "__row_count" in names
    assert "cost" not in names


def test_f008_01_bare_select_of_hidden_measure_as_dimension_is_403():
    """F-008-01: binder wraps ``SELECT fee_amount`` as a virtual dimension
    whose id is the measure id. The measure allow-list must 403 it.
    """
    fee = make_measure("fee_amount")
    fee.is_measure_as_dimension = True
    allowed = make_measure("revenue")
    bound = make_bound_query(dimensions=[fee], measures=[], select_star=False)

    with pytest.raises(HTTPException) as exc:
        enforce_persona(_persona(measure_ids=[str(allowed.id)]), bound)

    assert exc.value.status_code == 403
    assert exc.value.detail["error_code"] == "OBJECT_NOT_AVAILABLE"


def test_a_measure_read_as_a_plain_column_is_judged_by_the_measure_list_only():
    """The detail rows of a drill-through list the measure's own value as a
    plain column. That column is a measure: a persona's dimension list does
    not decide it (it used to refuse every such query for a persona that has
    a dimension list), and the measure list still does."""
    fee = make_measure("fee_amount")
    fee.is_measure_as_dimension = True
    region = make_dimension("region")
    other = make_dimension("city")

    def bound():
        b = make_bound_query(dimensions=[region, fee], measures=[], select_star=False)
        b.logical_query.order_by = [("fee_amount", "desc")]
        return b

    # A dimension list alone, and with a measure list that holds the measure.
    enforce_persona(_persona(dimension_ids=[str(region.id)]), bound())
    enforce_persona(
        _persona(dimension_ids=[str(region.id)], measure_ids=[str(fee.id)]), bound(),
    )
    # The measure list still refuses a measure outside it.
    with pytest.raises(HTTPException) as denied:
        enforce_persona(
            _persona(
                dimension_ids=[str(region.id)],
                measure_ids=[str(make_measure("revenue").id)],
            ),
            bound(),
        )
    assert denied.value.status_code == 403
    # And the dimension list still refuses a dimension outside it.
    with pytest.raises(HTTPException) as denied:
        enforce_persona(_persona(dimension_ids=[str(other.id)]), bound())
    assert denied.value.status_code == 403


def test_f008_01_star_drops_hidden_measure_as_dimension():
    """F-008-01: SELECT * silently drops the virtual measure-dimension."""
    fee = make_measure("fee_amount")
    fee.is_measure_as_dimension = True
    region = make_dimension("region")
    allowed = make_measure("revenue")
    bound = make_bound_query(
        dimensions=[fee, region], measures=[allowed], select_star=True,
    )

    enforce_persona(_persona(measure_ids=[str(allowed.id)]), bound)

    names = [d.name for d in bound.resolved_dimensions]
    assert "fee_amount" not in names
    assert "region" in names
    assert bound.persona_narrowed_star is True


def test_f008_01_sum_of_excluded_measure_is_403():
    """F-008-01: SUM(hidden_measure) is 403 when the measure is not on the allow-list."""
    measure = make_measure("fee_amount")
    bound = make_bound_query(dimensions=[], measures=[measure])
    with pytest.raises(HTTPException) as exc:
        enforce_persona(_persona(measure_ids=[str(uuid.uuid4())]), bound)
    assert exc.value.status_code == 403
    assert exc.value.detail["error_code"] == "OBJECT_NOT_AVAILABLE"


def test_bug_11238_dimension_sharing_a_column_with_an_unlisted_measure_stays_available():
    """Bug-11238: the persona's model is its own lists. A dimension is not
    refused because a measure outside the measure list reads the same column
    (a distinct count of merchants does not take the merchant dimension away).
    """
    col_id = uuid.uuid4()
    merchant = make_dimension("merchant")
    merchant.source_column_id = col_id
    merchant_count = make_measure("merchant_count")
    merchant_count.source_column_id = col_id
    amount = make_measure("amount")
    bound = make_bound_query(dimensions=[merchant], measures=[amount], select_star=False)
    enforce_persona(
        _persona(measure_ids=[str(amount.id)], dimension_ids=[str(merchant.id)]), bound,
    )
    enforce_persona(_persona(measure_ids=[str(amount.id)]), bound)
    assert bound.resolved_dimensions == [merchant]
    # The unlisted measure itself is still refused.
    with pytest.raises(HTTPException):
        enforce_persona(
            _persona(measure_ids=[str(amount.id)]),
            make_bound_query(dimensions=[merchant], measures=[merchant_count], select_star=False),
        )


# ---------------------------------------------------------------------------
# Bug-10461: the dimension allow-list covers every binding role of a
# dimension — inside an aggregate, in a filter, in ORDER BY — not only the
# projection. A dimension read inside an aggregate is bound as a query-only
# measure carrying the dimension id; it is gated as the dimension it is.
# ---------------------------------------------------------------------------


def _dimension_read(dim):
    """The binder's shape for ``COUNT(DISTINCT dim)`` / ``CASE WHEN dim ...``."""
    return types.SimpleNamespace(
        id=dim.id, name=dim.name, is_query_only=True,
        default_agg="count_distinct", is_additive=False,
        source_column_id=getattr(dim, "source_column_id", None),
        user_defined_attribute_id=None,
    )


def _region_and_product():
    return make_dimension("region"), make_dimension("product")


def test_bug_10461_count_distinct_of_disallowed_dimension_is_403():
    region, product = _region_and_product()
    bound = make_bound_query(
        dimensions=[], measures=[_dimension_read(region)], all_dimensions=[region, product],
    )
    with pytest.raises(HTTPException) as exc:
        enforce_persona(_persona(dimension_ids=[str(product.id)]), bound)
    assert exc.value.status_code == 403
    assert exc.value.detail["error_code"] == "OBJECT_NOT_AVAILABLE"


def test_bug_10461_case_when_over_disallowed_dimension_is_403():
    """SUM(CASE WHEN region = 'EMEA' THEN amount END): amount is allowed,
    region is a value oracle and is not."""
    region, product = _region_and_product()
    amount = make_measure("amount")
    bound = make_bound_query(
        dimensions=[], measures=[amount, _dimension_read(region)],
        all_dimensions=[region, product],
    )
    bound.has_passthrough_expressions = True
    with pytest.raises(HTTPException) as exc:
        enforce_persona(
            _persona(measure_ids=[str(amount.id)], dimension_ids=[str(product.id)]),
            bound,
        )
    assert exc.value.status_code == 403


def test_bug_10461_count_distinct_of_allowed_dimension_passes_measure_allow_list():
    """A measure allow-list must not refuse COUNT(DISTINCT <allowed dim>)."""
    region, _ = _region_and_product()
    amount = make_measure("amount")
    bound = make_bound_query(
        dimensions=[], measures=[amount, _dimension_read(region)], all_dimensions=[region],
    )
    enforce_persona(_persona(measure_ids=[str(amount.id)]), bound)
    enforce_persona(
        _persona(measure_ids=[str(amount.id)], dimension_ids=[str(region.id)]), bound,
    )


def test_bug_10461_filter_on_disallowed_dimension_is_403():
    region, product = _region_and_product()
    amount = make_measure("amount")
    bound = make_bound_query(
        dimensions=[product], measures=[amount],
        filters=[LogicalFilter(dimension_name="region", operator="eq", value="EMEA")],
        all_dimensions=[region],
    )
    with pytest.raises(HTTPException) as exc:
        enforce_persona(_persona(dimension_ids=[str(product.id)]), bound)
    assert exc.value.status_code == 403


def test_bug_10461_filter_on_disallowed_dimension_refuses_even_select_star():
    """A star projection narrows; a filter cannot be narrowed away."""
    region, product = _region_and_product()
    bound = make_bound_query(
        dimensions=[region, product], measures=[], select_star=True,
        filters=[LogicalFilter(dimension_name="region", operator="eq", value="EMEA")],
    )
    with pytest.raises(HTTPException):
        enforce_persona(_persona(dimension_ids=[str(product.id)]), bound)


def test_bug_10461_raw_where_reference_to_disallowed_dimension_is_403():
    region, product = _region_and_product()
    bound = make_bound_query(
        dimensions=[product], measures=[], all_dimensions=[region],
    )
    bound.where_referenced_dimensions = {"region"}
    with pytest.raises(HTTPException):
        enforce_persona(_persona(dimension_ids=[str(product.id)]), bound)


def test_bug_10461_order_by_disallowed_dimension_is_403():
    region, product = _region_and_product()
    bound = make_bound_query(
        dimensions=[product], measures=[], order_by=[("region", "asc")],
        all_dimensions=[region],
    )
    with pytest.raises(HTTPException):
        enforce_persona(_persona(dimension_ids=[str(product.id)]), bound)


def test_bug_10461_order_by_select_alias_and_measure_pass():
    """ORDER BY an aggregate's alias or a selected measure is not a dimension read."""
    region, product = _region_and_product()
    amount = make_measure("amount")
    bound = make_bound_query(
        dimensions=[product], measures=[amount],
        order_by=[("region", "desc"), ("amount", "asc")], all_dimensions=[region],
    )
    bound.logical_query.order_by_alias_names = {"region"}
    enforce_persona(_persona(dimension_ids=[str(product.id)]), bound)


def test_bug_10461_hidden_dimension_filter_judged_by_looked_up_identity():
    """A hidden dimension is absent from the visible map; the gate judges it
    by the identity looked up by name (enforce_persona_gate supplies it)."""
    region, product = _region_and_product()
    bound = make_bound_query(
        dimensions=[product], measures=[],
        filters=[LogicalFilter(dimension_name="region", operator="eq", value="EMEA")],
    )
    persona = _persona(dimension_ids=[str(product.id)])
    with pytest.raises(HTTPException):
        enforce_persona(persona, bound, referenced_dimensions_by_name={"region": region})
    allowed = _persona(dimension_ids=[str(product.id), str(region.id)])
    enforce_persona(allowed, bound, referenced_dimensions_by_name={"region": region})


def test_bug_10461_allowed_filter_order_and_count_distinct_pass():
    region, product = _region_and_product()
    amount = make_measure("amount")
    bound = make_bound_query(
        dimensions=[product], measures=[amount, _dimension_read(region)],
        filters=[LogicalFilter(dimension_name="region", operator="eq", value="EMEA")],
        order_by=[("region", "asc")], all_dimensions=[region],
    )
    enforce_persona(
        _persona(measure_ids=[str(amount.id)],
                 dimension_ids=[str(product.id), str(region.id)]),
        bound,
    )


# ---------------------------------------------------------------------------
# Bug-10648: a calculated field (UDA-backed or calculated dimension, UDA-backed
# measure) is an ordinary field. Its own restriction is its allow-list
# membership: left out, it is unusable in every position; listed, it serves.
# ---------------------------------------------------------------------------


def _calculated_dimension(kind):
    dim = make_dimension("salary_band")
    dim.source_column_id = None
    dim.user_defined_attribute_id = "uda-salary-band" if kind == "uda" else None
    dim.calc_expression = "CASE WHEN salary > 1 THEN 'a' END" if kind == "calc" else None
    return dim


def _calculated_field_bound(dim, use):
    region = make_dimension("region")
    read = _dimension_read(dim)
    read.user_defined_attribute_id = dim.user_defined_attribute_id
    return region, make_bound_query(
        dimensions=[dim, region] if use in ("select", "star") else [region],
        measures=[read] if use == "aggregate" else [],
        select_star=use == "star",
        filters=(
            [LogicalFilter(dimension_name="salary_band", operator="eq", value="a")]
            if use == "filter" else None
        ),
        order_by=[("salary_band", "asc")] if use == "order_by" else None,
        all_dimensions=[dim, region],
    )


@pytest.mark.parametrize("kind", ["uda", "calc"])
@pytest.mark.parametrize("use", ["select", "filter", "order_by", "aggregate"])
def test_calculated_field_left_out_of_allow_list_is_unusable(kind, use):
    dim = _calculated_dimension(kind)
    region, bound = _calculated_field_bound(dim, use)
    with pytest.raises(HTTPException) as exc:
        enforce_persona(_persona(dimension_ids=[str(region.id)]), bound)
    assert exc.value.status_code == 403
    enforce_persona(_persona(dimension_ids=[str(region.id), str(dim.id)]), bound)


@pytest.mark.parametrize("kind", ["uda", "calc"])
def test_calculated_field_left_out_of_allow_list_leaves_star(kind):
    dim = _calculated_dimension(kind)
    region, bound = _calculated_field_bound(dim, "star")
    enforce_persona(_persona(dimension_ids=[str(region.id)]), bound)
    assert [d.name for d in bound.resolved_dimensions] == ["region"]


def test_uda_measure_left_out_of_allow_list_is_unusable():
    amount, band_total = make_measure("amount"), make_measure("band_total")
    band_total.user_defined_attribute_id = "uda-salary-band"
    bound = make_bound_query(dimensions=[], measures=[band_total])
    with pytest.raises(HTTPException):
        enforce_persona(_persona(measure_ids=[str(amount.id)]), bound)
    enforce_persona(_persona(measure_ids=[str(band_total.id)]), bound)


def test_bug_10461_filter_on_disallowed_hierarchy_level_is_403():
    from conftest import make_hierarchy_dimension
    level = make_hierarchy_dimension("year", hierarchy_id="h-date")
    product = make_dimension("product")
    bound = make_bound_query(
        dimensions=[product], measures=[],
        filters=[LogicalFilter(dimension_name="year", operator="eq", value=2024)],
        all_dimensions=[level],
    )
    with pytest.raises(HTTPException):
        enforce_persona(_persona(hierarchy_ids=["h-other"]), bound)
    enforce_persona(_persona(hierarchy_ids=["h-date"]), bound)


def _level_on(column_id: str, *, hierarchy_id: str = "h-geo", name: str = "area"):
    from conftest import make_hierarchy_dimension
    level = make_hierarchy_dimension(name, hierarchy_id=hierarchy_id)
    level.source_column_id = column_id
    level.user_defined_attribute_id = None
    return level


@pytest.mark.parametrize("role", ["select", "aggregate", "where", "order_by"])
def test_bug_10523_level_outside_dimension_allow_list_is_403_with_empty_hierarchy_list(role):
    """Bug-10523 (owner decision A): the dimension allow-list governs hierarchy
    levels too. With no hierarchy listed, a level whose key attribute backs no
    included dimension is refused in every role, as the web UI hides it."""
    level = _level_on("col-area")
    product = make_dimension("product")
    amount = make_measure("amount")
    kwargs: dict = {"dimensions": [product], "measures": [amount], "all_dimensions": [level]}
    if role == "select":
        kwargs["dimensions"] = [product, level]
    elif role == "aggregate":
        kwargs["measures"] = [amount, _dimension_read(level)]
    elif role == "where":
        kwargs["filters"] = [LogicalFilter(dimension_name="area", operator="eq", value="EMEA")]
    else:
        kwargs["order_by"] = [("area", "asc")]
    bound = make_bound_query(**kwargs)
    persona = _persona(dimension_ids=[str(product.id)])
    with pytest.raises(HTTPException) as exc:
        enforce_persona(
            persona, bound, excluded_level_attrs=set(), included_level_attrs=set(),
        )
    assert exc.value.status_code == 403
    # The level's attribute backs an included dimension: visible.
    enforce_persona(
        persona, make_bound_query(**kwargs),
        excluded_level_attrs=set(), included_level_attrs={"col-area"},
    )
    # An explicitly listed hierarchy grants its levels.
    enforce_persona(
        _persona(dimension_ids=[str(product.id)], hierarchy_ids=["h-geo"]),
        make_bound_query(**kwargs),
        excluded_level_attrs=set(), included_level_attrs=set(),
    )


def test_bug_10523_star_drops_level_outside_dimension_allow_list():
    level = _level_on("col-area")
    product = make_dimension("product")
    bound = make_bound_query(dimensions=[product, level], measures=[], select_star=True)
    enforce_persona(
        _persona(dimension_ids=[str(product.id)]), bound,
        excluded_level_attrs=set(), included_level_attrs=set(),
    )
    assert [d.name for d in bound.resolved_dimensions] == ["product"]


@pytest.mark.asyncio
async def test_bug_10523_gate_wires_included_level_attributes(monkeypatch):
    """The DB lookup behind enforce_persona_gate supplies the included
    attribute set: a level keyed on an included dimension's column passes; a
    level keyed on an excluded dimension's column, or on a column no dimension
    exposes, is refused."""
    from src.security import persona_gate as gate

    product = make_dimension("product")

    class _Result:
        def all(self):
            return [(product.id, "col-product", None), ("dim-region", "col-region", None)]

    class _DimDB:
        async def execute(self, *_a, **_k):
            return _Result()

    async def _no_refs(*_a, **_k):
        return {}

    monkeypatch.setattr(gate, "_get_unlisted_referenced_dimensions", _no_refs)
    persona = _persona(dimension_ids=[str(product.id)])

    async def _run(level):
        bound = _undeployed(
            make_bound_query(dimensions=[level], measures=[], select_star=False)
        )
        await enforce_persona_gate(_DimDB(), persona=persona, model_id="model-1", bound=bound)

    await _run(_level_on("col-product", name="product_level"))
    for column in ("col-region", "col-unmodelled"):
        with pytest.raises(HTTPException) as exc:
            await _run(_level_on(column))
        assert exc.value.status_code == 403


# ---------------------------------------------------------------------------
# Bug-10564: the gate's lookups read the DEPLOYED snapshot, not draft rows
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["healthy", "missing", "unavailable", "cancelled"])
async def test_metadata_backing_lookup_outcomes_bug9269(outcome):
    import asyncio
    from sqlalchemy.exc import OperationalError
    from unittest.mock import AsyncMock, MagicMock

    product = make_dimension("product")
    persona = _persona(dimension_ids=[str(product.id)])
    bound = _undeployed(make_bound_query(
        dimensions=[_level_on("col-product", name="product_level")],
        measures=[], select_star=False,
    ))
    result = MagicMock()
    result.all.return_value = [(product.id, "col-product", None)] if outcome == "healthy" else []
    db = types.SimpleNamespace(execute=AsyncMock(return_value=result))
    if outcome == "unavailable":
        db.execute.side_effect = OperationalError("hidden-column", {}, Exception("secret"))
    elif outcome == "cancelled":
        db.execute.side_effect = asyncio.CancelledError()
    if outcome == "healthy":
        await enforce_persona_gate(db, persona=persona, model_id="model-1", bound=bound)
    elif outcome == "cancelled":
        with pytest.raises(asyncio.CancelledError):
            await enforce_persona_gate(db, persona=persona, model_id="model-1", bound=bound)
    else:
        with pytest.raises(HTTPException) as error:
            await enforce_persona_gate(db, persona=persona, model_id="model-1", bound=bound)
        assert error.value.status_code == (503 if outcome == "unavailable" else 403)
        assert error.value.detail["error_code"] == (
            "PERSONA_ASSIGNMENT_UNAVAILABLE" if outcome == "unavailable" else "OBJECT_NOT_AVAILABLE"
        )
        assert "secret" not in str(error.value.detail)
        assert "hidden-column" not in str(error.value.detail)


class _DraftDB:
    """A session whose live rows describe an undeployed DRAFT edit. Any read
    is recorded; the deployed-model gate must not need one."""

    def __init__(self, rows):
        self.rows = rows
        self.reads = 0

    async def execute(self, *_a, **_k):
        self.reads += 1
        rows = self.rows

        class _R:
            def all(self):
                return rows

            def scalars(self):
                return types.SimpleNamespace(all=lambda: [])

        return _R()


def _deployed(bound, *, dimensions=(), measures=(), columns_by_id=None):
    bound.deployed_shape = types.SimpleNamespace(
        dimensions=list(dimensions),
        measures=list(measures),
        columns_by_id=dict(columns_by_id or {}),
    )
    return bound


@pytest.mark.asyncio
async def test_bug_10564_level_scope_follows_the_deployed_snapshot():
    """Deployed: ``product`` is keyed on ``col-product``. Draft (not deployed):
    the modeller re-pointed it to ``col-region``. A level keyed on
    ``col-product`` is visible to a persona that includes ``product``; reading
    the draft rows refused it (and allowed the ``col-region`` level)."""
    product = make_dimension("product")
    product.source_column_id = "col-product"
    product.user_defined_attribute_id = None
    draft = _DraftDB([(product.id, "col-region", None)])
    persona = _persona(dimension_ids=[str(product.id)])

    ok = _deployed(
        make_bound_query(
            dimensions=[_level_on("col-product", name="lvl")], measures=[],
        ),
        dimensions=[product],
    )
    await enforce_persona_gate(draft, persona=persona, model_id="model-1", bound=ok)

    refused = _deployed(
        make_bound_query(dimensions=[_level_on("col-region")], measures=[]),
        dimensions=[product],
    )
    with pytest.raises(HTTPException) as exc:
        await enforce_persona_gate(
            draft, persona=persona, model_id="model-1", bound=refused,
        )
    assert exc.value.status_code == 403
    assert draft.reads == 0


@pytest.mark.asyncio
async def test_bug_10564_filter_dimension_resolves_from_the_deployed_snapshot():
    """A WHERE-only dimension the projection does not carry is looked up by
    name in the deployed snapshot. Deployed ``secret`` is outside the allow
    list, so the filter refuses the query; the draft lookup found nothing and
    skipped the check."""
    product = make_dimension("product")
    secret = make_dimension("secret")
    draft = _DraftDB([])
    persona = _persona(dimension_ids=[str(product.id)])
    bound = _deployed(
        make_bound_query(dimensions=[product], measures=[]),
        dimensions=[product, secret],
    )
    bound.where_referenced_dimensions = {"secret"}

    with pytest.raises(HTTPException) as exc:
        await enforce_persona_gate(
            draft, persona=persona, model_id="model-1", bound=bound,
        )
    assert exc.value.status_code == 403
    assert draft.reads == 0


@pytest.mark.asyncio
async def test_bug_10564_deployed_model_without_a_shape_fails_closed():
    """A deployed model whose bound query lost its snapshot is refused rather
    than judged from live rows."""
    product = make_dimension("product")
    draft = _DraftDB([(product.id, "col-product", None)])
    persona = _persona(dimension_ids=[str(product.id)])
    bound = make_bound_query(dimensions=[product], measures=[])
    assert bound.model.deployed_version_id is not None

    with pytest.raises(HTTPException) as exc:
        await enforce_persona_gate(
            draft, persona=persona, model_id="model-1", bound=bound,
        )
    assert exc.value.status_code == 403
    assert exc.value.detail["error_code"] == "OBJECT_NOT_AVAILABLE"
    assert draft.reads == 0


@pytest.mark.parametrize('calculation', [
    'pg_sleep(1)', "set_config('application_name', 'changed', false)",
    "nextval('report_sequence')", 'public.sqrt(total)', 'total::custom_type',
    "CAST('pg_sleep(1)' AS regprocedure)",
    'ARRAY[pg_sleep(1)]',
])
@pytest.mark.parametrize('position', ['select', 'where', 'order', 'nested', 'inner'])
def test_completed_model_exemption_rejects_unsafe_calculations(calculation, position):
    """F3 / Bug-12321: reject every execution position, including the inner read."""
    from src.parsing.sql_parser import parse_sql_to_ir
    from src.rewrite.model_scope import completed_model_derivation

    inner = 'SELECT SUM(amount) AS total FROM test_model'
    statements = {
        'select': f'SELECT {calculation} FROM ({inner}) AS completed',
        'where': f'SELECT total FROM ({inner}) AS completed WHERE {calculation} IS NULL',
        'order': f'SELECT total FROM ({inner}) AS completed ORDER BY {calculation}',
        'nested': f'SELECT total FROM (SELECT total, {calculation} AS value FROM ({inner}) AS completed) AS derived',
        'inner': f'SELECT total FROM (SELECT SUM(amount) AS total, {calculation} AS value FROM test_model) AS completed',
    }
    query = parse_sql_to_ir(statements[position], 'model-1')
    model = types.SimpleNamespace(id='model-1', slug='test_model')
    assert completed_model_derivation(query, model) is None


@pytest.mark.parametrize('calculation', [
    'SQRT(total)', 'ROUND(POWER(total, 2), 1)',
    'CASE WHEN total > 0 THEN COALESCE(SQRT(total), 0) ELSE NULL END',
    'CAST(total AS NUMERIC(18, 2))', 'RANDOM() * total', 'DIV(total, 2)',
    'WIDTH_BUCKET(total, ARRAY[0,10,100])',
    "COALESCE(NULLIF(TRIM(CAST(total AS TEXT), ' '), ''), '(blank)')",
])
def test_completed_model_exemption_preserves_approved_calculations(calculation):
    from src.parsing.sql_parser import parse_sql_to_ir
    from src.rewrite.model_scope import completed_model_derivation

    query = parse_sql_to_ir(f'SELECT {calculation} FROM (SELECT SUM(amount) AS total FROM test_model) AS completed', 'model-1')
    model = types.SimpleNamespace(id='model-1', slug='test_model')
    assert completed_model_derivation(query, model) is not None
