"""Bug-10444: a quoted named-list reference resolves; other ``@`` shapes are refused.

``@"Top 10 Channels by Volume"`` lexes as ``@`` + a quoted IDENTIFIER, which
``placeholder_spans`` used to skip. The reference then matched no named list,
passed the unknown-placeholder check and reached the source as
``$"Top 10 Channels by Volume"`` (502). Every other ``@`` shape (``@1``,
``@ name``) had the same fate. The spans now cover quoted names, and any other
``@`` shape is reported as an unknown placeholder, which the route turns into a
400 before the query reaches the source.
"""
from __future__ import annotations

import pytest

from src.params.named_list_resolver import _ResolvedList, expand_named_lists
from src.params.resolver import (
    ParameterError,
    placeholder_spans,
    substitute_parameters,
)


def _lists(name: str, members: list) -> dict[str, _ResolvedList]:
    nl = _ResolvedList(
        name=name,
        data_type="string",
        members=members,
        list_type="sql_fixed",
        builder_type="fixedMembers",
    )
    return {f"@{name}".lower(): nl}


def test_quoted_named_list_reference_is_a_placeholder_span():
    sql = 'SELECT a FROM m WHERE ch IN (@"Top 10 Channels by Volume")'
    spans = placeholder_spans(sql, "postgres")
    assert len(spans) == 1
    start, end, name = spans[0]
    assert name == "@Top 10 Channels by Volume"
    assert sql[start:end] == '@"Top 10 Channels by Volume"'


def test_quoted_named_list_reference_expands_to_members():
    sql = 'SELECT a FROM m WHERE ch IN (@"Top 10 Channels by Volume")'
    out, audit = expand_named_lists(
        sql, _lists("Top 10 Channels by Volume", ["web", "store"]), "postgres",
    )
    assert out == "SELECT a FROM m WHERE ch IN ('web', 'store')"
    assert "$" not in out
    assert len(audit) == 1


def test_quoted_reference_matches_case_insensitively():
    sql = 'SELECT a FROM m WHERE ch NOT IN (@"top 10 channels BY volume")'
    out, _ = expand_named_lists(
        sql, _lists("Top 10 Channels by Volume", ["web"]), "postgres",
    )
    assert out == "SELECT a FROM m WHERE ch NOT IN ('web')"


def test_unknown_quoted_reference_is_refused_as_unknown_placeholder():
    sql = 'SELECT a FROM m WHERE ch IN (@"No Such List")'
    with pytest.raises(ParameterError, match="No Such List"):
        substitute_parameters(sql, {"region": "EU"}, declared_names={"region"})


@pytest.mark.parametrize(
    "sql, name",
    [
        ("SELECT a FROM m WHERE x = @1", "@1"),
        ("SELECT a FROM m WHERE x = @ region", "@"),
    ],
)
def test_other_at_shapes_are_reported_not_passed_through(sql, name):
    # The route's leftover check refuses every remaining span with a 400;
    # before the fix these shapes produced no span and reached the source.
    assert [n for _, _, n in placeholder_spans(sql, "postgres")] == [name]
    with pytest.raises(ParameterError, match="Unknown parameter placeholder"):
        substitute_parameters(sql, {"region": "EU"}, declared_names={"region"})


def test_at_inside_string_literal_and_quoted_identifier_untouched():
    sql = """SELECT "@col", '@"Top 10"' FROM m WHERE a >= 1 AND b @> c"""
    assert placeholder_spans(sql, "postgres") == []
    assert placeholder_spans("SELECT $1 FROM m", "postgres") == []
