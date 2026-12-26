"""Bug-9893 — a materialised named list is served only where its context applies.

Audit second pass row R6. ``model-service`` ``refresh_named_list`` computes a
dynamic Named List's members under whoever pressed Refresh — frequently a
modeller holding ``bypass_row_security`` — and the stored membership was then
expanded as fixed literals into EVERY persona's query. That is a materialised
artifact served to a persona whose row-security filters were never applied to
it, which SQL generation rule 4 forbids.

The rule these tests pin:

* a list whose membership is AUTHORED (``fixedMembers``) is model content, not
  a projection of source rows, and is always served;
* a dynamic refresh has no durable policy, default-filter, CLS, or generation
  proof, so even the same principal must re-evaluate it live;
* authored fixed members remain model content and are served as authored.
"""
from __future__ import annotations

import pytest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from src.api.routes import ExecuteRequest, _named_list_member_overrides

from src.params.named_list_resolver import (
    _ResolvedList,
    _extract_lists_from_snapshot,
    expand_named_lists,
    named_lists_referenced,
    refresh_probe_sql,
    stored_membership_admissible,
)
from src.params.resolver import ParameterError


MODELLER_CTX = {
    "principal_id": "modeller@acme-demo.com",
    "persona_id": None,
    "bypass_row_security": True,
    "refreshed_at": "2026-09-06T10:00:00+00:00",
    "probe_sql": 'SELECT DISTINCT "region" FROM "modely"',
}
VIEWER_PERSONA = "11111111-1111-1111-1111-111111111111"
VIEWER_CTX = {
    "principal_id": "viewer@acme-demo.com",
    "persona_id": VIEWER_PERSONA,
    "bypass_row_security": False,
    "refreshed_at": "2026-09-06T10:00:00+00:00",
    "probe_sql": 'SELECT DISTINCT "region" FROM "modely"',
}


def _dynamic_list(refresh_context=None, builder_type: str = "topN"):
    return _ResolvedList(
        name="TopRegions",
        data_type="string",
        members=["EMEA", "APAC", "AMER"],
        list_type="sql_fixed",
        builder_type=builder_type,
        refresh_context=refresh_context,
    )


@pytest.mark.asyncio
async def test_selected_group_dynamic_membership_forwards_current_scope():
    body = ExecuteRequest(model_id="model", raw_query='SELECT region FROM model WHERE region IN (@TopRegions)',
        fact_group_id="group", model_fact_groups={"foreign": "fg"}, model_personas={"foreign": "fp"})
    with patch("src.api.query_execution._handle_execute", new=AsyncMock(return_value=SimpleNamespace(rows=[{"region": "EU"}]))) as run:
        result = await _named_list_member_overrides(body, AsyncMock(),
            named_lists={"@topregions": _dynamic_list(VIEWER_CTX)}, persona=None,
            persona_id=VIEWER_PERSONA, principal=None, user_identity="analyst@example.test", tenant_id="tenant")
    inner = run.await_args.args[0]
    assert (inner.fact_group_id, inner.model_fact_groups, inner.model_personas, inner.persona_id) == (
        "group", {"foreign": "fg"}, {"foreign": "fp"}, VIEWER_PERSONA)
    assert result == {"@topregions": ["EU"]}


@pytest.mark.asyncio
@pytest.mark.parametrize("rows", [
    [{"region": "UK"}, {"region": "UK"}, {"region": None}, {"region": "US"}, {"region": "None"}],
    [("UK",), ("UK",), (None,), ("US",), ("None",)],
])
async def test_live_list_membership_preserves_null_and_literal_text(rows):
    """Bug-11980 and Bug-14382: deduplicate live members without dropping NULL."""
    body = ExecuteRequest(model_id="model", raw_query="SELECT region FROM model WHERE region IN (@TopRegions)")
    result = SimpleNamespace(columns=["region"], rows=rows)
    with patch("src.api.query_execution._handle_execute", AsyncMock(return_value=result)):
        members = await _named_list_member_overrides(body, AsyncMock(),
            named_lists={"@topregions": _dynamic_list(VIEWER_CTX)}, persona=None,
            persona_id=VIEWER_PERSONA, principal=None,
            user_identity="analyst@example.test", tenant_id="tenant")
    assert members == {"@topregions": ["UK", None, "US", "None"]}


class TestStoredMembershipAdmissibility:
    def test_bug9893_bypass_refreshed_list_is_not_served_to_an_rls_persona(self):
        admissible, reason = stored_membership_admissible(
            _dynamic_list(MODELLER_CTX),
            persona_id=VIEWER_PERSONA,
            principal_identity="viewer@acme-demo.com",
            row_security_active=True,
        )
        assert admissible is False
        assert reason == "refresh_scope_unproven"

    def test_a3_dynamic_membership_without_rls_still_needs_population_proof(self):
        admissible, reason = stored_membership_admissible(
            _dynamic_list(MODELLER_CTX),
            persona_id=VIEWER_PERSONA,
            principal_identity="viewer@acme-demo.com",
            row_security_active=False,
        )
        assert admissible is False
        assert reason == "refresh_scope_unproven"

    def test_a3_same_principal_does_not_prove_unchanged_policy(self):
        admissible, reason = stored_membership_admissible(
            _dynamic_list(VIEWER_CTX),
            persona_id=VIEWER_PERSONA,
            principal_identity="viewer@acme-demo.com",
            row_security_active=True,
        )
        assert admissible is False
        assert reason == "refresh_scope_unproven"

    def test_bug9893_another_principal_in_the_same_persona_is_not_served(self):
        admissible, _reason = stored_membership_admissible(
            _dynamic_list(VIEWER_CTX),
            persona_id=VIEWER_PERSONA,
            principal_identity="someone.else@acme-demo.com",
            row_security_active=True,
        )
        assert admissible is False

    def test_bug9893_unrecorded_context_fails_closed(self):
        admissible, reason = stored_membership_admissible(
            _dynamic_list(None),
            persona_id=VIEWER_PERSONA,
            principal_identity="viewer@acme-demo.com",
            row_security_active=True,
        )
        assert admissible is False
        assert reason == "refresh_scope_unproven"

    def test_bug9893_authored_fixed_members_are_always_served(self):
        admissible, reason = stored_membership_admissible(
            _dynamic_list(None, builder_type="fixedMembers"),
            persona_id=VIEWER_PERSONA,
            principal_identity="viewer@acme-demo.com",
            row_security_active=True,
        )
        assert admissible is True
        assert reason == "static_membership"


class TestRefreshContextTravelsInTheSnapshot:
    def test_bug9893_snapshot_carries_the_refresh_context(self):
        lists = _extract_lists_from_snapshot({
            "named_sets": [{
                "name": "TopRegions",
                "list_type": "sql_fixed",
                "builder_definition": {
                    "type": "topN",
                    "data_type": "string",
                    "members": ["EMEA"],
                    "refresh_context": MODELLER_CTX,
                },
            }],
        })
        nlist = lists["@topregions"]
        assert nlist.refresh_context == MODELLER_CTX
        assert refresh_probe_sql(nlist) == MODELLER_CTX["probe_sql"]

    def test_bug9893_missing_refresh_context_reads_as_none(self):
        lists = _extract_lists_from_snapshot({
            "named_sets": [{
                "name": "TopRegions",
                "list_type": "sql_fixed",
                "builder_definition": {
                    "type": "topN", "data_type": "string", "members": ["EMEA"],
                },
            }],
        })
        assert lists["@topregions"].refresh_context is None
        assert refresh_probe_sql(lists["@topregions"]) is None


def test_the_saved_query_stored_with_the_definition_comes_first():
    """A calculated list's saved query is written when the list is saved, so
    the router can run it without anyone having pressed Refresh; the query a
    refresh recorded is only the fallback for lists saved before that."""
    saved = 'SELECT "region", SUM("amount") AS _rank_val FROM "modely" GROUP BY "region"'
    lists = _extract_lists_from_snapshot({
        "named_sets": [{
            "name": "TopRegions",
            "list_type": "sql_fixed",
            "builder_definition": {
                "type": "topN", "data_type": "string", "members": [],
                "saved_query": saved,
                "refresh_context": MODELLER_CTX,
            },
        }],
    })
    assert refresh_probe_sql(lists["@topregions"]) == saved


class TestLiveMembershipReplacesTheStoredOne:
    def _lists(self):
        nlist = _dynamic_list(MODELLER_CTX)
        return {"@topregions": nlist}

    def test_bug9893_named_lists_referenced_finds_the_placeholder(self):
        found = named_lists_referenced(
            'SELECT "region" FROM "modely" WHERE "region" IN (@TopRegions)',
            self._lists(),
        )
        assert [nl.name for nl in found] == ["TopRegions"]

    def test_bug9893_override_is_expanded_instead_of_the_stored_members(self):
        sql = 'SELECT "region" FROM "modely" WHERE "region" IN (@TopRegions)'
        out, audit = expand_named_lists(
            sql, self._lists(),
            member_overrides={"@topregions": ["EMEA"]},
        )
        assert "'EMEA'" in out
        assert "APAC" not in out
        assert audit == ["TopRegions(1 members)"]

    def test_bug9893_stored_members_are_expanded_when_no_override_is_given(self):
        sql = 'SELECT "region" FROM "modely" WHERE "region" IN (@TopRegions)'
        out, _audit = expand_named_lists(sql, self._lists())
        assert "'APAC'" in out

    def test_bug9893_an_empty_live_membership_is_refused_as_a_permissions_result(self):
        sql = 'SELECT "region" FROM "modely" WHERE "region" IN (@TopRegions)'
        with pytest.raises(ParameterError) as exc:
            expand_named_lists(
                sql, self._lists(), member_overrides={"@topregions": []},
            )
        message = str(exc.value)
        assert "governed scope" in message
        # It must NOT tell the analyst to press Refresh: nothing is broken.
        assert "Refresh" not in message


@pytest.mark.asyncio
async def test_a3_default_filtered_persona_recomputes_top_n_without_rls():
    nlist = _dynamic_list(MODELLER_CTX)
    nlist.members = ["SouthBest"]
    nlist.refresh_context = dict(
        MODELLER_CTX,
        probe_sql='SELECT "customer" FROM "modely" ORDER BY "revenue" DESC LIMIT 1',
    )
    query = 'SELECT "customer" FROM "modely" WHERE "customer" IN (@TopRegions)'
    body = ExecuteRequest(model_id="11111111-1111-1111-1111-111111111111", raw_query=query)
    persona = SimpleNamespace(id=VIEWER_PERSONA, default_filters={"region": "North"})
    governed = SimpleNamespace(rows=[{"customer": "NorthBest"}])
    with patch("src.api.query_execution._handle_execute", new=AsyncMock(return_value=governed)) as run:
        overrides = await _named_list_member_overrides(
            body, AsyncMock(), named_lists={"@topregions": nlist},
            persona=persona, persona_id=VIEWER_PERSONA,
            principal=SimpleNamespace(user_identity="viewer@acme-demo.com"),
            user_identity="viewer@acme-demo.com", tenant_id="tenant",
        )
    assert overrides == {"@topregions": ["NorthBest"]}
    assert run.await_count == 1
    assert run.await_args.args[0].raw_query == nlist.refresh_context["probe_sql"]
    assert run.await_args.kwargs["persona"] is persona


def test_a_saved_query_runs_against_the_model_by_its_current_name():
    """An imported or cloned model has another name than the model the list was
    saved in. The saved query is run against the current model; a common table
    expression and the model's persona names are left alone."""
    from src.params.named_list_resolver import saved_query_over_model

    moved = saved_query_over_model(
        'SELECT "region" FROM "modely" GROUP BY "region"', "modely_copy",
    )
    assert moved == 'SELECT "region" FROM "modely_copy" AS "modely" GROUP BY "region"'
    same = 'SELECT "region" FROM "modely"'
    assert saved_query_over_model(same, "modely") == same
    with_cte = 'WITH r AS (SELECT "region" FROM "old") SELECT "region" FROM r'
    assert saved_query_over_model(with_cte, "new") == (
        'WITH r AS (SELECT "region" FROM "new" AS "old") SELECT "region" FROM r'
    )
    persona = 'SELECT "region" FROM "modely_finance"'
    assert saved_query_over_model(
        persona, "modely", persona_relation_names={"modely_finance"},
    ) == persona
    assert saved_query_over_model(persona, "modely") == 'SELECT "region" FROM "modely" AS "modely_finance"'
    archived = 'SELECT "region" FROM "sales_archive"'
    assert saved_query_over_model(archived, "sales") == 'SELECT "region" FROM "sales" AS "sales_archive"'
    assert saved_query_over_model(
        archived, "sales", persona_relation_names={"sales_finance"},
    ) == 'SELECT "region" FROM "sales" AS "sales_archive"'
    qualified = 'SELECT "region" FROM "source"."sales_archive"'
    assert saved_query_over_model(qualified, "sales") == qualified


def test_saved_query_rename_reads_current_members_despite_the_old_slug_prefix():
    """Bug-11609: sales_archive is not a persona just because it starts sales_."""
    import sqlite3
    from shared.saved_query import saved_query_over_model

    sql = saved_query_over_model('SELECT region FROM sales_archive', 'sales')
    with sqlite3.connect(':memory:') as source:
        source.execute('CREATE TABLE sales (region text)')
        source.execute('CREATE TABLE sales_archive (region text)')
        source.execute("INSERT INTO sales VALUES ('current')")
        source.execute("INSERT INTO sales_archive VALUES ('old')")
        assert source.execute(sql).fetchall() == [('current',)]


@pytest.mark.asyncio
async def test_a_list_query_returning_two_columns_is_refused_not_reduced():
    """Bug-11588: a list is one column; a second column is never dropped."""
    body = ExecuteRequest(model_id="model", raw_query='SELECT region FROM model WHERE region IN (@TopRegions)')
    two = SimpleNamespace(columns=["region", "country"], rows=[{"region": "EU", "country": "DE"}])
    with patch("src.api.query_execution._handle_execute", new=AsyncMock(return_value=two)):
        with pytest.raises(ParameterError, match="exactly one column"):
            await _named_list_member_overrides(body, AsyncMock(),
                named_lists={"@topregions": _dynamic_list(VIEWER_CTX, builder_type="sql_query")}, persona=None,
                persona_id=VIEWER_PERSONA, principal=None, user_identity="analyst@example.test", tenant_id="tenant")
