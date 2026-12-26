from datetime import date, datetime, time
from decimal import Decimal
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from shared.typed_member_ref import JSON_NULL_MEMBER
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from starlette.responses import Response

from src.dax import xmla_server as xmla
from src.dax.cube_model import hierarchy_unique_name_for
from src.dax.mdx_literals import _where_literal
from src.dax.member_uname import canonical_member_uname, member_filter_matches, parse_member_uname


@pytest.mark.asyncio
async def test_report_set_uses_scoped_execute_and_refuses_mixed_axes(monkeypatch):
    model, version, persona, group = (str(uuid4()) for _ in range(4))
    field = {"name": "Region", "data_type": "text"}
    names = ["[Region].[Region].[We]]st]", "[Region].[Region].[South]"]

    async def metadata(**scope):
        assert scope["persona_id"] == persona
        return [], [field, {"name": "Store"}], []

    async def admit(tenant):
        assert tenant == "demo"

    async def execute(method, tenant, bearer, *args, **kwargs):
        assert (tenant, bearer) == ("demo", "viewer")
        assert xmla._parse_properties(method)["Catalog"] == model
        assert "[Priority]]Accounts]" in method.find(".//Statement").text
        scope = xmla.xmla_query_scope.get()
        assert scope["model_personas"][model] == persona
        assert scope["deployed_versions"][model] == version
        assert scope["fact_group_id"] == group
        tuples = "".join(f"<Tuple><Member><UName>{name}</UName></Member></Tuple>" for name in names)
        return Response(f'<Axis name="Axis0">{tuples}</Axis>')

    monkeypatch.setattr(xmla, "_load_model_metadata_cached", metadata)
    monkeypatch.setattr(xmla, "_tenant_from_jwt", lambda token: "demo")
    monkeypatch.setattr(xmla, "check_gateway_query_ingress", admit)
    monkeypatch.setattr(xmla, "_handle_execute", execute)
    app = FastAPI()
    app.include_router(xmla.router)
    payload = dict(model_id=model, project_id=str(uuid4()), deployed_version_id=version,
                   persona_id=persona, fact_group_id=group, name="Priority]Accounts")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://gateway",
                           headers={"Authorization": "Bearer viewer"}) as client:
        result = await client.post("/report-set/members", json=payload)
        assert result.status_code == 200, result.text
        assert result.json()["bind_dimension"] == "Region"
        assert [row["key"] for row in result.json()["items"]] == ["We]st", "South"]
        names.append("[Store].[Store].[Main]")
        mixed = await client.post("/report-set/members", json=payload)
        assert (mixed.status_code, mixed.json()["detail"]) == (422, xmla.REPORT_SET_NOT_ONE_DIMENSION)

        worksheet = {k: v for k, v in payload.items() if k != "name"}
        worksheet.update(dimension="Region", list_type="number")
        identifier = uuid4()
        for kind, values, predicates in [
            ("decimal(38,20)", [Decimal("1.25000000000000000001"), Decimal("2.50")],
             ["1.25000000000000000001", "2.5"]),
            ("bigint", [9007199254740993], ["9007199254740993"]),
            ("date", [date(2024, 2, 29)], ["2024-02-29"]),
            ("timestamp", [datetime(2024, 2, 29, 1, 2)], ["2024-02-29T01:02:00"]),
            ("time", [time(1, 2)], ["01:02:00"]),
            ("uuid", [identifier], [str(identifier)]),
            ("text", ["7"], ["7"]),
            ("BOOL", [True, False], [True, False]),
            ("jsonb", [7, "7"], ["7", '"7"']),
        ]:
            monkeypatch.setenv("TESSALLITE_XMLA_FIELD_LIST_GROUPING", "false" if kind == "bigint" else "true")
            field.update(data_type=kind, is_time_dim=kind == "date")
            wire = hierarchy_unique_name_for(field)
            names[:] = [canonical_member_uname(wire, "Region", [v], is_multi_level=False) for v in values]
            result = await client.post("/report-set/members", json=payload)
            assert result.status_code == 200, result.text
            assert result.json()["bind_dimension"] == "Region"
            operands = [row["key"] for row in result.json()["items"]]
            assert operands == predicates
            for value, name, operand in zip(values, names, operands, strict=True):
                if kind == "BOOL":
                    assert type(operand) is bool
                    assert _where_literal(operand, kind) == ("TRUE" if value else "FALSE")
                numeric = type(value) in (int, Decimal)
                worksheet.update(values=[operand if kind == "jsonb" else str(value)],
                                 list_type="number" if numeric else "string")
                result = await client.post("/report-set/members", json=worksheet)
                assert result.status_code == 200, result.text
                assert result.json()["member_refs"] == [name]
                reference = result.json()["member_refs"][0]
                assert parse_member_uname(reference)[3] == [value]
                if kind == "jsonb" and value == 7:
                    assert not member_filter_matches(
                        reference, candidate_hier_bracket=wire, candidate_level_name="Region",
                        candidate_key_path=["7"], candidate_caption="7",
                    )

        # SQL literal contents, the corresponding discovery keys and Amount.
        members = [
            ("7", 7, 20), ('"7"', "7", 10), (r'"\"7\""', '"7"', 90),
            ('{"x":[7]}', {"x": [7]}, 40), ("null", JSON_NULL_MEMBER, 50),
        ]
        worksheet.update(list_type="string")
        for literal, key, expected in members:
            worksheet.update(values=[literal])
            result = await client.post("/report-set/members", json=worksheet)
            assert result.status_code == 200, result.text
            ref, = result.json()["member_refs"]
            assert ref == canonical_member_uname(wire, "Region", [key], is_multi_level=False)
            assert sum(amount for _, candidate, amount in members if member_filter_matches(
                ref, candidate_hier_bracket=wire, candidate_level_name="Region",
                candidate_key_path=[candidate],
            )) == expected
        worksheet.update(values=['"7"', "unquoted"])
        assert (await client.post("/report-set/members", json=worksheet)).status_code == 422

        worksheet.update(list_type="number", values=["7", None])
        result = await client.post("/report-set/members", json=worksheet)
        assert result.status_code == 200, result.text
        assert result.json()["member_refs"] == [
            canonical_member_uname(wire, "Region", [key], is_multi_level=False)
            for key in (7, None)
        ]
        for invalid in ("null", "true", '"7"'):
            worksheet.update(values=["7", invalid])
            assert (await client.post("/report-set/members", json=worksheet)).status_code == 422

        field.update(data_type="bigint")
        worksheet.update(values=["7", "invalid"])
        assert (await client.post("/report-set/members", json=worksheet)).status_code == 422
        # A numeric SQL literal selects by exact value, so 7.0 is integer 7;
        # SQL NULL is its own member. A fraction never becomes an integer.
        wire = hierarchy_unique_name_for(field)
        worksheet.update(list_type="number", values=["7.0", "9007199254740993.00", None])
        result = await client.post("/report-set/members", json=worksheet)
        assert result.status_code == 200, result.text
        assert result.json()["member_refs"] == [
            canonical_member_uname(wire, "Region", [value], is_multi_level=False)
            for value in (7, 9007199254740993, None)
        ]
        worksheet.update(values=["7.0", "7.5"])
        assert (await client.post("/report-set/members", json=worksheet)).status_code == 422
        names[:] = [canonical_member_uname(wire, "Region", [None], is_multi_level=False)]
        refusal = await client.post("/report-set/members", json=payload)
        assert refusal.status_code == 422
        assert "cannot represent" in refusal.json()["detail"]

        # Faults of the governed evaluation keep their own outcome and never
        # disclose fault text; only the returned members decide the shape.
        async def fault(*args, incomplete_result_message, **kwargs):
            message, code, status = answer
            return xmla._soap_fault(message or incomplete_result_message, code, status)

        monkeypatch.setattr(xmla, "_handle_execute", fault)
        for answer, outcome in [
            ((None, "Client", 200), (422, xmla.REPORT_SET_INCOMPLETE)),
            (("Query on secret_table failed.", "Server", 200), (502, xmla.REPORT_SET_FAILED)),
            (("Expired token", "Client", 401), (401, "Authentication required.")),
            (("Column secret_column is restricted.", "Client", 403), (403, xmla.REPORT_SET_DENIED)),
        ]:
            refusal = await client.post("/report-set/members", json=payload)
            assert (refusal.status_code, refusal.json()["detail"]) == outcome

        monkeypatch.setattr(xmla, "_handle_execute", AsyncMock(return_value=xmla._metadata_unavailable_fault()))
        refusal = await client.post("/report-set/members", json=payload)
        assert refusal.status_code == 503
        assert refusal.json() == {"detail": xmla.REPORT_SET_UNAVAILABLE}

        async def unavailable(**kwargs):
            raise error

        async def unexpected_execution(*args, **kwargs):
            pytest.fail("Set execution requires metadata")

        monkeypatch.setattr(xmla, "_load_model_metadata_cached", unavailable)
        monkeypatch.setattr(xmla, "_handle_execute", unexpected_execution)
        request = httpx.Request("GET", "https://model/metadata")
        for error, status, detail in [
            (httpx.HTTPStatusError("private", request=request, response=httpx.Response(401)),
             401, "Authentication required."),
            (httpx.HTTPStatusError("private", request=request, response=httpx.Response(403)),
             403, xmla.REPORT_SET_DENIED),
            (xmla.XmlaMetadataUnavailableError("private"), 503, xmla.REPORT_SET_UNAVAILABLE),
            (httpx.ConnectError("private"), 503, xmla.REPORT_SET_UNAVAILABLE),
        ]:
            refusal = await client.post("/report-set/members", json=payload)
            assert refusal.status_code == status
            assert refusal.json() == {"detail": detail}


@pytest.mark.asyncio
async def test_report_membership_distinguishes_denied_empty_and_narrowed_reads(
    monkeypatch, serve_live_xmla_model,
):
    from shared.security.execute_contract import ROW_SECURITY_DENY_ALL_RULE_ID

    model, project, version = (str(uuid4()) for _ in range(3))
    payload = dict(model_id=model, project_id=project, deployed_version_id=version, name="Regions")
    saved = {"name": "Regions", "expression": "[Region].[Region].Members", "list_type": "advanced_mdx"}
    monkeypatch.setattr(xmla, "_tenant_from_jwt", lambda token: "demo")
    for name, value in {
        "check_gateway_query_ingress": None,
        "_resolve_model_id": (model, project, None, version),
        "_resolve_model_slug": "modely",
        "_load_model_metadata_cached": (
            [{"id": "m1", "name": "Revenue", "default_agg": "sum"}],
            [{"id": "d1", "name": "Region", "data_type": "text"}], [],
        ),
        "get_model_named_sets": [saved],
        "get_model_kpis": [],
        "_fetch_trust_values": {},
    }.items():
        monkeypatch.setattr(xmla, name, AsyncMock(return_value=value))

    def result(rows, rules):
        return dict(columns=["Region"], rows=rows, truncated=False, security_rules_applied=rules,
                    executed_deployed_version_id=version)

    serve_live_xmla_model(version, model_id=model, project_id=project, slug="modely")
    denied = result([], [ROW_SECURITY_DENY_ALL_RULE_ID])
    narrowed = result([{"Region": "West"}], ["regional-grant"])
    router = AsyncMock(return_value=denied)
    monkeypatch.setattr(xmla, "execute_query", router)
    app = FastAPI()
    app.include_router(xmla.router)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://gateway",
                           headers={"Authorization": "Bearer viewer"}) as client:
        async def preview():
            return await client.post("/report-set/members", json=payload)

        refusal = await preview()
        assert refusal.status_code == 403, refusal.text
        assert refusal.json() == {"detail": xmla.REPORT_SET_DENIED}
        router.return_value = result([], [])
        empty = await preview()
        assert empty.json() == {"items": [], "total_count": 0, "bind_dimension": None}
        router.return_value = narrowed
        allowed = await preview()
        assert allowed.json() == {"items": [{"ordinal": 1, "key": "West", "caption": "West"}],
                                  "total_count": 1, "bind_dimension": "Region"}

        # The ranked query and the member read must both authorize the result.
        saved.update(expression="TopCount([Region].[Region].Members, 2, [Measures].[Revenue])",
                     bind_dimension="Region", builder_definition={
                         "type": "topN",
                         "saved_query": 'SELECT "Region", SUM("Revenue") AS _rank_val FROM "modely" '
                                        'GROUP BY "Region" ORDER BY _rank_val DESC LIMIT 2',
                     })
        router.side_effect = [narrowed, denied]
        refusal = await preview()
        assert refusal.status_code == 403, refusal.text
        assert refusal.json() == {"detail": xmla.REPORT_SET_DENIED}
