"""Bug-11409: only a missing final wrapper brace may be completed.

Bug-11554: a call cut off inside the tool body is rejected, never completed.

Test escape: parse tests used well-formed JSON only, so a provider dropping the
final brace in JSON mode failed the single plan correction. Guard: this file.
"""
import json

import pytest

from src.tools.spec import QueryToolCall, ToolCallParseError, parse_tool_call

_PLAN = {"query": {"model_id": "m1", "measures": ["budget_amount"], "dimensions": ["region"],
                   "where": [], "having": [], "sort": [], "limit": 2,
                   "projections": [{"alias": "combined_amount", "expr": {"fn": "running_sum",
                       "args": [{"fn": "sum", "args": [{"field": "budget_amount"}]}],
                       "over": {"order_by": [{"expr": {"fn": "sum", "args": [{"field": "budget_amount"}]},
                                              "direction": "desc"}]}}}]}}


def test_a_plan_missing_its_final_brace_is_completed():
    call = parse_tool_call(json.dumps(_PLAN, separators=(",", ":"))[:-1])
    assert isinstance(call, QueryToolCall) and call.measures == ["budget_amount"]
    assert call.projection_refs[0].alias == "combined_amount"


def test_a_brace_dropped_before_an_enclosing_bracket_is_rejected():
    # An internal boundary is ambiguous; ask the planner to correct it.
    text = json.dumps(_PLAN, separators=(",", ":"))
    assert text.endswith('"direction":"desc"}]}}}]}}')
    with pytest.raises(ToolCallParseError):
        parse_tool_call(text[: -len('}}}]}}')] + '}}]}}')


_FILTERED = {"query": {"model_id": "m1", "measures": ["revenue"], "dimensions": ["region"],
                       "where": [{"name": "year", "op": "eq", "value": 2025}],
                       "having": [{"name": "revenue", "op": "gt", "value": 10}],
                       "sort": [{"name": "revenue", "direction": "desc"}],
                       "result_filter": [{"name": "region", "op": "eq", "value": "EU"}]}}


@pytest.mark.parametrize("section", ["where", "having", "sort", "result_filter"])
def test_a_plan_cut_off_before_a_section_is_rejected_not_run_without_it(section):
    # Bug-11554: closing a cut-off body ran the plan with the lost filter or sort
    # silently empty. Cut after the previous section, at the comma or just after
    # the value it closed.
    text = json.dumps(_FILTERED, separators=(",", ":"))
    cut = text.index(f',"{section}":')
    for raw in (text[:cut], text[: cut + 1]):
        with pytest.raises(ToolCallParseError):
            parse_tool_call(raw)


def test_a_plan_with_no_closing_brace_at_all_is_rejected():
    # Bug-11470 reached the repair here; Bug-11554: the body itself was cut off.
    with pytest.raises(ToolCallParseError):
        parse_tool_call('{"query":{"model_id":"m1","measures":["revenue"]')


@pytest.mark.parametrize("missing_wrapper", [False, True])
def test_a_closed_body_keeps_every_restriction(missing_wrapper):
    body = {**_FILTERED["query"], "limit": 2, "limit_explicit": True,
            "ambiguity": [{"term": "year", "chosen": "2025", "reason": "requested",
                           "alternatives": ["2024"]}],
            "currency_warnings": [{"measure": "revenue", "reason": "mixed",
                                   "currency_dimension": "currency"}],
            "period": {"kind": "whole_period", "window": "2025", "reference_date": "2026-01-01"}}
    text = json.dumps({"query": body}, separators=(",", ":"))
    call = parse_tool_call(text[:-1] if missing_wrapper else text)
    assert isinstance(call, QueryToolCall)
    assert call.where == body["where"]
    assert call.having == body["having"]
    assert call.sort == body["sort"]
    assert call.result_filter == body["result_filter"]
    assert call.limit == 2 and call.limit_explicit


@pytest.mark.parametrize("metadata,field", [
    ("ambiguity", "term"), ("ambiguity", "chosen"), ("ambiguity", "reason"),
    ("ambiguity", "alternatives"),
    ("currency_warnings", "measure"), ("currency_warnings", "currency_dimension"),
    ("currency_warnings", "reason"),
    ("period", "kind"), ("period", "window"), ("period", "reference_date"),
    ("period", "date_field"), ("period", "calendar"), ("period", "timezone"),
])
@pytest.mark.parametrize("as_list", [False, True])
@pytest.mark.parametrize("missing_wrapper", [False, True])
def test_structured_metadata_text_cannot_discard_a_predicate(metadata, field, as_list, missing_wrapper):
    # F1 / Bug-11888: allowed metadata keys must not hide executable objects.
    from unittest.mock import Mock

    predicate = {"where": [{"name": "year", "op": "eq", "value": 2025}]}
    value = [predicate] if as_list else predicate
    entry = {
        "ambiguity": {"term": "year", "chosen": "2025", "reason": "requested", "alternatives": []},
        "currency_warnings": {"measure": "revenue", "currency_dimension": "currency", "reason": "mixed"},
        "period": {"kind": "whole_period", "window": "2025", "reference_date": "2026-01-01"},
    }[metadata]
    entry[field] = value
    body = {"model_id": "m1", "measures": ["revenue"],
            metadata: entry if metadata == "period" else [entry]}
    raw = json.dumps({"query": body})
    execute = Mock()
    with pytest.raises(ToolCallParseError, match=metadata):
        execute(parse_tool_call(raw[:-1] if missing_wrapper else raw))
    execute.assert_not_called()


@pytest.mark.parametrize("metadata,hidden_in", [
    ("ambiguity", "entry"), ("ambiguity", "reason"), ("ambiguity", "alternatives"),
    ("currency_warnings", "entry"), ("currency_warnings", "reason"),
])
@pytest.mark.parametrize("position", [0, 8])
def test_metadata_is_validated_before_dropping_or_truncating_entries(metadata, position, hidden_in):
    # F1: display bounds and malformed-entry cleanup cannot hide a restriction.
    entry = {"where": [{"name": "year", "op": "eq", "value": 2025}]}
    if hidden_in == "entry":
        entry = [entry]
    elif hidden_in == "reason":
        entry = {"reason": entry}  # Missing required text must not skip validation.
    else:
        entry = {"alternatives": ["2024"] * 8 + [entry]}
    body = {"model_id": "m1", "measures": ["revenue"],
            metadata: [{}] * position + [entry]}
    for raw in (json.dumps({"query": body}), json.dumps({"query": body})[:-1]):
        with pytest.raises(ToolCallParseError, match=metadata):
            parse_tool_call(raw)


@pytest.mark.parametrize("section", ["where", "having", "sort"])
@pytest.mark.parametrize("with_result_filter", [False, True])
@pytest.mark.parametrize("missing_wrapper", [False, True])
def test_missing_internal_delimiters_never_release_a_weakened_plan(
    section, with_result_filter, missing_wrapper,
):
    # Losing }] can nest the remaining restrictions in a flat filter or sort.
    body = {**_FILTERED["query"], "limit": 2, "limit_explicit": True}
    if not with_result_filter:
        del body["result_filter"]
    following = {"where": "having", "having": "sort", "sort": "limit"}[section]
    if section == "sort" and with_result_filter:
        following = "result_filter"
    text = json.dumps({"query": body}, separators=(",", ":"))
    boundary = '}],"' + following + '":'
    assert text.count(boundary) == 1
    damaged = text.replace(boundary, ',"' + following + '":', 1)
    if missing_wrapper:
        damaged = damaged[:-1]
    with pytest.raises(ToolCallParseError):
        parse_tool_call(damaged)


def test_text_with_no_json_object_is_still_rejected():
    with pytest.raises(ToolCallParseError, match="did not return JSON"):
        parse_tool_call("I cannot answer that.")


@pytest.mark.parametrize("raw", [
    '{"query": {"model_id": "m1", "measures": [',   # cut off inside the body
    '{"query": {"model_id": "m1',                   # no closer, ends inside a string
    '{"query": {"model_id": "m1}',                     # ends inside a string
    '{"query": {"model_id": "m1"}]}',                   # closer with no open match
    '{"query": {"model_id": "m1", "measures": [}',      # broken inside
])
def test_other_malformed_json_stays_rejected(raw):
    with pytest.raises(ToolCallParseError):
        parse_tool_call(raw)


@pytest.mark.parametrize("missing_metadata_closer", [False, True])
def test_query_clauses_nested_in_question_metadata_are_rejected(missing_metadata_closer):
    # Bug-11888: closing the wrapper cannot prove which inner brace was lost.
    plan = {"query": {"model_id": "m1", "measures": ["revenue"],
                      "dimensions": ["region"],
                      "question_pattern": {"id": "ranking", "slots": {}},
                      "where": [{"name": "year", "op": "eq", "value": 2025}],
                      "having": [{"name": "revenue", "op": "gt", "value": 10}],
                      "sort": [{"name": "revenue", "direction": "desc"}], "limit": 2}}
    text = json.dumps(plan, separators=(",", ":"))
    if missing_metadata_closer:
        damaged = text.replace('"slots":{}},"where"', '"slots":{},"where"')
        assert damaged != text
    else:
        body = plan["query"]
        for key in ("where", "having", "sort", "limit"):
            body["question_pattern"][key] = body.pop(key)
        damaged = json.dumps(plan)
    with pytest.raises(ToolCallParseError, match="question_pattern"):
        parse_tool_call(damaged)


def test_unexpected_query_object_cannot_swallow_restrictions_and_2024_revenue():
    # G21-F01: removing the brace after metadata lets wrapper repair accept the
    # plan while moving all executable restrictions into that ignored object.
    import sqlite3
    from src.exec.query import build_sql

    intended = {"query": {
        "model_id": "m1", "measures": ["revenue"], "dimensions": ["region"],
        "metadata": {"source": "planner"},
        "where": [{"name": "year", "op": "eq", "value": 2025}],
        "having": [{"name": "revenue", "op": "gt", "value": 10}],
        "sort": [{"name": "revenue", "direction": "desc"}],
        "limit": 2,
    }}
    complete = json.dumps(intended, separators=(",", ":"))
    damaged = complete.replace('"source":"planner"},"where"',
                              '"source":"planner","where"', 1)
    assert damaged != complete
    # Confirm appending the final wrapper brace yields the exact lossy shape.
    repaired = json.loads(damaged + "}")
    assert set(repaired["query"]["metadata"]) == {
        "source", "where", "having", "sort", "limit",
    }
    with pytest.raises(ToolCallParseError, match="metadata"):
        parse_tool_call(damaged)

    # Legitimate final-wrapper repair and parser -> SQL known-answer control.
    valid = {"query": {
        "model_id": "m1", "measures": ["revenue"], "dimensions": ["region"],
        "where": [{"name": "year", "op": "eq", "value": 2025}],
        "having": [{"name": "revenue", "op": "gt", "value": 10}],
        "sort": [{"name": "revenue", "direction": "desc"}],
        "limit": 2, "limit_explicit": True,
    }}
    raw = json.dumps(valid, separators=(",", ":"))
    db = sqlite3.connect(":memory:")
    try:
        db.execute("CREATE TABLE modelx (region TEXT, year INTEGER, revenue INTEGER)")
        db.executemany("INSERT INTO modelx VALUES (?, ?, ?)", [
            ("EU", 2025, 100), ("NA", 2025, 50), ("OTHER", 2025, 5),
            ("EU", 2024, 900), ("OTHER", 2024, 1000),
        ])
        call = parse_tool_call(raw[:-1])
        assert db.execute(build_sql("modelx", call, {"revenue": "SUM"})).fetchall() == [
            ("EU", 100), ("NA", 50),
        ]
    finally:
        db.close()


def test_valid_question_metadata_keeps_every_query_restriction():
    plan = {"query": {**_FILTERED["query"], "limit": 2,
                      "question_pattern": {"id": "ranking", "slots": {}, "recipe_kind": "query"}}}
    for text in (json.dumps(plan), json.dumps(plan)[:-1]):
        call = parse_tool_call(text)
        assert call.where == plan["query"]["where"]
        assert call.having == plan["query"]["having"]
        assert call.sort == plan["query"]["sort"]
        assert call.result_filter == plan["query"]["result_filter"]
        assert call.limit == 2


@pytest.mark.parametrize("metadata", ["period", "question_pattern", "ambiguity", "currency_warnings"])
@pytest.mark.parametrize("missing_closer", [False, True])
def test_descriptive_metadata_never_swallows_query_restrictions(metadata, missing_closer):
    # Bug-11888 family: every lossy metadata normalizer must reject clauses.
    entries = {
        "period": {"kind": "whole_period", "window": "2025", "reference_date": "2026-01-01"},
        "question_pattern": {"id": "ranking", "slots": {}},
        "ambiguity": {"term": "year", "chosen": "2025", "alternatives": [], "reason": "given"},
        "currency_warnings": {"measure": "revenue", "currency_dimension": "currency", "reason": "mixed"},
    }
    entry = entries[metadata]
    restrictions = {**_FILTERED["query"], "limit": 2, "limit_explicit": True}
    body = {k: restrictions.pop(k) for k in ("model_id", "measures", "dimensions")}
    if metadata in {"period", "question_pattern"}:
        body[metadata] = entry
        body.update(restrictions)
        raw = json.dumps({"query": body}, separators=(",", ":"))
        if missing_closer:
            raw = raw.replace('},"where"', ',"where"', 1)
        else:
            entry.update(restrictions)
            for key in restrictions:
                del body[key]
            raw = json.dumps({"query": body})
    else:
        entry.update(restrictions)
        body[metadata] = [entry]
        raw = json.dumps({"query": body})
        if missing_closer:
            raw = raw[:-1]
    with pytest.raises(ToolCallParseError, match=metadata):
        parse_tool_call(raw)


@pytest.mark.parametrize("metadata", ["ambiguity", "currency_warnings"])
@pytest.mark.parametrize("missing_closer", [False, True])
def test_singleton_list_metadata_is_rejected_before_it_can_swallow_restrictions(
    metadata, missing_closer,
):
    entries = {
        "ambiguity": {
            "term": "year", "chosen": "2025", "alternatives": [], "reason": "given",
        },
        "currency_warnings": {
            "measure": "revenue", "currency_dimension": "currency", "reason": "mixed",
        },
    }
    body = {
        "model_id": "m1", "measures": ["revenue"], "dimensions": ["region"],
        metadata: entries[metadata],
        "where": [{"name": "year", "op": "eq", "value": 2025}],
        "having": [{"name": "revenue", "op": "gt", "value": 10}],
        "sort": [{"name": "revenue", "direction": "desc"}],
        "limit": 2, "limit_explicit": True,
    }
    raw = json.dumps({"query": body}, separators=(",", ":"))
    if missing_closer:
        raw = raw.replace('},"where"', ',"where"', 1)
    with pytest.raises(ToolCallParseError, match=rf"{metadata}.*list"):
        parse_tool_call(raw)


@pytest.mark.parametrize("metadata", ["ambiguity", "currency_warnings"])
def test_valid_list_metadata_and_wrapper_repair_keep_query_restrictions(metadata):
    entries = {
        "ambiguity": [{
            "term": "year", "chosen": "2025", "alternatives": [], "reason": "given",
        }],
        "currency_warnings": [{
            "measure": "revenue", "currency_dimension": "currency", "reason": "mixed",
        }],
    }
    body = {
        **_FILTERED["query"], "limit": 2, "limit_explicit": True,
        metadata: entries[metadata],
    }
    complete = json.dumps({"query": body}, separators=(",", ":"))
    for raw in (complete, complete[:-1]):
        call = parse_tool_call(raw)
        assert call.where == body["where"] and call.having == body["having"]
        assert call.sort == body["sort"] and call.result_filter == body["result_filter"]
        assert call.limit == 2 and call.limit_explicit
        assert getattr(call, metadata) == entries[metadata]


def _chart_filtered_body():
    body = {
        key: _FILTERED["query"][key]
        for key in ("model_id", "measures", "dimensions")
    }
    body["chart_type"] = "table"
    body.update({
        key: _FILTERED["query"][key]
        for key in ("where", "having", "sort", "result_filter")
    })
    body.update({"limit": 2, "limit_explicit": True})
    return body


def test_chart_type_object_cannot_swallow_restrictions_during_recovery():
    # Bug-11888: the supported legacy chart_type is a string. If its internal
    # closer is missing, appending the wrapper closer would otherwise parse all
    # following restrictions as ignored chart metadata.
    body = _chart_filtered_body()
    text = json.dumps({"query": body}, separators=(",", ":"))
    damaged = text.replace(
        '"chart_type":"table","where"',
        '"chart_type":{"type":"table","where"',
        1,
    )
    assert damaged != text
    with pytest.raises(ToolCallParseError, match="chart_type"):
        parse_tool_call(damaged)


def test_legacy_chart_type_and_wrapper_recovery_keep_all_restrictions():
    body = _chart_filtered_body()
    complete = json.dumps({"query": body}, separators=(",", ":"))
    for raw in (complete, complete[:-1]):
        call = parse_tool_call(raw)
        assert call.chart_type == "table"
        assert call.where == body["where"]
        assert call.having == body["having"]
        assert call.sort == body["sort"]
        assert call.result_filter == body["result_filter"]
        assert call.limit == 2 and call.limit_explicit


def test_chart_type_restrictions_reach_sql_builder_and_known_answer():
    import sqlite3

    from src.exec.query import build_sql

    body = _chart_filtered_body()
    complete = json.dumps({"query": body}, separators=(",", ":"))
    db = sqlite3.connect(":memory:")
    try:
        db.execute("CREATE TABLE modelx (region TEXT, year INTEGER, revenue INTEGER)")
        db.executemany("INSERT INTO modelx VALUES (?, ?, ?)", [
            ("EU", 2025, 100), ("NA", 2025, 50), ("OTHER", 2025, 5),
            ("EU", 2024, 900), ("OTHER", 2024, 1000),
        ])
        for raw in (complete, complete[:-1]):
            call = parse_tool_call(raw)
            assert db.execute(
                build_sql("modelx", call, {"revenue": "SUM"})
            ).fetchall() == [("EU", 100)]
        damaged = complete.replace(
            '"chart_type":"table","where"',
            '"chart_type":{"type":"table","where"',
            1,
        )
        with pytest.raises(ToolCallParseError, match="chart_type"):
            parse_tool_call(damaged)
    finally:
        db.close()


def test_period_metadata_wrapper_repair_preserves_all_restrictions():
    body = {**_FILTERED["query"], "limit": 2, "limit_explicit": True,
            "period": {"kind": "whole_period", "window": "2025", "reference_date": "2026-01-01"}}
    for raw in (json.dumps({"query": body}), json.dumps({"query": body})[:-1]):
        call = parse_tool_call(raw)
        assert call.where == body["where"] and call.having == body["having"]
        assert call.sort == body["sort"] and call.result_filter == body["result_filter"]
        assert call.limit == 2 and call.limit_explicit
        assert call.period["window"] == "2025"


@pytest.mark.parametrize("missing_wrapper", [False, True])
@pytest.mark.parametrize("where", [[], None, [{"name": "region", "op": "eq", "value": "EU"}]])
def test_f2_dual_filter_representations_are_rejected(where, missing_wrapper):
    body = {**_FILTERED["query"], "where": where,
            "filters": [{"name": "year", "op": "eq", "value": 2025}]}
    raw = json.dumps({"query": body})
    with pytest.raises(ToolCallParseError, match="both.*where.*filters"):
        parse_tool_call(raw[:-1] if missing_wrapper else raw)


@pytest.mark.parametrize("filter_key", ["where", "filters"])
@pytest.mark.parametrize("missing_wrapper", [False, True])
def test_f2_single_filter_representation_keeps_sql_known_answer(filter_key, missing_wrapper):
    import sqlite3

    from src.exec.query import build_sql

    body = {**_FILTERED["query"], "limit": 2, "limit_explicit": True}
    filters = body.pop("where")
    body[filter_key] = filters
    raw = json.dumps({"query": body})
    call = parse_tool_call(raw[:-1] if missing_wrapper else raw)
    assert call.where == filters
    with sqlite3.connect(":memory:") as db:
        db.execute("CREATE TABLE modelx (region TEXT, year INTEGER, revenue INTEGER)")
        db.executemany("INSERT INTO modelx VALUES (?, ?, ?)", [
            ("EU", 2025, 100), ("NA", 2025, 50), ("OTHER", 2025, 5),
            ("EU", 2024, 900), ("OTHER", 2024, 1000),
        ])
        assert db.execute(build_sql("modelx", call, {"revenue": "SUM"})).fetchall() == [("EU", 100)]


@pytest.mark.parametrize("missing_wrapper", [False, True])
@pytest.mark.parametrize("period", [
    [], [{"where": [{"name": "year", "op": "eq", "value": 2025}]}],
    [{"limit": 2}], "2025", 2025, False,
])
def test_f3_non_object_period_cannot_release_a_query(period, missing_wrapper):
    from unittest.mock import Mock

    # If a plan is accepted, execution would follow. A malformed period must
    # stop the sequence before the executor can see an unrestricted query.
    execute = Mock()
    body = {"model_id": "m1", "measures": ["revenue"], "period": period}
    raw = json.dumps({"query": body})
    with pytest.raises(ToolCallParseError, match="period.*object"):
        execute(parse_tool_call(raw[:-1] if missing_wrapper else raw))
    execute.assert_not_called()


@pytest.mark.parametrize("period", [None, {}])
def test_f3_optional_period_still_allows_a_valid_query(period):
    body = {**_FILTERED["query"], "period": period}
    call = parse_tool_call(json.dumps({"query": body}))
    assert call.period is None and call.where == body["where"]


def test_repaired_period_plan_executes_the_requested_restricted_top_two():
    # Bug-11888: real parser -> SQL builder -> disposable in-memory oracle.
    import sqlite3
    from src.exec.query import build_sql

    body = {"model_id": "m1", "measures": ["revenue"], "dimensions": ["region"],
            "period": {"kind": "whole_period", "window": "2025", "reference_date": "2026-01-01"},
            "where": [{"name": "year", "op": "eq", "value": 2025}],
            "having": [{"name": "revenue", "op": "gt", "value": 10}],
            "sort": [{"name": "revenue", "direction": "desc"}],
            "limit": 2, "limit_explicit": True}
    raw = json.dumps({"query": body}, separators=(",", ":"))
    db = sqlite3.connect(":memory:")
    try:
        db.execute('CREATE TABLE modelx (region TEXT, year INTEGER, revenue INTEGER)')
        db.executemany('INSERT INTO modelx VALUES (?, ?, ?)', [
            ("EU", 2025, 100), ("NA", 2025, 50), ("OTHER", 2025, 5),
            ("EU", 2024, 900), ("OTHER", 2024, 1000)])
        for complete in (raw, raw[:-1]):
            call = parse_tool_call(complete)
            assert db.execute(build_sql("modelx", call, {"revenue": "SUM"})).fetchall() == [
                ("EU", 100), ("NA", 50)]
        damaged = raw.replace('},"where"', ',"where"', 1)
        with pytest.raises(ToolCallParseError, match="period"):
            parse_tool_call(damaged)
    finally:
        db.close()


@pytest.mark.parametrize("tool,identity", [
    ("evaluate_kpi", "kpi_id"),
    ("preview_named_set", "named_set_id"),
])
@pytest.mark.parametrize("metadata,entry", [
    ("chart_type", {"type": "table"}),
    ("ambiguity", {"term": "year", "chosen": "2025"}),
    ("currency_warnings", {"measure": "revenue"}),
])
def test_specialized_metadata_cannot_hide_requested_scope(tool, identity, metadata, entry):
    body = {
        "model_id": "11111111-1111-1111-1111-111111111111",
        identity: "22222222-2222-2222-2222-222222222222",
        metadata: entry,
        "where": [{"name": "year", "op": "eq", "value": 2025}],
        "limit": 2,
    }
    complete = json.dumps({tool: body}, separators=(",", ":"))
    damaged = complete.replace('},"where"', ',"where"', 1)
    assert damaged != complete
    # Complete scope is unsupported; after missing an internal metadata closer,
    # the same scope would otherwise vanish into metadata the tool discards.
    for raw in (complete, damaged):
        with pytest.raises(ToolCallParseError):
            parse_tool_call(raw)

@pytest.mark.parametrize("metadata,entry", [
    ("chart_type", {"type": "table"}),
    ("ambiguity", {"term": "year", "chosen": "2025"}),
    ("currency_warnings", {"measure": "revenue"}),
])
def test_describe_model_metadata_cannot_hide_requested_scope(metadata, entry):
    body = {
        "model_id": "11111111-1111-1111-1111-111111111111",
        "answer": "Available fields are revenue and region.",
        metadata: entry,
        "where": [{"name": "year", "op": "eq", "value": 2025}],
        "limit": 2,
    }
    complete = json.dumps({"describe_model": body}, separators=(",", ":"))
    damaged = complete.replace('},"where"', ',"where"', 1)
    assert damaged != complete
    for raw in (complete, damaged):
        with pytest.raises(ToolCallParseError):
            parse_tool_call(raw)


def test_describe_model_valid_metadata_and_missing_final_wrapper_are_preserved():
    body = {
        "model_id": "11111111-1111-1111-1111-111111111111",
        "answer": "Available fields are revenue and region.",
        "chart_type": "table",
        "ambiguity": [{"term": "year", "chosen": "2025", "alternatives": [], "reason": "given"}],
        "currency_warnings": [{"measure": "revenue", "currency_dimension": "currency", "reason": "mixed"}],
    }
    complete = json.dumps({"describe_model": body}, separators=(",", ":"))
    for raw in (complete, complete[:-1]):
        call = parse_tool_call(raw)
        assert call.model_id == body["model_id"]
        assert call.answer == body["answer"]


def test_dimension_exprs_singleton_cannot_swallow_restrictions():
    body = {
        "model_id": "11111111-1111-1111-1111-111111111111",
        "measures": ["revenue"], "dimensions": ["region"],
        "dimension_exprs": {"name": "region"},
        "where": [{"name": "year", "op": "eq", "value": 2025}],
        "having": [{"name": "revenue", "op": "gt", "value": 10}],
        "sort": [{"name": "revenue", "direction": "desc"}],
        "limit": 2, "limit_explicit": True,
    }
    complete = json.dumps({"query": body}, separators=(",", ":"))
    damaged = complete.replace("},\"where\"", ",\"where\"", 1)
    assert damaged != complete
    # The complete witness itself has an invalid present container.
    # Malformed internal/final-wrapper variants must also reach correction.
    for raw in (complete, damaged, damaged[:-1]):
        with pytest.raises(ToolCallParseError, match="dimension_exprs"):
            parse_tool_call(raw)


def test_dimension_exprs_valid_list_replay_keeps_restrictions_and_known_answer():
    import sqlite3
    from src.exec.query import build_sql
    body = {
        "model_id": "11111111-1111-1111-1111-111111111111",
        "measures": ["revenue"], "dimensions": ["region"],
        "dimension_exprs": [{"name": "region"}],
        "where": [{"name": "year", "op": "eq", "value": 2025}],
        "having": [{"name": "revenue", "op": "gt", "value": 10}],
        "sort": [{"name": "revenue", "direction": "desc"}],
        "limit": 2, "limit_explicit": True,
    }
    complete = json.dumps({"query": body}, separators=(",", ":"))
    db = sqlite3.connect(":memory:")
    try:
        db.execute("CREATE TABLE modelx (region TEXT, year INTEGER, revenue INTEGER)")
        db.executemany("INSERT INTO modelx VALUES (?, ?, ?)", [
            ("EU", 2025, 100), ("NA", 2025, 50), ("OTHER", 2025, 5),
            ("EU", 2024, 900), ("OTHER", 2024, 1000),
        ])
        for raw in (complete, complete[:-1]):
            call = parse_tool_call(raw)
            assert call.where == body["where"] and call.having == body["having"]
            assert call.sort == body["sort"]
            assert call.limit == 2 and call.limit_explicit
            assert db.execute(build_sql("modelx", call, {"revenue": "SUM"})).fetchall() == [
                ("EU", 100), ("NA", 50),
            ]
    finally:
        db.close()


def test_dimension_exprs_absent_or_null_falls_back_and_other_nonlists_reject():
    for value in ("absent", None):
        body = {"model_id": "m1", "measures": ["revenue"], "dimensions": ["region"]}
        if value is None:
            body["dimension_exprs"] = None
        assert parse_tool_call(json.dumps({"query": body})).dimensions == ["region"]
    for value in ({"name": "region"}, "region", 1, False):
        body = {"model_id": "m1", "measures": ["revenue"], "dimensions": ["region"],
                "dimension_exprs": value}
        with pytest.raises(ToolCallParseError, match="dimension_exprs.*list"):
            parse_tool_call(json.dumps({"query": body}))


def test_recovered_query_rejects_executable_clauses_nested_in_question_slots():
    # G21-D678-001: wrapper recovery must not accept a query whose restrictions
    # were misplaced into descriptive slots and then silently omitted by SQL.
    import sqlite3

    from src.exec.query import build_sql

    body = {
        "model_id": "m1",
        "measures": ["revenue"],
        "dimensions": ["region"],
        "question_pattern": {
            "id": "ranking",
            "slots": {
                "measure": "revenue",
                "where": [{"name": "year", "op": "eq", "value": 2025}],
                "having": [{"name": "revenue", "op": "gt", "value": 10}],
                "sort": [{"name": "revenue", "direction": "desc"}],
                "limit": 2,
            },
        },
    }
    complete = json.dumps({"query": body}, separators=(",", ":"))
    damaged = complete[:-1]
    recovered = json.loads(damaged + "}")
    assert recovered["query"]["question_pattern"]["slots"]["where"]
    assert not any(key in recovered["query"] for key in ("where", "having", "sort", "limit"))

    db = sqlite3.connect(":memory:")
    try:
        db.execute("CREATE TABLE modelx (region TEXT, year INTEGER, revenue INTEGER)")
        db.executemany("INSERT INTO modelx VALUES (?, ?, ?)", [
            ("EU", 2025, 100), ("NA", 2025, 50),
            ("EU", 2024, 900), ("OTHER", 2024, 1000),
        ])
        with pytest.raises(ToolCallParseError, match="question_pattern.slots"):
            call = parse_tool_call(damaged)
            # If parsing accepts the recovered plan, this would execute an
            # unrestricted query with no WHERE/HAVING/ORDER/LIMIT clauses.
            db.execute(build_sql("modelx", call, {"revenue": "SUM"})).fetchall()
    finally:
        db.close()
