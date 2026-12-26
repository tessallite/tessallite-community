"""Regression tests for Bug-9766's flat-attribute-dimension scope.

Excel's native PivotTable subtotal/grand-total request for FLAT (non-
hierarchy) attribute dimensions -- e.g. dragging ``account_type`` and
``aml_flag`` into Rows together with subtotals on -- previously produced
blank rollup-row values: the gateway's subtotal-detection machinery only
recognized genuine multi-level HIERARCHIES (calendars), so no rollup query
ever ran for a plain attribute.

An initial attempt at this fix folded flat attributes directly into
``detect_subtotal_hierarchies``'s result list and was reverted before
shipping (see ``test_subtotal_engine.py``'s docstrings): doing so made
``bool(subtotal_hierarchies)`` -- which ALSO gates the semi-additive/
LAST_NON_EMPTY hidden-time-grain repair, the "no time dimension available"
fail-loud guard, and empty-axis-member restoration -- true for queries that
have nothing to do with time, producing wrong numbers and silently
swallowing a required fault.

A second attempt detected ANY self-qualified flat-attribute ``.Members``
request, including a LONE dimension with nothing else on its axis -- but
that is the exact same MDX shape Excel sends for an ordinary, no-subtotal
single-field PivotTable, so it wrongly refused several previously-working
flat-pivot LAST_NON_EMPTY queries as a fabricated subtotal-plus-LNE
conflict (caught by 4 failing tests in test_bug8750_8751_with_prelude_
execute.py / test_xmla_protocol_fidelity_h14.py / test_xmla_server_excel_
regressions.py).

The shipped fix only detects a flat-attribute rollup when 2+ dimensions are
CrossJoin'd on the SAME axis (the unambiguous signal, confirmed against the
real, DEBUG-log-captured Excel MDX for the reported bug), keeps detection
in a SEPARATE function/result list from real hierarchies so it never
affects LAST_NON_EMPTY gating, and reuses the existing tested grain-query/merge
machinery to actually compute subtotal values for the additive (non-LNE)
case. Bug-10617: a semi-additive measure is sent bare at every grain and
each value is the query-router's own answer there (see the tests at the end).
"""

from defusedxml import ElementTree as ET
from xml.etree.ElementTree import Element

import pytest

from src.dax import xmla_server
from lattice_fake import lattice_aware


def _execute_method(xml_body: str) -> Element:
    root = ET.fromstring(xml_body)
    method_el = xmla_server._find_method(root)
    assert method_el is not None
    return method_el


def _two_dim_rollup_statement(measure: str) -> str:
    """Excel's subtotal shape: two flat attribute dimensions CrossJoin'd on
    Rows, each drilled down from its All member (the native-all capture).
    The older capture used ``[(All)].Members`` sets, which are the All
    member alone since Bug-9776 (MDX standard)."""
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/">
  <soap:Body>
    <Execute xmlns="urn:schemas-microsoft-com:xml-analysis">
      <Command>
        <Statement>
          SELECT {{[Measures].[{measure}]}} ON COLUMNS,
          NON EMPTY CrossJoin(
            Hierarchize(AddCalculatedMembers({{DrilldownLevel({{[account_type].[account_type].[All]}})}})),
            Hierarchize(AddCalculatedMembers({{DrilldownLevel({{[aml_flag].[aml_flag].[All]}})}}))
          ) ON ROWS
          FROM [m]
        </Statement>
      </Command>
      <Properties><PropertyList><Catalog>m</Catalog></PropertyList></Properties>
    </Execute>
  </soap:Body>
</soap:Envelope>"""


def _two_dim_member_enumeration_statement() -> str:
    """Excel's field-add request before any value field exists."""
    return """<?xml version="1.0" encoding="UTF-8"?>
<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/">
  <soap:Body>
    <Execute xmlns="urn:schemas-microsoft-com:xml-analysis">
      <Command>
        <Statement>
          SELECT NON EMPTY CrossJoin(
            Hierarchize(AddCalculatedMembers({DrilldownLevel({[account_type].[account_type].[All]})})),
            Hierarchize(AddCalculatedMembers({DrilldownLevel({[aml_flag].[aml_flag].[All]})}))
          ) ON COLUMNS
          FROM [m]
        </Statement>
      </Command>
      <Properties><PropertyList>
        <Catalog>m</Catalog>
        <SspropInitAppName>Microsoft Excel</SspropInitAppName>
      </PropertyList></Properties>
    </Execute>
  </soap:Body>
</soap:Envelope>"""


def _lone_dim_statement(measure: str) -> str:
    """A SINGLE flat attribute alone on Rows -- the ordinary, no-subtotal
    shape that must keep working exactly as before this fix."""
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/">
  <soap:Body>
    <Execute xmlns="urn:schemas-microsoft-com:xml-analysis">
      <Command>
        <Statement>
          SELECT {{[Measures].[{measure}]}} ON COLUMNS,
          {{[account_type].[account_type].Members}} ON ROWS
          FROM [m]
        </Statement>
      </Command>
      <Properties><PropertyList><Catalog>m</Catalog></PropertyList></Properties>
    </Execute>
  </soap:Body>
</soap:Envelope>"""


@pytest.fixture
def flat_model(monkeypatch):
    async def fake_resolve_model_id(catalog, tenant_slug, jwt_token):
        xmla_server._remember_model_slug("model-1", {"slug": "m"})
        return "model-1", "project-1", None, None

    async def fake_get_model_measures(model_id, tenant_slug, jwt_token, project_id="", **kw):
        return [{"name": "base_amount", "default_agg": "sum"}]

    async def fake_get_model_dimensions(model_id, tenant_slug, jwt_token, project_id="", **kw):
        return [{"name": "account_type"}, {"name": "aml_flag"}]

    monkeypatch.setattr(xmla_server, "_resolve_model_id", fake_resolve_model_id)
    monkeypatch.setattr(xmla_server, "get_model_measures", fake_get_model_measures)
    monkeypatch.setattr(xmla_server, "get_model_dimensions", fake_get_model_dimensions)


@pytest.mark.asyncio
@pytest.mark.parametrize(("target", "expected"), [
    ("", {"All": 100, "CREDIT": 90, "DEBIT": 10}),
    (", [account_type].[account_type].[(All)]", {"All": 100, "CREDIT": 90, "DEBIT": 10}),
    (", [Dimensions].[account_type].[account_type]", {"All": 100}),
    (", [account_type].[account_type].[unknown]", None),
    (", [aml_flag].[aml_flag].[(All)]", None),
    (",,0", {"All": 100, "CREDIT": 90, "DEBIT": 10}),  # Bug-19595
    (",,1", None),
])
async def test_flat_drilldown_respects_target_level(monkeypatch, flat_model, target, expected):
    async def execute(model_id, sql, *args, **kwargs):
        if '"account_type"' in sql:
            return {
                "columns": ["account_type", "base_amount"],
                "rows": [{"account_type": "CREDIT", "base_amount": 90},
                         {"account_type": "DEBIT", "base_amount": 10}],
            }
        return {"columns": ["base_amount"], "rows": [{"base_amount": 100}]}

    calls = []
    query = lattice_aware(execute, calls)

    async def deployed_query(**kwargs):
        result = await query(**kwargs)
        return {**result, "truncated": False, "executed_deployed_version_id": "v1", "executed_deploy_epoch": 1}

    monkeypatch.setattr(xmla_server, "execute_query", deployed_query)
    statement = _lone_dim_statement("base_amount").replace(
        "{[account_type].[account_type].Members}",
        f"DrilldownLevel({{[account_type].[account_type].[All]}}{target})",
    )
    response = await xmla_server._handle_execute(
        _execute_method(statement), tenant_slug="demo", jwt_token="token", session_id="flat-target",
    )
    root = ET.fromstring(response.body)
    if expected is None:
        assert root.find(".//{*}Fault") is not None
        assert not calls
        return
    assert root.find(".//{*}Fault") is None, response.body
    members = root.findall(".//{*}Axis[@name='Axis1']//{*}Member/{*}UName")
    cells = root.findall(".//{*}CellData/{*}Cell")
    assert len(members) == len(cells) == len(expected)
    if len(expected) == 1:
        assert len(calls) == 1
    assert {
        members[int(cell.attrib["CellOrdinal"])].text: float(cell.findtext("{*}Value"))
        for cell in cells
    } == {f"[Dimensions].[account_type].[{key}]": amount for key, amount in expected.items()}


@pytest.mark.asyncio
async def test_flat_attribute_rollup_produces_subtotal_and_grand_total(monkeypatch, flat_model):
    """The core Bug-9766 fix: a two-dimension flat-attribute rollup with an
    ADDITIVE (non-LNE) measure must actually compute and return the
    subtotal/grand-total values, not leave them blank."""
    sql_calls: list[str] = []

    async def fake_execute_query(model_id, sql, tenant_slug, jwt_token, protocol="dax", **_kw):
        has_account_type = '"account_type"' in sql
        has_aml_flag = '"aml_flag"' in sql
        has_group_by = "GROUP BY" in sql
        if has_group_by and has_account_type and has_aml_flag:
            # The original detail query (both dims at leaf grain).
            return {
                "columns": ["account_type", "aml_flag", "base_amount"],
                "rows": [
                    {"account_type": "CREDIT", "aml_flag": "False", "base_amount": 90},
                    {"account_type": "CREDIT", "aml_flag": "True", "base_amount": 10},
                ],
            }
        if has_group_by and has_account_type:
            # Subtotal grain: account_type detail, aml_flag rolled up.
            return {
                "columns": ["account_type", "base_amount"],
                "rows": [{"account_type": "CREDIT", "base_amount": 100}],
            }
        if has_group_by and has_aml_flag:
            # Bug-9845: the All-account x aml_flag family is part of the
            # requested CrossJoin and is served like any other grain.
            return {
                "columns": ["aml_flag", "base_amount"],
                "rows": [
                    {"aml_flag": "False", "base_amount": 90},
                    {"aml_flag": "True", "base_amount": 10},
                ],
            }
        # Grand Total: no GROUP BY at all.
        return {"columns": ["base_amount"], "rows": [{"base_amount": 100}]}

    monkeypatch.setattr(
        xmla_server, "execute_query",
        lattice_aware(fake_execute_query, sql_calls),
    )

    response = await xmla_server._handle_execute(
        _execute_method(_two_dim_rollup_statement("base_amount")),
        tenant_slug="demo",
        jwt_token="token",
        session_id="sid-flatattr-1",
    )
    body = response.body.decode("utf-8")

    assert response.status_code == 200
    assert "<soap11env:Fault>" not in body
    # Detail leaf values.
    assert '<Value xsi:type="xsd:double">90.0</Value>' in body
    assert '<Value xsi:type="xsd:double">10.0</Value>' in body
    # Subtotal (account_type grand total across aml_flag) and grand total.
    assert '<Value xsi:type="xsd:double">100.0</Value>' in body
    # The full CrossJoin the client asked for (Bug-9845) is still served:
    # both single-field subtotal grains AND the grand total. The inner-only
    # grain was once pruned because ordinal-positioned cells shifted
    # (Bug-9244); on the native-All contract cells follow tuples, so every
    # grain is served.
    #
    # The three subtotal grains and the detail arrive in a single response.
    assert len(sql_calls) == 1


@pytest.mark.asyncio
async def test_bug_9837_measureless_field_add_synthesizes_required_grand_total(monkeypatch):
    """Adding a second row field must not fault before a measure is selected."""
    sql_calls: list[str] = []

    async def fake_resolve_model_id(catalog, tenant_slug, jwt_token):
        xmla_server._remember_model_slug("model-1", {"slug": "m"})
        return "model-1", "project-1", None, None

    async def fake_get_model_measures(model_id, tenant_slug, jwt_token, project_id="", **kw):
        return [{"name": "base_amount", "default_agg": "sum"}]

    async def fake_get_model_dimensions(model_id, tenant_slug, jwt_token, project_id="", **kw):
        return [{"name": "account_type"}, {"name": "aml_flag"}]

    async def fake_execute_query(model_id, sql, tenant_slug, jwt_token, protocol="dax", **_kw):
        has_account_type = '"account_type"' in sql
        has_aml_flag = '"aml_flag"' in sql
        if has_account_type and has_aml_flag:
            return {
                "columns": ["account_type", "aml_flag"],
                "rows": [
                    {"account_type": "CREDIT", "aml_flag": "False"},
                    {"account_type": "CREDIT", "aml_flag": "True"},
                ],
            }
        if has_account_type:
            return {
                "columns": ["account_type"],
                "rows": [{"account_type": "CREDIT"}],
            }
        if has_aml_flag:
            # Bug-9845: the inner-only structural grain is requested too.
            return {
                "columns": ["aml_flag"],
                "rows": [{"aml_flag": "False"}, {"aml_flag": "True"}],
            }
        pytest.fail("measureless grand total must be structural, not source SQL")

    monkeypatch.setattr(xmla_server, "_resolve_model_id", fake_resolve_model_id)
    monkeypatch.setattr(xmla_server, "get_model_measures", fake_get_model_measures)
    monkeypatch.setattr(xmla_server, "get_model_dimensions", fake_get_model_dimensions)
    monkeypatch.setattr(xmla_server, "execute_query", lattice_aware(fake_execute_query, sql_calls))

    response = await xmla_server._handle_execute(
        _execute_method(_two_dim_member_enumeration_statement()),
        tenant_slug="demo",
        jwt_token="token",
        session_id="sid-bug-9837-measureless",
    )
    body = response.body.decode("utf-8")

    assert response.status_code == 200
    assert "<soap11env:Fault>" not in body
    assert "<Caption>CREDIT</Caption>" in body
    assert "<Caption>False</Caption>" in body
    assert "<Caption>True</Caption>" in body
    # The three non-empty grouping grains share one read. The empty All grain
    # is structural, so it does not need a query.
    assert len(sql_calls) == 1


@pytest.mark.asyncio
async def test_bug_9837_required_multi_subtotal_failure_faults_whole_execute(monkeypatch):
    """A missing required grain must never be returned as a partial cube."""
    async def fake_resolve_model_id(catalog, tenant_slug, jwt_token):
        xmla_server._remember_model_slug("model-1", {"slug": "m"})
        return "model-1", "project-1", None, None

    async def fake_get_model_measures(model_id, tenant_slug, jwt_token, project_id="", **kw):
        return [{"name": "base_amount", "default_agg": "sum"}]

    async def fake_get_model_dimensions(model_id, tenant_slug, jwt_token, project_id="", **kw):
        return [{"name": "account_type"}, {"name": "aml_flag"}]

    async def fake_execute_query(model_id, sql, tenant_slug, jwt_token, protocol="dax", **_kw):
        has_account_type = '"account_type"' in sql
        has_aml_flag = '"aml_flag"' in sql
        if "GROUP BY" in sql and has_account_type and has_aml_flag:
            return {
                "columns": ["account_type", "aml_flag", "base_amount"],
                "rows": [{
                    "account_type": "CREDIT",
                    "aml_flag": "False",
                    "base_amount": 90,
                }],
            }
        if "GROUP BY" in sql and has_account_type:
            raise RuntimeError("database exploded with private detail")
        return {"columns": ["base_amount"], "rows": [{"base_amount": 90}]}

    monkeypatch.setattr(xmla_server, "_resolve_model_id", fake_resolve_model_id)
    monkeypatch.setattr(xmla_server, "get_model_measures", fake_get_model_measures)
    monkeypatch.setattr(xmla_server, "get_model_dimensions", fake_get_model_dimensions)
    monkeypatch.setattr(xmla_server, "execute_query", fake_execute_query)

    response = await xmla_server._handle_execute(
        _execute_method(_two_dim_rollup_statement("base_amount")),
        tenant_slug="demo",
        jwt_token="token",
        session_id="sid-required-grain-failure",
    )
    body = response.body.decode("utf-8")

    assert "<soap11env:Fault" in body
    assert "A required subtotal query failed" in body
    assert "database exploded" not in body
    assert "<Messages" not in body


@pytest.mark.asyncio
async def test_bug_9837_required_single_hierarchy_grain_failure_faults_whole_execute(monkeypatch):
    """The same fail-whole contract applies to a single real hierarchy."""
    from src.dax import subtotal_engine

    async def fake_resolve_model_id(catalog, tenant_slug, jwt_token):
        xmla_server._remember_model_slug("model-1", {"slug": "m"})
        return "model-1", "project-1", None, None

    async def fake_get_model_measures(model_id, tenant_slug, jwt_token, project_id="", **kw):
        return [{"name": "base_amount", "default_agg": "sum"}]

    async def fake_get_model_dimensions(model_id, tenant_slug, jwt_token, project_id="", **kw):
        return [{"name": "region_key", "source_column_id": "col-region"}]

    async def fake_get_model_hierarchies(
        model_id, tenant_slug, jwt_token, project_id="", include_details=True, **kw,
    ):
        return [{
            "id": "h-geography",
            "name": "Geography",
            "levels": [{
                "ordinal": 0,
                "name": "Region",
                "key_attribute": {"id": "col-region", "source": "physical_column"},
            }],
        }]

    async def fake_execute_query(model_id, sql, tenant_slug, jwt_token, protocol="dax", **_kw):
        if '"region_key"' in sql:
            return {
                "columns": ["region_key", "base_amount"],
                "rows": [{
                    "region_key": "EMEA",
                    "base_amount": 90,
                }],
            }
        raise RuntimeError("private hierarchy failure")

    monkeypatch.setattr(xmla_server, "_resolve_model_id", fake_resolve_model_id)
    monkeypatch.setattr(xmla_server, "get_model_measures", fake_get_model_measures)
    monkeypatch.setattr(xmla_server, "get_model_dimensions", fake_get_model_dimensions)
    monkeypatch.setattr(xmla_server, "get_model_hierarchies", fake_get_model_hierarchies)
    monkeypatch.setattr(xmla_server, "execute_query", fake_execute_query)
    monkeypatch.setattr(
        subtotal_engine,
        "detect_subtotal_hierarchies",
        lambda *_args, **_kwargs: [subtotal_engine.SubtotalHierarchy(
            hierarchy_name="Geography",
            mdx_dim_name="Geography",
            mdx_hier_name="Geography",
            levels=[subtotal_engine.SubtotalLevel(
                name="Region",
                ordinal=0,
                dim_name="region_key",
            )],
            axis=1,
        )],
    )

    statement = """<?xml version="1.0" encoding="UTF-8"?>
<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/">
  <soap:Body>
    <Execute xmlns="urn:schemas-microsoft-com:xml-analysis">
      <Command><Statement>
        SELECT {[Measures].[base_amount]} ON COLUMNS,
        NON EMPTY Hierarchize(AddCalculatedMembers({DrilldownLevel({[Geography].[Geography].[All]})})) ON ROWS
        FROM [m]
      </Statement></Command>
      <Properties><PropertyList><Catalog>m</Catalog></PropertyList></Properties>
    </Execute>
  </soap:Body>
</soap:Envelope>"""

    response = await xmla_server._handle_execute(
        _execute_method(statement),
        tenant_slug="demo",
        jwt_token="token",
        session_id="sid-required-single-grain-failure",
    )
    body = response.body.decode("utf-8")

    assert "<soap11env:Fault" in body
    assert "A required subtotal query failed" in body
    assert "private hierarchy failure" not in body
    assert "<Messages" not in body


# Bug-10617: a semi-additive measure (here a closing balance) is sent BARE to
# the query-router at every grain, so each cell, subtotal and grand total is
# the router's own answer at that grain (Bug-10610: total each date across the
# members, then the period rule). The gateway no longer re-derives balances
# from detail cells with its own peer rule, adds a hidden time grain, or
# refuses rollup shapes it could not re-derive. These tests replace the
# Bug-9766/9768 expectations that pinned that client-side rule (intentional
# contract change, declared in Bug-10617).

_SEMI_MEASURE = [{
    "name": "ending_balance",
    "default_agg": "last_non_empty",
    "semi_additive_behavior": "last_non_empty",
}]


def _group_by_columns(sql: str) -> tuple[str, ...]:
    import re

    match = re.search(r"GROUP BY (.+?)(?: ORDER BY|$)", sql)
    if not match:
        # Like the real router: a bare measure with no GROUP BY is a row read
        # (one value per fact row), never the grand total.
        raise AssertionError(f"grand total without GROUP BY (): {sql}")
    if match.group(1).strip() == "()":
        return ()
    return tuple(sorted(c.strip().strip('"') for c in match.group(1).split(",")))


def _router_fake(answers: dict[tuple[str, ...], list[dict]], sql_calls: list[str]):
    """Serve declared member domains and the router's balance for each grain."""

    async def fake(model_id, sql, tenant_slug, jwt_token, protocol="dax", **kw):
        assert not kw.get("grouping_sets"), sql
        assert 'SUM("ending_balance")' not in sql, sql
        grain = _group_by_columns(sql.partition(" LIMIT ")[0])
        rows = answers[grain]
        columns = list(grain)
        if '"ending_balance"' in sql:
            sql_calls.append(sql)
            columns.append("ending_balance")
        else:
            rows = [{column: row[column] for column in columns} for row in rows]
        return {
            "columns": columns, "rows": rows, "truncated": False,
            "executed_deployed_version_id": "v1", "executed_deploy_epoch": 1,
        }

    return fake


@pytest.mark.asyncio
async def test_lone_flat_attribute_with_semi_additive_measure_reads_the_router_value(
    monkeypatch,
):
    """A single flat attribute with a closing-balance measure sends the bare
    measure at the attribute's grain -- no hidden time grain, no client-side
    collapse -- and shows the router's value."""
    sql_calls: list[str] = []

    async def fake_resolve_model_id(catalog, tenant_slug, jwt_token):
        xmla_server._remember_model_slug("model-1", {"slug": "m"})
        return "model-1", "project-1", None, None

    async def fake_get_model_measures(model_id, tenant_slug, jwt_token, project_id="", **kw):
        return _SEMI_MEASURE

    async def fake_get_model_dimensions(model_id, tenant_slug, jwt_token, project_id="", **kw):
        return [
            {"name": "account_type"},
            {
                "name": "business_month",
                "dimension_kind": "time",
                "is_time_dim": True,
                "time_grain": "month",
            },
        ]

    monkeypatch.setattr(xmla_server, "_resolve_model_id", fake_resolve_model_id)
    monkeypatch.setattr(xmla_server, "get_model_measures", fake_get_model_measures)
    monkeypatch.setattr(xmla_server, "get_model_dimensions", fake_get_model_dimensions)
    monkeypatch.setattr(xmla_server, "execute_query", _router_fake(
        {("account_type",): [{"account_type": "CREDIT", "ending_balance": 120}]},
        sql_calls,
    ))

    response = await xmla_server._handle_execute(
        _execute_method(_lone_dim_statement("ending_balance")),
        tenant_slug="demo",
        jwt_token="token",
        session_id="sid-flatattr-lone",
    )
    body = response.body.decode("utf-8")

    assert response.status_code == 200
    assert "<soap11env:Fault>" not in body
    assert len(sql_calls) == 1
    assert sql_calls[0].startswith(
        'SELECT "account_type", "ending_balance" FROM "m" GROUP BY "account_type"'
    )
    assert "business_month" not in sql_calls[0]
    assert '<Value xsi:type="xsd:double">120.0</Value>' in body


@pytest.mark.asyncio
@pytest.mark.parametrize("with_time_dimension", [True, False])
async def test_flat_attribute_rollup_with_semi_additive_measure_serves_each_grain_from_the_router(
    monkeypatch, with_time_dimension,
):
    """Two flat attributes CrossJoin'd with subtotals (Bug-9766 shape). Each
    rollup grain is the router's answer at that grain. The grand total (190)
    is NOT the sum of the subtotals (150 + 70): balances of members whose last
    dates differ are not added across time. Previously this shape was refused
    (and refused again without time metadata)."""
    sql_calls: list[str] = []

    async def fake_resolve_model_id(catalog, tenant_slug, jwt_token):
        xmla_server._remember_model_slug("model-1", {"slug": "m"})
        return "model-1", "project-1", None, None

    async def fake_get_model_measures(model_id, tenant_slug, jwt_token, project_id="", **kw):
        return _SEMI_MEASURE

    async def fake_get_model_dimensions(model_id, tenant_slug, jwt_token, project_id="", **kw):
        dims = [{"name": "account_type"}, {"name": "aml_flag"}]
        if with_time_dimension:
            dims.append({
                "name": "business_month",
                "dimension_kind": "time",
                "is_time_dim": True,
                "time_grain": "month",
            })
        return dims

    answers = {
        ("account_type", "aml_flag"): [
            {"account_type": "CREDIT", "aml_flag": "False", "ending_balance": 100},
            {"account_type": "CREDIT", "aml_flag": "True", "ending_balance": 50},
            {"account_type": "DEBIT", "aml_flag": "False", "ending_balance": 70},
        ],
        ("account_type",): [
            {"account_type": "CREDIT", "ending_balance": 150},
            {"account_type": "DEBIT", "ending_balance": 70},
        ],
        ("aml_flag",): [
            {"aml_flag": "False", "ending_balance": 140},
            {"aml_flag": "True", "ending_balance": 50},
        ],
        (): [{"ending_balance": 190}],
    }
    monkeypatch.setattr(xmla_server, "_resolve_model_id", fake_resolve_model_id)
    monkeypatch.setattr(xmla_server, "get_model_measures", fake_get_model_measures)
    monkeypatch.setattr(xmla_server, "get_model_dimensions", fake_get_model_dimensions)
    monkeypatch.setattr(xmla_server, "execute_query", _router_fake(answers, sql_calls))

    response = await xmla_server._handle_execute(
        _execute_method(_two_dim_rollup_statement("ending_balance")),
        tenant_slug="demo",
        jwt_token="token",
        session_id="sid-flatattr-2",
    )
    body = response.body.decode("utf-8")

    assert response.status_code == 200
    assert "<soap11env:Fault" not in body
    assert not any("business_month" in sql for sql in sql_calls)
    # Every planned grain reached the router: detail, two subtotals, total.
    grains = {_group_by_columns(sql) for sql in sql_calls}
    assert set(answers) <= grains
    for value in ("100.0", "50.0", "70.0", "150.0", "140.0", "190.0"):
        assert f">{value}</Value>" in body, value
    assert ">220.0</Value>" not in body


@pytest.mark.asyncio
async def test_two_hierarchies_with_semi_additive_measure_serve_router_values(monkeypatch):
    """Two non-temporal hierarchies with a closing balance: previously refused
    for lack of a temporal ordering axis. The router owns the period rule
    (over the model's date), so every grain is its answer."""
    sql_calls: list[str] = []

    async def fake_resolve_model_id(catalog, tenant_slug, jwt_token):
        xmla_server._remember_model_slug("model-1", {"slug": "m"})
        return "model-1", "project-1", None, None

    async def fake_get_model_measures(model_id, tenant_slug, jwt_token, project_id="", **kw):
        return _SEMI_MEASURE

    async def fake_get_model_dimensions(model_id, tenant_slug, jwt_token, project_id="", **kw):
        return [
            {"name": "region_key", "source_column_id": "col-region"},
            {"name": "product_key", "source_column_id": "col-product"},
        ]

    async def fake_get_model_hierarchies(
        model_id, tenant_slug, jwt_token, project_id="", include_details=True, **kw,
    ):
        return [
            {
                "id": "h-geo",
                "name": "Geography",
                "levels": [
                    {"ordinal": 0, "name": "Region",
                     "key_attribute": {"id": "col-region", "source": "physical_column"}},
                ],
            },
            {
                "id": "h-prod",
                "name": "Product",
                "levels": [
                    {"ordinal": 0, "name": "ProductLine",
                     "key_attribute": {"id": "col-product", "source": "physical_column"}},
                ],
            },
        ]

    answers = {
        ("product_key", "region_key"): [
            {"region_key": "US", "product_key": "Widgets", "ending_balance": 100},
            {"region_key": "DE", "product_key": "Widgets", "ending_balance": 40},
        ],
        ("region_key",): [
            {"region_key": "US", "ending_balance": 100},
            {"region_key": "DE", "ending_balance": 40},
        ],
        ("product_key",): [{"product_key": "Widgets", "ending_balance": 110}],
        (): [{"ending_balance": 110}],
    }
    monkeypatch.setattr(xmla_server, "_resolve_model_id", fake_resolve_model_id)
    monkeypatch.setattr(xmla_server, "get_model_measures", fake_get_model_measures)
    monkeypatch.setattr(xmla_server, "get_model_dimensions", fake_get_model_dimensions)
    monkeypatch.setattr(xmla_server, "get_model_hierarchies", fake_get_model_hierarchies)
    monkeypatch.setattr(xmla_server, "execute_query", _router_fake(answers, sql_calls))

    execute = """<?xml version="1.0" encoding="UTF-8"?>
<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/">
  <soap:Body>
    <Execute xmlns="urn:schemas-microsoft-com:xml-analysis">
      <Command>
        <Statement>
          SELECT {[Measures].[ending_balance]} ON COLUMNS,
          NON EMPTY CrossJoin(
            Hierarchize(AddCalculatedMembers({DrilldownLevel({[Geography].[Geography].[All]})})),
            Hierarchize(AddCalculatedMembers({DrilldownLevel({[Product].[Product].[All]})}))
          ) ON ROWS
          FROM [m]
        </Statement>
      </Command>
      <Properties><PropertyList><Catalog>m</Catalog></PropertyList></Properties>
    </Execute>
  </soap:Body>
</soap:Envelope>"""

    response = await xmla_server._handle_execute(
        _execute_method(execute),
        tenant_slug="demo",
        jwt_token="token",
        session_id="sid-tworhier",
    )
    body = response.body.decode("utf-8")

    assert response.status_code == 200
    assert "<soap11env:Fault" not in body
    assert set(answers) <= {_group_by_columns(sql) for sql in sql_calls}
    for value in ("100.0", "40.0", "110.0"):
        assert f">{value}</Value>" in body, value
    # The client-side peer rule would have added the regions: 140.
    assert ">140.0</Value>" not in body


@pytest.mark.asyncio
async def test_calendar_region_rollup_uses_the_routers_closing_balance(monkeypatch):
    """Calendar x Region with a closing balance (the Bug-9768 shape).

    CA has a value only in January. The router's grand total is the total on
    the last date on which any member has a value: US 30 + DE 20 = 50. The
    removed client-side peer rule added CA's stale January value (57).
    Each grain needs the router to apply the period rule separately."""
    sql_calls: list[str] = []

    async def fake_resolve_model_id(catalog, tenant_slug, jwt_token):
        xmla_server._remember_model_slug("model-1", {"slug": "m"})
        return "model-1", "project-1", None, None

    async def fake_get_model_measures(model_id, tenant_slug, jwt_token, project_id="", **kw):
        return _SEMI_MEASURE

    async def fake_get_model_dimensions(model_id, tenant_slug, jwt_token, project_id="", **kw):
        return [
            {
                "name": "cal_day",
                "source_column_id": "col-date",
                "dimension_kind": "time",
                "is_time_dim": True,
                "time_grain": "day",
            },
            {
                "name": "region_key",
                "source_column_id": "col-region",
                "dimension_kind": "geo",
            },
        ]

    async def fake_get_model_hierarchies(
        model_id, tenant_slug, jwt_token, project_id="", include_details=True, **kw,
    ):
        return [
            {
                "id": "h-calendar",
                "name": "Calendar",
                "dimension_kind": "time",
                "levels": [{
                    "ordinal": 0,
                    "name": "Day",
                    "time_unit": "day",
                    "key_attribute": {"id": "col-date", "source": "physical_column"},
                }],
            },
            {
                "id": "h-region",
                "name": "Region",
                "dimension_kind": "geo",
                "levels": [{
                    "ordinal": 0,
                    "name": "Region",
                    "key_attribute": {"id": "col-region", "source": "physical_column"},
                }],
            },
        ]

    answers = {
        ("cal_day", "region_key"): [
            {"cal_day": "2024-01-15", "region_key": "US", "ending_balance": 10},
            {"cal_day": "2024-02-15", "region_key": "US", "ending_balance": 30},
            {"cal_day": "2024-02-15", "region_key": "DE", "ending_balance": 20},
            {"cal_day": "2024-01-15", "region_key": "CA", "ending_balance": 7},
        ],
        ("cal_day",): [
            {"cal_day": "2024-01-15", "ending_balance": 17},
            {"cal_day": "2024-02-15", "ending_balance": 50},
        ],
        ("region_key",): [
            {"region_key": "US", "ending_balance": 30},
            {"region_key": "DE", "ending_balance": 20},
            {"region_key": "CA", "ending_balance": 7},
        ],
        (): [{"ending_balance": 50}],
    }
    monkeypatch.setattr(xmla_server, "_resolve_model_id", fake_resolve_model_id)
    monkeypatch.setattr(xmla_server, "get_model_measures", fake_get_model_measures)
    monkeypatch.setattr(xmla_server, "get_model_dimensions", fake_get_model_dimensions)
    monkeypatch.setattr(xmla_server, "get_model_hierarchies", fake_get_model_hierarchies)
    monkeypatch.setattr(xmla_server, "execute_query", _router_fake(answers, sql_calls))

    statement = """<?xml version="1.0" encoding="UTF-8"?>
<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/">
  <soap:Body>
    <Execute xmlns="urn:schemas-microsoft-com:xml-analysis">
      <Command>
        <Statement>
          SELECT {[Measures].[ending_balance]} ON COLUMNS,
          NON EMPTY CrossJoin(
            Hierarchize(AddCalculatedMembers({DrilldownLevel({[Calendar].[Calendar].[All]})})),
            Hierarchize(AddCalculatedMembers({DrilldownLevel({[Region].[Region].[All]})}))
          ) ON ROWS
          FROM [m]
        </Statement>
      </Command>
      <Properties><PropertyList><Catalog>m</Catalog></PropertyList></Properties>
    </Execute>
  </soap:Body>
</soap:Envelope>"""

    response = await xmla_server._handle_execute(
        _execute_method(statement),
        tenant_slug="demo",
        jwt_token="token",
        session_id="sid-bug-9768-supported",
    )
    body = response.body.decode("utf-8")

    assert response.status_code == 200
    assert "<soap11env:Fault>" not in body
    for value in ("17.0", "50.0", "30.0", "20.0", "7.0"):
        assert f">{value}</Value>" in body, value
    assert ">57.0</Value>" not in body
    # February subtotal and the grand total are both the router's 50.
    assert body.count(">50.0</Value>") == 2
    assert len(sql_calls) == len(answers)
    assert {_group_by_columns(sql) for sql in sql_calls} == set(answers)
