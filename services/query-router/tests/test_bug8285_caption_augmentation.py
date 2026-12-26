"""Bug-8285: /execute member-caption projection (PRODUCER half).

The XMLA gateway sends ``ExecuteRequest.caption_dimensions``.
``_augment_execute_with_caption_columns`` must, for each such dimension that
actually resolved AND keys a hierarchy level with a declared display attribute
(owner decision 2026-10-01, Bug-10627), append a companion ``<dim>__caption``
resolved dimension + passthrough SELECT so the source rewriter projects
``<display_col> AS "<dim>__caption"``. A flat dimension's ``display_column_id``
never pairs a caption. The gateway consumer
(``mdx_execute._normalize_member_captions``) then renders UName=key,
Caption=display.

These tests pin the producer contract at the augmentation boundary (no live DB):
the alias name, that the level's display attribute drives the synthetic
dimension, and that un-requested / display-less dimensions are left untouched.
The alias suffix MUST stay ``__caption`` to match the gateway consumer end to end.
"""
from types import SimpleNamespace

import pytest

from src.api import routes


_MODEL_ID = "model-1"


class _FakeDB:
    """Minimal async DB whose ``get`` returns a ModelColumn-like object for any
    display column id (or None for a missing id passed in ``missing``)."""

    def __init__(self, missing: set | None = None):
        self._missing = missing or set()

    async def get(self, _model, ident):
        if ident in self._missing:
            return None
        return SimpleNamespace(id=ident, column_name="product_name")

    async def scalar(self, stmt):
        """The id of a display column that exists in the bound model."""
        params = stmt.compile().params
        assert params["model_id_1"] == _MODEL_ID
        return None if params["id_1"] in self._missing else params["id_1"]


def _level(key_column_id, display_ids, level_id="lvl-1"):
    return {
        "id": level_id,
        "name": "Level",
        "ordinal": 0,
        "key_attribute_id": key_column_id,
        "key_attribute_source": "physical_column",
        "attributes": [
            {"attribute_id": d, "attribute_source": "physical_column", "role": "display"}
            for d in display_ids
        ],
    }


def _bound(dims, grain=None):
    # The execute pivot path always carries a GROUP BY; the augmentation only
    # captions dimensions that are in ``grain`` (so the display column can be
    # added to GROUP BY without faulting). Default the grain to the dim names.
    # Each dim built with ``level_display`` gets a deployed hierarchy level keyed
    # on its own column whose display attribute is that column.
    grain = grain if grain is not None else [d.name for d in dims]
    levels = [
        _level(d.source_column_id, [d.level_display], level_id=f"lvl-{d.name}")
        for d in dims if getattr(d, "level_display", None) is not None
    ]
    return SimpleNamespace(
        model=SimpleNamespace(id=_MODEL_ID),
        resolved_dimensions=list(dims),
        resolved_dimensions_by_name={d.name: d for d in dims},
        completed_model_derivation=False,
        logical_query=SimpleNamespace(
            select_expressions=[], grain=list(grain), has_complex_sql=False,
        ),
        deployed_shape=SimpleNamespace(
            columns_by_id={},
            hierarchy_rows=[{"id": "h1", "name": "H", "levels": levels}],
        ),
    )


def _dim(name, display_column_id=None, *, flat_display_column_id=None):
    """A dimension keyed on ``key-<name>``. ``display_column_id`` is the display
    attribute of the hierarchy level it keys; ``flat_display_column_id`` is the
    retired flat-dimension display column (must be ignored)."""
    return SimpleNamespace(
        name=name, source_column_id=f"key-{name}", user_defined_attribute_id=None,
        display_column_id=flat_display_column_id, level_display=display_column_id,
    )


@pytest.mark.asyncio
async def test_augment_projects_caption_column_for_requested_dim():
    bound = _bound([_dim("product_code", display_column_id="disp-1")])
    added = await routes._augment_execute_with_caption_columns(
        bound, _FakeDB(), ["product_code"]
    )
    assert added == ["product_code__caption"]
    # A synthetic resolved dimension named "<dim>__caption" was appended, bound
    # to the DISPLAY column so the rewriter selects it (and GROUP BYs it).
    caption_dims = [
        d for d in bound.resolved_dimensions if d.name == "product_code__caption"
    ]
    assert len(caption_dims) == 1
    assert caption_dims[0].source_column_id == "disp-1"
    assert bound.resolved_dimensions_by_name["product_code__caption"] is caption_dims[0]
    # A passthrough SELECT expression carries the same alias so the column is a
    # standalone SELECT item, not GROUP-BY-only.
    ses = bound.logical_query.select_expressions
    assert len(ses) == 1
    assert ses[0].classification == "passthrough"
    assert ses[0].raw_text == '"product_code__caption"'
    assert ses[0].alias == "product_code__caption"
    assert ses[0].inner_column == "product_code__caption"
    # CRITICAL: the alias must ALSO be in grain so the source rewriter emits it
    # into GROUP BY. Omitting this makes the display an ungrouped column under a
    # GROUP BY -> hard source-DB error (Bug-8285 review finding 1).
    assert "product_code__caption" in bound.logical_query.grain
    # Bug-10652: the caption pairing is published as metadata on the execute
    # response, so the gateway never infers it from the "__caption" suffix.
    assert routes._execute_caption_columns(
        bound, ["product_code", "product_code__caption", "amount"],
    ) == {"product_code": "product_code__caption"}
    assert routes._execute_caption_columns(bound, ["product_code", "amount"]) is None


@pytest.mark.asyncio
async def test_dim_not_in_grain_is_skipped():
    # product_code declares a display column and is requested, but it is NOT part
    # of the query's GROUP BY grain — projecting a grouped caption would fault or
    # multiply rows, so it must be skipped.
    bound = _bound(
        [_dim("product_code", display_column_id="disp-1")], grain=["other_dim"]
    )
    added = await routes._augment_execute_with_caption_columns(
        bound, _FakeDB(), ["product_code"]
    )
    assert added == []
    assert bound.logical_query.select_expressions == []


@pytest.mark.asyncio
async def test_no_group_by_grain_is_noop():
    bound = _bound([_dim("product_code", display_column_id="disp-1")], grain=[])
    added = await routes._augment_execute_with_caption_columns(
        bound, _FakeDB(), ["product_code"]
    )
    assert added == []


@pytest.mark.asyncio
async def test_alias_suffix_matches_gateway_consumer_contract():
    """The projected alias MUST be ``<dim>__caption`` — the exact column name the
    gateway consumer builds (mdx_execute._member_caption_col). If this drifts the
    caption column is never matched and the pivot silently shows raw keys."""
    bound = _bound([_dim("region_code", display_column_id="disp-9")])
    added = await routes._augment_execute_with_caption_columns(
        bound, _FakeDB(), ["region_code"]
    )
    assert added == ["region_code" + routes._EXECUTE_CAPTION_SUFFIX]
    assert routes._EXECUTE_CAPTION_SUFFIX == "__caption"


@pytest.mark.asyncio
async def test_dim_without_display_column_is_skipped():
    bound = _bound([_dim("product_code", display_column_id=None)])
    added = await routes._augment_execute_with_caption_columns(
        bound, _FakeDB(), ["product_code"]
    )
    assert added == []
    assert bound.logical_query.select_expressions == []


@pytest.mark.asyncio
async def test_dim_not_requested_is_skipped():
    bound = _bound([_dim("product_code", display_column_id="disp-1")])
    # product_code declares a display column but is NOT in caption_dimensions.
    added = await routes._augment_execute_with_caption_columns(
        bound, _FakeDB(), ["some_other_dim"]
    )
    assert added == []


@pytest.mark.asyncio
async def test_missing_display_column_row_is_skipped():
    bound = _bound([_dim("product_code", display_column_id="disp-gone")])
    added = await routes._augment_execute_with_caption_columns(
        bound, _FakeDB(missing={"disp-gone"}), ["product_code"]
    )
    assert added == []


@pytest.mark.asyncio
async def test_no_signal_is_noop():
    bound = _bound([_dim("product_code", display_column_id="disp-1")])
    added = await routes._augment_execute_with_caption_columns(bound, _FakeDB(), None)
    assert added == []
    assert bound.logical_query.select_expressions == []


# ---------------------------------------------------------------------------
# Bug-10572: the display column is checked against the DEPLOYED snapshot the
# query is bound to, not the live draft row.
# ---------------------------------------------------------------------------


def _deployed(bound, column_ids):
    bound.deployed_shape.columns_by_id = {
        str(c): SimpleNamespace(id=c) for c in column_ids
    }
    return bound


@pytest.mark.asyncio
async def test_caption_kept_when_display_column_deleted_only_in_draft_bug10572():
    bound = _deployed(_bound([_dim("product_code", display_column_id="disp-1")]), ["disp-1"])
    added = await routes._augment_execute_with_caption_columns(
        bound, _FakeDB(missing={"disp-1"}), ["product_code"]
    )
    assert added == ["product_code__caption"]


@pytest.mark.asyncio
async def test_caption_skipped_when_display_column_absent_from_deployment_bug10572():
    bound = _deployed(_bound([_dim("product_code", display_column_id="disp-1")]), ["other-col"])
    added = await routes._augment_execute_with_caption_columns(
        bound, _FakeDB(), ["product_code"]
    )
    assert added == []


@pytest.mark.asyncio
@pytest.mark.parametrize("surface", ["execute", "discover"])
@pytest.mark.parametrize("display_scope", [None, frozenset(), frozenset({"display"})])
async def test_optional_caption_uses_the_bound_persona_display_surface(surface, display_scope):
    key_dim = _dim("product_code", display_column_id="display")
    bound = _deployed(_bound([key_dim]), ["display"])
    bound.persona_display_surface = display_scope
    persona = SimpleNamespace(id="persona-1")
    allowed = display_scope == frozenset({"display"})
    db = _FakeDB()

    if surface == "execute":
        aliases = await routes._augment_execute_with_caption_columns(
            bound, db, ["product_code"], persona=persona,
        )
        assert aliases == (["product_code__caption"] if allowed else [])
    else:
        alias = await routes._augment_discover_with_display_column(bound, db, persona=persona)
        assert alias == (routes._DISCOVER_DISPLAY_ALIAS if allowed else None)

    expected_columns = [key_dim.source_column_id] + (["display"] if allowed else [])
    assert [dim.source_column_id for dim in bound.resolved_dimensions] == expected_columns


# ---------------------------------------------------------------------------
# Bug-10627 (owner decision 2026-10-01): captions only on hierarchy levels.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_flat_dimension_display_column_is_never_a_caption():
    bound = _bound([_dim("product_code", flat_display_column_id="disp-1")])
    added = await routes._augment_execute_with_caption_columns(
        bound, _FakeDB(), ["product_code"]
    )
    assert added == []
    assert bound.logical_query.grain == ["product_code"]
    assert [d.name for d in bound.resolved_dimensions] == ["product_code"]


@pytest.mark.asyncio
async def test_level_display_attribute_wins_over_a_flat_display_column():
    bound = _bound([_dim("product_code", "disp-level", flat_display_column_id="disp-flat")])
    added = await routes._augment_execute_with_caption_columns(
        bound, _FakeDB(), ["product_code"]
    )
    assert added == ["product_code__caption"]
    assert bound.resolved_dimensions[-1].source_column_id == "disp-level"


@pytest.mark.asyncio
async def test_levels_that_disagree_on_the_display_attribute_give_no_caption():
    dim = _dim("product_code")
    bound = _bound([dim])
    bound.deployed_shape.hierarchy_rows = [
        {"id": "h1", "levels": [_level("key-product_code", ["disp-a"], "l1")]},
        {"id": "h2", "levels": [_level("key-product_code", ["disp-b"], "l2")]},
    ]
    added = await routes._augment_execute_with_caption_columns(
        bound, _FakeDB(), ["product_code"]
    )
    assert added == []


@pytest.mark.asyncio
async def test_hierarchy_level_dimension_uses_its_own_level():
    dim = SimpleNamespace(
        name="Product.Code", source_column_id="key-code",
        user_defined_attribute_id=None, hierarchy_level_id="l2",
    )
    bound = _bound([dim])
    bound.deployed_shape.hierarchy_rows = [
        {"id": "h1", "levels": [_level("key-code", ["disp-a"], "l1")]},
        {"id": "h2", "levels": [_level("key-code", ["disp-b"], "l2")]},
    ]
    added = await routes._augment_execute_with_caption_columns(
        bound, _FakeDB(), ["Product.Code"]
    )
    assert added == ["Product.Code__caption"]
    assert bound.resolved_dimensions[-1].source_column_id == "disp-b"


@pytest.mark.asyncio
async def test_filter_role_attribute_is_not_a_caption():
    dim = _dim("product_code")
    bound = _bound([dim])
    level = _level("key-product_code", [], "l1")
    level["attributes"] = [{"attribute_id": "disp-1", "attribute_source": "physical_column", "role": "filter"}]
    bound.deployed_shape.hierarchy_rows = [{"id": "h1", "levels": [level]}]
    added = await routes._augment_execute_with_caption_columns(
        bound, _FakeDB(), ["product_code"]
    )
    assert added == []


@pytest.mark.asyncio
async def test_no_deployed_hierarchies_gives_no_caption():
    bound = _bound([_dim("product_code", "disp-1")])
    bound.deployed_shape = None
    added = await routes._augment_execute_with_caption_columns(
        bound, _FakeDB(), ["product_code"]
    )
    assert added == []


@pytest.mark.asyncio
async def test_caption_alias_never_takes_the_name_of_a_projected_measure():
    """Bug-11538: a measure named ``product_code__caption`` keeps its column; the
    caption gets a unique alias and the pairing is published by that alias."""
    from src.ir.logical_query import SelectExpression

    bound = _bound([_dim("product_code", display_column_id="disp-1")])
    measure = SelectExpression(
        raw_text='SUM("product_code__caption")', alias="product_code__caption",
        classification="analytical", agg_function="sum",
        inner_column="product_code__caption", inner_literal=None,
    )
    bound.logical_query.select_expressions.append(measure)
    added = await routes._augment_execute_with_caption_columns(
        bound, _FakeDB(), ["product_code"]
    )
    assert added == ["product_code__caption_2"]
    aliases = [se.alias for se in bound.logical_query.select_expressions]
    assert aliases == ["product_code__caption", "product_code__caption_2"]
    assert bound.logical_query.select_expressions[0] is measure
    assert routes._execute_caption_columns(
        bound, ["product_code", "product_code__caption", "product_code__caption_2"],
    ) == {"product_code": "product_code__caption_2"}
