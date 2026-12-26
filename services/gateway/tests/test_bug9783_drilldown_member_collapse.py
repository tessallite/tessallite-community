"""Bug-9783 — PivotTable expand/collapse (``DrilldownMember``).

``DrilldownMember(base, targets, [hier])`` returns the base set PLUS, for each
base member also in ``targets``, that member's children in ``[hier]``. Excel
sends it when a field of a nested PivotTable is expanded or collapsed.

The construct had never worked, failing differently at each stage: silently
absent (Excel did not know an All member existed, pre-Bug-9772), then a hard
query error (Bug-9779), then INVERTED -- the drill target was extracted as a row
filter, so collapsing CREDIT produced ``WHERE account_type = 'CREDIT'`` and the
response hid the SIBLINGS and kept the children.

That inversion is worth remembering: the wrong response was ARITHMETICALLY
PERFECT. CREDIT's seven channel values summed to exactly its true total, and
that reconciliation was mistaken for a correct answer. A sum that reconciles
proves the aggregation is sound; it says nothing about whether the requested
SHAPE came back. Every test here therefore asserts SHAPE (which members carry
detail rows) alongside value.

Design: the required result is a MIXED GRAIN -- a rollup row for every outer
member, detail rows for drilled members only -- which the existing grain-query
and merge machinery already produces. So this adds a detector and a post-merge
filter, and no new engine. The filter runs AFTER the merge rather than as a
WHERE on the grain query, deliberately: the defect being fixed was a member list
wrongly reaching the SQL, so the member list stays out of the SQL.
"""

import itertools

import pytest

from modely_excel_support import CATALOG, FactRouter, execute, install_modely, parse_dataset
from src.dax.member_uname import escape_member_key, parse_member_uname
from src.dax.subtotal_engine import (
    SUBTOTAL_GRAIN_PREFIX,
    apply_drilldown_member_plan,
    detect_drilldown_member_plans,
    detect_flat_attribute_rollups,
)

ATTRS = {"account_type", "channel_name", "auth_method"}


def detect_drilldown_member_plan(*args):
    """The only plan of an axis with one call, or None."""
    plans = detect_drilldown_member_plans(*args)
    assert len(plans) < 2
    return plans[0] if plans else None

BASE = ("CrossJoin({[account_type].[account_type].[All],"
        "[account_type].[account_type].[account_type].Members}, "
        "{([channel_name].[channel_name].[All])})")


def _stmt(target):
    return (f"Hierarchize(DrilldownMember({BASE}, {target}, "
            "[channel_name].[channel_name]))")


COLLAPSE = _stmt("{-{[account_type].[account_type].[account_type].&[CREDIT]}}")
EXPAND = _stmt("{[account_type].[account_type].[account_type].&[CREDIT]}")


class TestDetection:
    def test_collapse_is_read_as_a_complement(self):
        """``{-{X}}`` is set difference with an empty left side: every base
        member EXCEPT X. This is the reading the user's report requires --
        "it hides the siplings not the childs" -- so collapsing one member must
        leave its siblings expanded."""
        plan = detect_drilldown_member_plan("", COLLAPSE, ATTRS)
        assert plan is not None
        assert plan.complement is True
        assert plan.members == ["CREDIT"]
        assert plan.inner.hierarchy_name == "channel_name"
        assert plan.outer_dim == "account_type"

    def test_expand_is_read_as_a_positive_target(self):
        plan = detect_drilldown_member_plan("", EXPAND, ATTRS)
        assert plan is not None
        assert plan.complement is False
        assert plan.members == ["CREDIT"]

    @pytest.mark.parametrize("key", [" A ", "(A)", "((A))", "A]B"])
    def test_bug_9806_target_key_is_preserved(self, key):
        escaped = key.replace("]", "]]" )
        plan = detect_drilldown_member_plan(
            "", _stmt(
                "{[account_type].[account_type].&[" + escaped + "]}"
            ), ATTRS,
        )
        assert plan is not None
        assert plan.members == [key]

    def test_collapse_drills_every_sibling_and_not_the_target(self):
        plan = detect_drilldown_member_plan("", COLLAPSE, ATTRS)
        assert plan.is_drilled("CREDIT") is False
        for sibling in ("CURRENT", "LOAN", "SAVINGS", "WALLET"):
            assert plan.is_drilled(sibling) is True

    def test_expand_drills_only_the_target(self):
        plan = detect_drilldown_member_plan("", EXPAND, ATTRS)
        assert plan.is_drilled("CREDIT") is True
        assert plan.is_drilled("CURRENT") is False

    @pytest.mark.parametrize("typed", [False, True])
    def test_numeric_target_keeps_only_its_typed_child_rows(self, typed):
        token = escape_member_key(2025) if typed else "2025"
        plan = detect_drilldown_member_plan(
            "", _stmt(f"{{[account_type].[account_type].&[{token}]}}"), ATTRS,
        )
        assert plan is not None
        grain = SUBTOTAL_GRAIN_PREFIX + plan.inner.hierarchy_name
        rows = [
            {"account_type": 2025, grain: -1, "label": "total"},
            {"account_type": 2025, grain: 0, "label": "integer"},
            {"account_type": "2025", grain: 0, "label": "text"},
            {"account_type": 2026, grain: 0, "label": "other"},
        ] if typed else [
            {"account_type": 2025, grain: -1, "label": "total"},
            {"account_type": 2025, grain: 0, "label": "integer"},
            {"account_type": 2026, grain: 0, "label": "other"},
        ]
        assert [row["label"] for row in apply_drilldown_member_plan(rows, plan)] == [
            "total", "integer",
        ]

    def test_both_dimensions_are_rolled_up(self):
        """COVERAGE INVARIANT. Rolling up only the inner dimension drops the
        outer one from the merged result and the axis renders without it -- an
        axis of 8 channel tuples against 33 cells, observed live. The outer IS
        genuinely a rollup: the base set names its All member."""
        plan = detect_drilldown_member_plan("", COLLAPSE, ATTRS)
        assert [r.hierarchy_name for r in plan.rollups] == [
            "account_type", "channel_name"]


class TestDetectionDeclinesWhatItCannotBeSureOf:
    """Returning None leaves every existing path exactly as it was, so an
    unrecognised shape degrades to the previous no-op, never to a wrong set."""

    def test_a_two_argument_call_is_not_guessed(self):
        """Without the third argument the inner hierarchy is ambiguous."""
        assert detect_drilldown_member_plan(
            "", "DrilldownMember({A}, {[account_type].[account_type].&[X]})",
            ATTRS) is None

    def test_an_unknown_inner_dimension_is_declined(self):
        assert detect_drilldown_member_plan(
            "", _stmt("{[account_type].[account_type].&[X]}").replace(
                "[channel_name].[channel_name]))", "[nope].[nope]))"),
            ATTRS) is None

    def test_an_empty_target_set_is_declined(self):
        assert detect_drilldown_member_plan("", _stmt("{}"), ATTRS) is None

    def test_targets_spanning_two_outer_dimensions_are_declined(self):
        target = ("{[account_type].[account_type].&[A],"
                  "[auth_method].[auth_method].&[B]}")
        assert detect_drilldown_member_plan("", _stmt(target), ATTRS) is None

    def test_a_statement_without_drilldownmember_is_declined(self):
        assert detect_drilldown_member_plan(
            "", "CrossJoin({[a].[a].Members},{[b].[b].Members})", ATTRS) is None

    def test_quoted_drilldownmember_text_is_not_treated_as_a_call(self):
        axis = f'MetadataCall("{COLLAPSE}")'

        assert detect_drilldown_member_plan("", axis, ATTRS) is None

    def test_unbalanced_input_is_declined(self):
        assert detect_drilldown_member_plan(
            "", "DrilldownMember({A}, {[account_type].[account_type].&[X]",
            ATTRS) is None

    def test_inner_equal_to_outer_is_declined(self):
        target = "{[channel_name].[channel_name].&[X]}"
        assert detect_drilldown_member_plan("", _stmt(target), ATTRS) is None


class TestPostMergeFilter:
    """SHAPE, not just values — the inversion had perfect values."""

    def _rows(self):
        out = []
        for acct in (None, "CREDIT", "CURRENT"):
            out.append({"account_type": acct, "channel_name": None,
                        SUBTOTAL_GRAIN_PREFIX + "account_type": -1 if acct is None else 0,
                        SUBTOTAL_GRAIN_PREFIX + "channel_name": -1})
            for ch in ("API", "ATM"):
                out.append({"account_type": acct, "channel_name": ch,
                            SUBTOTAL_GRAIN_PREFIX + "account_type": -1 if acct is None else 0,
                            SUBTOTAL_GRAIN_PREFIX + "channel_name": 0})
        return out

    def test_collapsed_member_keeps_its_rollup_and_loses_its_detail(self):
        plan = detect_drilldown_member_plan("", COLLAPSE, ATTRS)
        kept = apply_drilldown_member_plan(self._rows(), plan)
        credit = [r for r in kept if r["account_type"] == "CREDIT"]
        assert len(credit) == 1, "the collapsed member must keep exactly its own total"
        assert credit[0][SUBTOTAL_GRAIN_PREFIX + "channel_name"] == -1

    def test_siblings_keep_their_detail(self):
        plan = detect_drilldown_member_plan("", COLLAPSE, ATTRS)
        kept = apply_drilldown_member_plan(self._rows(), plan)
        current = [r for r in kept if r["account_type"] == "CURRENT"]
        assert len(current) == 3  # rollup + API + ATM

    def test_the_grand_total_row_survives_but_is_not_expanded(self):
        plan = detect_drilldown_member_plan("", COLLAPSE, ATTRS)
        kept = apply_drilldown_member_plan(self._rows(), plan)
        grand = [r for r in kept if r["account_type"] is None]
        assert len(grand) == 1
        assert grand[0][SUBTOTAL_GRAIN_PREFIX + "channel_name"] == -1

    def test_expand_is_the_mirror_image(self):
        plan = detect_drilldown_member_plan("", EXPAND, ATTRS)
        kept = apply_drilldown_member_plan(self._rows(), plan)
        assert len([r for r in kept if r["account_type"] == "CREDIT"]) == 3
        assert len([r for r in kept if r["account_type"] == "CURRENT"]) == 1

    @pytest.mark.parametrize("target", [None, "", "(blank)"])
    def test_expansion_distinguishes_blank_members_and_all(self, target):
        """Bug-13513."""
        outer_grain = SUBTOTAL_GRAIN_PREFIX + "account_type"
        inner_grain = SUBTOTAL_GRAIN_PREFIX + "channel_name"
        plan = detect_drilldown_member_plan(
            "", _stmt(f"{{[account_type].[account_type].&[{escape_member_key(target)}]}}"), ATTRS,
        )
        rows = [{"account_type": key, outer_grain: 0, inner_grain: 0}
                for key in (None, "", "(blank)")]
        rows.append({"account_type": None, outer_grain: -1, inner_grain: 0})
        assert apply_drilldown_member_plan(rows, plan) == [
            {"account_type": target, outer_grain: 0, inner_grain: 0},
        ]

    def test_no_rollup_row_is_ever_dropped(self):
        """Every outer member must keep its own total whatever its drill state,
        or a collapsed member vanishes from the PivotTable entirely."""
        for stmt in (COLLAPSE, EXPAND):
            plan = detect_drilldown_member_plan("", stmt, ATTRS)
            kept = apply_drilldown_member_plan(self._rows(), plan)
            rollups = [r for r in kept
                       if r[SUBTOTAL_GRAIN_PREFIX + "channel_name"] == -1]
            assert len(rollups) == 3


class TestExistingDetectorsUnaffected:
    def test_the_flat_attribute_detector_ignores_this_shape(self):
        """The two detectors must not both claim the same axis; this one has no
        bare `.Members` pair, so the Bug-9766/9632 rule correctly declines it."""
        assert detect_flat_attribute_rollups("", COLLAPSE, ATTRS) == []

    def test_a_plain_crossjoin_is_still_owned_by_the_flat_detector(self):
        expr = ("CrossJoin({[account_type].[account_type].Members}, "
                "{[channel_name].[channel_name].Members})")
        assert detect_drilldown_member_plan("", expr, ATTRS) is None
        assert len(detect_flat_attribute_rollups("", expr, ATTRS)) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(("target", "extra_account", "truncated", "fault", "expected"), [
    pytest.param("None", None, False, "could not be resolved", {}, id="null-only"),
    pytest.param("None", '"None"', False, None, {(("None",), ("POS",)): 11}, id="text-beside-null"),
    (escape_member_key(None), '"None"', False, None, {
        ((None,), ("API",)): 7, ((None,), ("ATM",)): 8,
    }),
    ("JSON_NULL_MEMBER", '"JSON_NULL_MEMBER"', False, "ambiguous", {}),
    ("missing", None, False, "could not be resolved", {}),
    ("None", '"None"', True, "requires complete member results", {}),
])
async def test_legacy_drilldown_expands_only_a_resolved_member(
    monkeypatch, target, extra_account, truncated, fault, expected,
):
    class Router(FactRouter):
        async def __call__(self, **kwargs):
            result = await super().__call__(**kwargs)
            return {**result, "truncated": truncated}

    keys = [(None, "API", 7), (None, "ATM", 8), ("null", "POS", 19), ('"CREDIT"', "POS", 23)]
    if extra_account is not None:
        keys.append((extra_account, "POS", 11))
    facts = [
        {"account_type": key, "channel_name": channel, "base_amount": amount}
        for key, channel, amount in keys
    ]
    dimensions = [
        {"id": name, "name": name, "source_column_id": name, "data_type": data_type}
        for name, data_type in [("account_type", "JSONB"), ("channel_name", "TEXT")]
    ]
    install_modely(monkeypatch, Router(facts), dimensions=dimensions)
    axis = _stmt(f"{{[account_type].[account_type].&[{target}]}}")
    data = parse_dataset(await execute(
        f"SELECT {{[Measures].[base_amount]}} ON 0, {axis} ON 1 FROM [{CATALOG}]",
    ))

    if fault:
        assert data.fault and fault in data.fault
        return
    assert data.fault is None, data.fault
    detail = {}
    for (outer, inner), cell in zip(data.unames("Axis1"), data.grid(), strict=True):
        _, _, grammar, channel = parse_member_uname(inner)
        if grammar != "all" and cell[0] is not None:  # the other channels are listed without data
            detail[(tuple(parse_member_uname(outer)[3]), tuple(channel))] = float(cell[0])
    assert detail == expected


_AXIS_FIELDS = {"account_type": ("LOAN", "SAVINGS", "WALLET"), "country_code": ("AE", "DE", "FR"),
                "refund_flag": ("no", "yes"), "source_system": ("batch", "online")}
_DRILL_FACTS = [
    dict(zip(_AXIS_FIELDS, values), base_amount=float(2 ** index))
    for index, values in enumerate(itertools.product(*_AXIS_FIELDS.values()))
]


def _field(name):
    return f"[Dimensions].[{name}]"


def _open(name):
    return f"Hierarchize(AddCalculatedMembers({{DrilldownLevel({{{_field(name)}.[All]}})}}))"


def _drill(base, targets, inner):
    return f"DrilldownMember({base}, {targets}, {_field(inner)})"


def _first(outer, *inner):
    totals = ",".join(f"{_field(name)}.[All]" for name in inner)
    return f"CrossJoin({{{_field(outer)}.[All],{_field(outer)}.[{outer}].Members}}, {{({totals})}})"


def _but(name, *closed):
    return "{" + "".join(f"-{{{_field(name)}.[{member}]}}" for member in closed) + "}"


def _level(name):
    return f"{_field(name)}.[{name}].Members"


def _shown(groups, closed):
    """The rows of a report: below an open item stand the items of the next field.

    A total has nothing below it. The groups are independent of each other.
    """
    def rows(fields):
        found = [()]
        for index, name in enumerate(fields):
            found = [
                (*row, member) for row in found for member in (None, *_AXIS_FIELDS[name])
                if member is None or index == 0
                or (row[-1] is not None and row[-1] not in closed.get(fields[index - 1], ()))
            ]
        return found
    return [sum(parts, ()) for parts in itertools.product(*map(rows, groups))]


def _captions(data, axis, fields):
    return [tuple(None if caption == f"All {name}" else caption for name, caption in zip(fields, row, strict=True))
            for row in data.captions(axis)]


def _sum(fields, members):
    where = list(zip(fields, members, strict=True))
    return sum(fact["base_amount"] for fact in _DRILL_FACTS
               if all(member is None or fact[name] == member for name, member in where))


_A, _C, _R, _S = _AXIS_FIELDS
_THREE = _first(_A, _C, _R)


@pytest.mark.asyncio
@pytest.mark.parametrize("axis, groups, closed", [
    (f"Hierarchize({_drill(_drill(_THREE, _but(_A, 'LOAN'), _C), _level(_C), _R)})",
     [(_A, _C, _R)], {_A: ("LOAN",)}),
    (f"Hierarchize({_drill(_drill(_THREE, _but(_A, 'LOAN'), _C), _but(_C, 'DE', 'FR'), _R)})",
     [(_A, _C, _R)], {_A: ("LOAN",), _C: ("DE", "FR")}),
    (f"CrossJoin({_open(_A)}, Hierarchize({_drill(_first(_C, _R), _but(_C, 'DE'), _R)}))",
     [(_A,), (_C, _R)], {_C: ("DE",)}),
    (f"CrossJoin(Hierarchize({_drill(_first(_A, _C), _but(_A, 'LOAN'), _C)}), {_open(_R)})",
     [(_A, _C), (_R,)], {_A: ("LOAN",)}),
], ids=["outer", "outer-and-middle", "middle", "outer-beside-open"])
async def test_an_item_of_three_row_fields_is_closed(monkeypatch, axis, groups, closed):
    """Bug-19703: Excel nests one drill for each field that has a field below it."""
    install_modely(monkeypatch, FactRouter(_DRILL_FACTS))
    data = parse_dataset(await execute(
        f"SELECT NON EMPTY {axis} ON COLUMNS FROM [{CATALOG}] WHERE ([Measures].[base_amount])"))
    assert data.fault is None, data.fault
    fields = (_A, _C, _R)
    rows = _captions(data, "Axis0", fields)
    assert sorted(rows, key=str) == sorted(_shown(groups, closed), key=str)
    assert [float(cell) for cell in data.grid()[0]] == [_sum(fields, row) for row in rows]


@pytest.mark.asyncio
@pytest.mark.parametrize("complement", [True, False], ids=["closed", "opened"])
@pytest.mark.parametrize("item", ["[LOAN]", "[account_type].&[~TessalliteKey:v1:~s:TE9BTg]"], ids=["plain", "typed"])
async def test_a_drilled_item_that_a_filter_hides_is_harmless(monkeypatch, item, complement):
    """Bug-19703: Excel still names the closed or opened item in the drill."""
    install_modely(monkeypatch, FactRouter(_DRILL_FACTS))
    named = f"{{{_field(_A)}.{item}}}"
    axis = _drill(_first(_A, _C), f"{{-{named}}}" if complement else named, _C)
    data = parse_dataset(await execute(
        f"SELECT NON EMPTY Hierarchize({axis}) ON COLUMNS FROM (SELECT ({{{_field(_A)}.[SAVINGS],"
        f"{_field(_A)}.[WALLET]}}) ON COLUMNS FROM [{CATALOG}]) WHERE ([Measures].[base_amount])"))
    assert data.fault is None, data.fault
    rows = _captions(data, "Axis0", (_A, _C))
    closed = {} if complement else {_A: ("SAVINGS", "WALLET")}
    shown = [row for row in _shown([(_A, _C)], closed) if row[0] != "LOAN"]
    assert sorted(rows, key=str) == sorted(shown, key=str)
    assert [float(cell) for cell in data.grid()[0]] == [
        _sum((_A, _C), row) - (0 if row[0] else _sum((_A, _C), ("LOAN", row[1]))) for row in rows]


@pytest.mark.asyncio
async def test_items_are_closed_on_rows_and_columns(monkeypatch):
    """Bug-19703: each axis has its own drill."""
    install_modely(monkeypatch, FactRouter(_DRILL_FACTS))
    data = parse_dataset(await execute(
        f"SELECT NON EMPTY Hierarchize({_drill(_first(_R, _S), _but(_R, 'yes'), _S)}) ON COLUMNS, "
        f"NON EMPTY Hierarchize({_drill(_first(_A, _C), _but(_A, 'LOAN'), _C)}) ON ROWS "
        f"FROM [{CATALOG}] WHERE ([Measures].[base_amount])"))
    assert data.fault is None, data.fault
    columns, rows = _captions(data, "Axis0", (_R, _S)), _captions(data, "Axis1", (_A, _C))
    assert sorted(columns, key=str) == sorted(_shown([(_R, _S)], {_R: ("yes",)}), key=str)
    assert sorted(rows, key=str) == sorted(_shown([(_A, _C)], {_A: ("LOAN",)}), key=str)
    assert [[float(cell) for cell in line] for line in data.grid()] == [
        [_sum((_A, _C, _R, _S), (*row, *column)) for column in columns] for row in rows]
