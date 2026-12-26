"""Lock-in guards for L7 issues verified ALREADY FIXED in current code.

Each of these was reported against an older tree and is no longer reproducible.
Rather than invent a change, this module pins the correct behaviour so the
defect cannot come back unnoticed. Every assertion here was mutation-proven:
reverting the named line makes the test red.

  * **Bug-9014** — owner-bound drill-through validation compared ORM entities
    to UUIDs, so a VALID same-model, same-table detail column was rejected with
    ``DRILL_DETAIL_COLUMN_OFF_TABLE``. Current code selects the scalar
    ``ModelColumn.id``. The original happy-path fake returned a UUID rather
    than the ORM shape production produces, which is exactly what masked it —
    so the guard asserts on the QUERY SHAPE, not on a fake.
  * **Bug-9071** — the model-revalidation endpoint read ``Measure.source_table_id``,
    an attribute the ORM does not define, so Re-check 500'd on any real model.
    Current code resolves the fact table through ``ModelColumn``.
  * **Bug-8726 / Bug-9216** — empty-snapshot refusal, live publication and
    builder draft visibility are covered by the HTTP behavior tests in
    ``test_bug_8710_kpi_list_deploy_authority.py``. Obsolete SQL/variable-shape
    assertions are retired in favor of those owner guards (Bug-12269).
  * **Bug-6685** — ``MeasureResponse`` never populated
    ``resolved_calendar_id`` / ``resolved_date_col_id``, so the API reported
    null for a variant whose stored row had them.
  * **Bug-6574** — ``_SEMI_ADDITIVE_INELIGIBLE_FAMILIES`` was duplicated in
    ``api/measures.py`` and ``shared/schemas/measure_formats.py`` (drift risk).
  * **Bug-8568** — ``_EVALUATION_ERROR`` conflated "a correctness guard
    refused" with "the router call failed", so a 10-second timeout on the
    builder preview told the modeller to debug a correct definition.

Tier: T2 (fixed-bug regression guards).
"""
from __future__ import annotations

import ast
import inspect
import textwrap

import pytest

pytestmark = pytest.mark.unit


# ---------------------------------------------------------------------------
# AST helpers — these guards must FAIL CLOSED
# ---------------------------------------------------------------------------
# L7-R4: these structural guards must inspect executable syntax.
# That fails OPEN in two directions, both demonstrated: ``assert "if deployed_only
# and kpis" not in source`` passes for ``if kpis and deployed_only:`` and for
# ``if deployed_only and len(kpis) > 0:`` — the same defect written differently —
# and ``assert "resolved_calendar_id=" in source`` is satisfied by a COMMENT
# mentioning the field while the keyword argument is gone.
#
# Per the coverage-tool blind-spot rule, a guard that proves "property X holds"
# must fail CLOSED on a shape it does not recognise: if the construct it inspects
# cannot be located at all, that is a FAILURE, never a silent pass. Each helper
# below therefore returns the located nodes and every caller asserts on a
# non-empty result before asserting the property.


def _parse(fn) -> ast.AST:
    return ast.parse(textwrap.dedent(inspect.getsource(fn)))


def _call_keywords(fn, callee: str) -> list[ast.keyword]:
    """Every keyword argument of every ``callee(...)`` call inside *fn*."""
    out: list[ast.keyword] = []
    for node in ast.walk(_parse(fn)):
        if not isinstance(node, ast.Call):
            continue
        if (getattr(node.func, "id", None) or getattr(node.func, "attr", None)) != callee:
            continue
        out.extend(node.keywords)
    return out


class TestBug9014DrillThroughMembershipIsScalar:
    def test_validation_selects_the_column_id_not_the_entity(self):
        """``found`` must be a set of UUIDs.

        Selecting ``ModelColumn`` entities makes ``cid not in found`` true for
        every requested UUID, so every valid column is rejected.
        """
        from src.api import measures as measures_mod

        fn = measures_mod._validate_detail_columns
        tree = ast.parse(inspect.getsource(fn).lstrip())
        # The path-scoped query loads columns of this model and project and is
        # narrowed to their ids.
        memberships = [
            node for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and getattr(node.func, "attr", None) == "with_only_columns"
            and any(
                isinstance(inner, ast.Call) and getattr(inner.func, "id", None) == "scoped_select"
                for inner in ast.walk(node.func)
            )
        ]
        assert memberships, "the membership query disappeared"
        membership = memberships[0]
        assert len(membership.args) == 1, "the membership query selects one column"
        arg = membership.args[0]
        assert isinstance(arg, ast.Attribute) and arg.attr == "id", (
            "the membership query selects ORM entities again — the consumer "
            "compares requested UUIDs against them, so every valid "
            "same-table column is rejected with DRILL_DETAIL_COLUMN_OFF_TABLE "
            "(Bug-9014)"
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize("projectable", [True, False])
    async def test_projectability_reads_scalar_column_ids(self, projectable):
        """Execute the actual selects; ORM entities cannot stand in for UUIDs."""
        from uuid import uuid4

        from fastapi import HTTPException
        from sqlalchemy import create_engine, text
        from src.api.measures import _validate_detail_columns

        column_id, table_id, model_id, project_id = uuid4(), uuid4(), uuid4(), uuid4()
        engine = create_engine("sqlite://")
        try:
            with engine.begin() as connection:
                connection.execute(text("CREATE TABLE model_columns (id CHAR(32), model_table_id CHAR(32))"))
                connection.execute(text("CREATE TABLE model_tables (id CHAR(32), model_id CHAR(32))"))
                connection.execute(text("CREATE TABLE models (id CHAR(32), project_id CHAR(32))"))
                connection.execute(text("INSERT INTO model_tables VALUES (:t, :m)"),
                                   {"t": table_id.hex, "m": model_id.hex})
                connection.execute(text("INSERT INTO models VALUES (:m, :p)"),
                                   {"m": model_id.hex, "p": project_id.hex})
                connection.execute(text("CREATE TABLE dimensions (source_column_id CHAR(32), model_id CHAR(32))"))
                connection.execute(text("INSERT INTO model_columns VALUES (:c, :t)"),
                                   {"c": column_id.hex, "t": table_id.hex})
                if projectable:
                    connection.execute(text("INSERT INTO dimensions VALUES (:c, :m)"),
                                       {"c": column_id.hex, "m": model_id.hex})

                class Database:
                    async def execute(self, statement):
                        return connection.execute(statement)

                scope = (table_id, project_id, model_id)
                if projectable:
                    await _validate_detail_columns(Database(), [column_id], *scope)
                else:
                    with pytest.raises(HTTPException) as refusal:
                        await _validate_detail_columns(Database(), [column_id], *scope)
                    assert refusal.value.status_code == 400
                    assert refusal.value.detail["code"] == "DRILL_DETAIL_COLUMN_NOT_PROJECTABLE"
        finally:
            engine.dispose()


class TestBug9071RevalidateNeverReadsSourceTableId:
    def test_measure_orm_has_no_source_table_id(self):
        from shared.db.models import Measure

        assert not hasattr(Measure, "source_table_id"), (
            "if Measure ever gains this column the guard below must be "
            "re-derived rather than silently passing"
        )

    def test_revalidation_resolves_the_fact_table_through_model_column(self):
        # The measure warnings of the re-check and of the validation endpoint
        # are one computation (``_measure_warnings``); none of the three
        # modules may read the attribute a measure does not have.
        from src.api import _measure_warnings as warnings_mod
        from src.api import alerts as alerts_mod
        from src.api import validation as validation_mod

        for module in (alerts_mod, validation_mod, warnings_mod):
            tree = ast.parse(inspect.getsource(module))
            reads = [
                node.lineno for node in ast.walk(tree)
                if isinstance(node, ast.Attribute) and node.attr == "source_table_id"
            ]
            assert reads == [], (
                f"{module.__name__} reads .source_table_id again (line "
                f"{reads}) — an attribute the Measure ORM does not define, so "
                "Re-check 500s on any real model (Bug-9071)"
            )
        assert any(
            isinstance(node, ast.Attribute) and node.attr == "source_column_id"
            for node in ast.walk(ast.parse(inspect.getsource(warnings_mod)))
        ), (
            "the fact table must be resolved through the measure's source "
            "COLUMN, the only link the ORM actually has"
        )


class TestBug6685MeasureResponseReportsResolvedCalendar:
    def test_builder_populates_both_resolved_fields(self):
        """The fields must be KEYWORD ARGUMENTS of the ``MeasureResponse(...)``
        call, bound to something other than a literal ``None``.

        L7-R4: ``assert "resolved_calendar_id=" in source`` is satisfied by a
        COMMENT naming the field, so the guard passed with the argument deleted.
        It also passed for ``resolved_calendar_id=None``, which is the exact
        defect Bug-6685 reported (the API reporting null for a variant whose
        stored row has the value).
        """
        from src.api import measures as measures_mod

        keywords = _call_keywords(measures_mod._build_response, "MeasureResponse")
        assert keywords, (
            "no MeasureResponse(...) call found in _build_response — the guard "
            "cannot verify anything, so it fails closed (Bug-6685)"
        )
        bound = {kw.arg: kw.value for kw in keywords if kw.arg}
        for field in ("resolved_calendar_id", "resolved_date_col_id"):
            assert field in bound, (
                f"MeasureResponse is built without {field}, so the API reports "
                "it as null and a client inspecting a variant's resolved "
                "calendar is misled (Bug-6685)"
            )
            value = bound[field]
            assert not (
                isinstance(value, ast.Constant) and value.value is None
            ), (
                f"{field} is hard-bound to None, which is the Bug-6685 defect "
                "with the keyword present"
            )

    def test_response_model_declares_the_fields(self):
        from shared.schemas.pydantic_models import MeasureResponse

        assert "resolved_calendar_id" in MeasureResponse.model_fields
        assert "resolved_date_col_id" in MeasureResponse.model_fields


class TestBug6574SemiAdditiveFamiliesHaveOneOwner:
    def test_measures_uses_the_shared_aggregation_rule(self):
        from shared.schemas import measure_formats
        from shared.semantic import variant_eligibility
        from src.api import measures as measures_mod

        # Saving and re-checking share one eligibility rule, which takes the
        # aggregation part from the formats module.
        assert measures_mod.variant_eligibility_reason is variant_eligibility.variant_eligibility_reason
        assert measures_mod.variant_kind_reason is variant_eligibility.variant_kind_reason
        assert variant_eligibility.variant_aggregation_error is measure_formats.variant_aggregation_error, (
            "api/measures.py no longer takes the rule for which time "
            "comparisons an aggregation allows from its one owner (Bug-6574, "
            "Bug-11019)"
        )

    def test_no_local_redefinition_in_measures(self):
        from src.api import measures as measures_mod

        tree = ast.parse(inspect.getsource(measures_mod))
        assignments = [
            node for node in ast.walk(tree)
            if isinstance(node, ast.Assign)
            and any(
                isinstance(t, ast.Name)
                and t.id.endswith("SEMI_ADDITIVE_INELIGIBLE_FAMILIES")
                for t in node.targets
            )
        ]
        assert assignments == [], (
            f"a local redefinition reappeared at line "
            f"{[a.lineno for a in assignments]}"
        )


class TestBug8568RefusalAndExecutionFailureAreDistinct:
    def test_the_two_sentinels_are_separate_objects(self):
        from src.api import kpis as kpis_mod

        assert kpis_mod._GUARD_REFUSED is not kpis_mod._EVALUATION_ERROR, (
            "a correctness refusal and a router failure share one sentinel "
            "again, so a transient timeout tells the modeller to debug a "
            "correct definition (Bug-8568)"
        )
        assert kpis_mod._is_evaluation_failure(kpis_mod._GUARD_REFUSED)
        assert kpis_mod._is_evaluation_failure(kpis_mod._EVALUATION_ERROR)

    # Endpoint refusal/outage behavior is exercised by
    # test_bug8568_adhoc_error_disposition.py, using the real handler.

    def test_no_unreachable_failure_branch_remains_after_the_python_fallback(self):
        """The dead ``result.value is None and _is_evaluation_failure(value)``
        branch inside the ``_COMPILER_UNSUPPORTED`` block could never fire —
        ``value`` IS ``_COMPILER_UNSUPPORTED`` there."""
        from src.api import kpis as kpis_mod

        tree = ast.parse(inspect.getsource(kpis_mod.evaluate_adhoc).lstrip())
        dead = [
            node.lineno for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and (getattr(node.func, "id", None) or getattr(node.func, "attr", None))
            == "_is_evaluation_failure"
            and node.args
            and getattr(node.args[0], "id", None) == "value"
        ]
        assert dead == [], (
            "an unreachable failure branch is back inside the "
            f"_COMPILER_UNSUPPORTED block (line {dead})"
        )


class TestBug9216ModellerPublishControlExists:
    """The publish control a modeller needs, and the two-flag contract.

    Bug-9216 reported "no modeller publish control" alongside empty BI
    catalogues. The endpoints exist; what was unguarded is that they stay
    modeller-gated and keep publication LAYERED on model deploy rather than
    replacing it. (The gateway half — the BI read asking for deployed_only —
    is guarded in the gateway suite; the seed half in
    ``tests/unit/test_seed_bundle_kpi_governance.py``.)
    """

    def _route(self, suffix):
        from src.api import kpis as kpis_mod

        matches = [
            r for r in kpis_mod.router.routes
            if getattr(r, "path", "").endswith(suffix)
        ]
        assert matches, f"no route ending {suffix}"
        return matches[0]

    def test_deploy_and_undeploy_routes_exist(self):
        for suffix in ("/{kpi_id}/deploy", "/{kpi_id}/undeploy"):
            route = self._route(suffix)
            assert "POST" in route.methods
            assert route.dependencies, (
                f"{suffix} lost its role dependency — publication would become "
                "available to any viewer (Bug-9216)"
            )

    def test_publication_is_layered_on_model_deploy_not_a_substitute(self):
        """Publishing a KPI on an UNDEPLOYED model must refuse.

        The snapshot authority withholds it anyway, so allowing the flag would
        leave the modeller believing the KPI is live when it is not.
        """
        source = inspect.getsource(
            __import__("src.api.kpis", fromlist=["deploy_kpi"]).deploy_kpi
        )
        assert "deployed_version_id" in source, (
            "deploy_kpi no longer checks that the MODEL is deployed"
        )
        assert "status_code=409" in source
