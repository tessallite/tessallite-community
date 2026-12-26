"""Execute emitted LookML operands through JDBC, binding and PostgreSQL."""
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import HTTPException
from sqlalchemy import text

from shared.catalog_naming import jdbc_adapter_relation_name
from shared.db.model_lock import acquire_model_definition_lock
from shared.db.models import (
    Dimension, FactGroupTableBinding, Join, Measure, Model, ModelColumn, ModelTable, ModelVersion,
    RowSecurityRule,
)
from shared.lookml_export.emitter import emit_project
from shared.lookml_export.snapshot import ModelSnapshot
from shared.model_snapshot.serialiser import snapshot_model
from src.api import routes
from src.semantic.snapshot_resolver import invalidate
import test_phase3_composite_scalar_real_postgres as jdbc
from test_phase3_composite_scalar_real_postgres import _drop_shared_catalog as _drop_shared_catalog

pytestmark = [*jdbc.pytestmark, pytest.mark.real_population_resolvers]


async def _publish_contacts(factory, schema, ids):
    async with factory() as db:
        await acquire_model_definition_lock(db, ids.root_model)
        # The scalar fixture normally admits only EMEA for tenant_admin.
        # Keep the role rule active and exclude C from the count.
        rule = await db.get(RowSecurityRule, ids.root_rule)
        rule.predicate_expression = "in('region', 'A', 'B')"
        await db.execute(text(f'ALTER TABLE "{schema}".phase3_orders_fact '
                              'ADD COLUMN "Order ID" integer GENERATED ALWAYS AS IDENTITY, '
                              'ADD COLUMN email text'))
        await db.execute(text(f"""UPDATE "{schema}".phase3_orders_fact
            SET email = lower(region) || '@example.com' WHERE value <> 2"""))
        await db.execute(text(f'CREATE TABLE "{schema}".contacts (customer_pk text PRIMARY KEY, mail text)'))
        await db.execute(text(f"""INSERT INTO "{schema}".contacts VALUES
            ('A','a@example.com'), ('B',NULL), ('C','c@example.com')"""))
        contacts = ModelTable(model_id=ids.root_model, source_id=ids.root_source, alias="contacts",
                              display_name="Contacts", table_type="dim_detail", physical_name=f"{schema}.contacts")
        db.add(contacts)
        await db.flush()
        db.add(FactGroupTableBinding(fact_group_id=ids.root_group, model_table_id=contacts.id))
        fields = {}
        for table, physical, published, key in (
            (ids.root_table, "Order ID", "order_id", True),
            (ids.root_table, "email", "order_email", False),
            (contacts.id, "customer_pk", "customer_id", True),
            (contacts.id, "mail", "customer_email", False),
        ):
            column = ModelColumn(model_table_id=table, column_name=physical, is_primary_key=key,
                                 is_nullable=not key, data_type="integer" if physical == "Order ID" else "text")
            db.add(column)
            await db.flush()
            fields[published] = column.id
            db.add(Dimension(model_id=ids.root_model, name=published, source_column_id=column.id))
            if not key:
                db.add(Measure(model_id=ids.root_model, name=f"{published}_count",
                               source_column_id=column.id, default_agg="count"))
        db.add(Join(model_id=ids.root_model, left_table_id=ids.root_table, right_table_id=contacts.id,
                    left_column_id=ids.root_region, right_column_id=fields["customer_id"],
                    join_type="inner", cardinality="many_to_one", population_participation="population_defining"))
        await db.flush()
        snapshot = await snapshot_model(ids.root_model, db)
        (await db.get(ModelVersion, ids.root_version)).snapshot_json = snapshot
        await db.commit()
        invalidate(ids.root_model)
        return snapshot


async def test_jdbc_counts_non_empty_fact_values_under_row_security(monkeypatch, capfd):
    import src

    # Both services install a package named src. Use the gateway's own SQL
    # entry point, replacing only its HTTP hop with the router fixture.
    gateway = Path(__file__).resolve().parents[3] / "gateway" / "src"
    monkeypatch.setattr(src, "__path__", [*src.__path__, str(gateway)])
    from src.jdbc import protocol, server

    async with jdbc._isolated_catalog() as (factory, schema):
        # Drain successful schema setup so the CI log tail retains query failures.
        capfd.readouterr()
        ids = await jdbc._seed(factory, schema, operator="add", root_rows=[
            {"r": "A", "v": 1}, {"r": "A", "v": 2}, {"r": "B", "v": 3}, {"r": "C", "v": 4},
        ])
        snapshot = await _publish_contacts(factory, schema, ids)
        slug = snapshot["model"]["slug"]
        project = emit_project(ModelSnapshot(
            project_key=str(ids.project), project_name=slug, model_key=str(ids.root_model),
            model_slug=slug, model_display_name=slug, snapshot=snapshot, version_id=str(ids.root_version),
        ), connection="gateway")

        router_error = None

        async def forward(request):
            nonlocal router_error
            try:
                body = routes.ExecuteRequest.model_validate_json(request.content)
                result = await jdbc._execute(factory, ids, principal=jdbc._ADMIN_PRINCIPAL, request=body)
                assert str(ids.root_rule) in result.security_rules_applied
                return httpx.Response(200, content=result.model_dump_json())
            except Exception as exc:
                # The wire server converts exceptions to error packets. Preserve
                # the original traceback for failures inside the router.
                router_error = exc
                raise

        client = partial(httpx.AsyncClient, transport=httpx.MockTransport(forward))
        monkeypatch.setattr(server.router_client, "httpx", SimpleNamespace(
            AsyncClient=client, Response=httpx.Response, TimeoutException=httpx.TimeoutException,
        ))
        monkeypatch.setattr(server.settings, "LOOKER_GATEWAY_ENABLED", True)
        session = server.PGWireServer()
        session._jwt_token = "fixture"
        session._tenant_slug = jdbc._TENANT
        session._tls_active = True
        session._client_kind = "looker_cloud"
        names = {jdbc_adapter_relation_name(slug, t["alias"]) for t in snapshot["tables"]}
        session._looker_relations = names
        session._table_model_id = dict.fromkeys(names, str(ids.root_model))
        session._table_query_name = dict.fromkeys(names, slug)
        session._table_persona_id = dict.fromkeys(names)
        session._table_include_hidden = dict.fromkeys(names, False)
        # A count on a joined view would count its repeated rows; the export
        # names it instead of emitting it.
        assert "customer_email_count" not in project.files["views/contacts.view.lkml"]
        assert any("'customer_email_count'" in w and "fact table" in w for w in project.warnings)
        content = project.files["views/phase3_orders_fact.view.lkml"]
        relation = content.split("sql_table_name: ")[1].split(" ;;")[0]
        block = content.split("measure: order_email_count {")[1].split("  }")[0]
        assert "type: number" in block
        count = block.split("sql: ")[1].split(" ;;")[0].replace("${TABLE}", "t")
        # Row security leaves A's two orders and B's one; C is excluded.
        # One of A's orders has no email, so two values are not empty.
        for projection, values in (
            (f"{count} AS n, COUNT(*) AS population", ["2", "3"]),
            (f"COUNT(*) AS population, {count} AS n", ["3", "2"]),
        ):
            sql = f"SELECT {projection} FROM {relation} t"
            messages = []
            writer = SimpleNamespace(write=messages.append, drain=AsyncMock())
            await session._handle_user_query(sql, writer)
            if router_error is not None:
                raise router_error
            rows = [message for message in messages if message.startswith(b"D")]
            assert rows == [protocol.data_row(values)], (sql, messages)


async def _publish_regions(factory, schema, ids):
    """Regions serve both fact groups; region details belong to Budget only."""
    async with factory() as db:
        await acquire_model_definition_lock(db, ids.root_model)
        # Both facts read the shared Regions table, so they read one source.
        # The fixture's two sources use the same connection and schema.
        (await db.get(ModelTable, ids.other_table)).source_id = ids.root_source
        await db.execute(text(f'CREATE TABLE "{schema}".regions (region_key integer PRIMARY KEY, region_name text)'))
        await db.execute(text(f"INSERT INTO \"{schema}\".regions VALUES (101, 'North'), (202, 'South')"))
        await db.execute(text(f'CREATE TABLE "{schema}".region_details (detail_key integer PRIMARY KEY, territory text)'))
        await db.execute(text(f"INSERT INTO \"{schema}\".region_details VALUES (101, 'Coast'), (202, 'Inland')"))
        tables = {}
        for alias in ("regions", "region_details"):
            table = ModelTable(model_id=ids.root_model, source_id=ids.root_source, alias=alias, display_name=alias,
                               table_type="dim_detail", physical_name=f"{schema}.{alias}")
            db.add(table)
            await db.flush()
            tables[alias] = table.id
        fields = {}
        for alias, name, key in (("regions", "region_key", True), ("regions", "region_name", False),
                                 ("region_details", "detail_key", True), ("region_details", "territory", False)):
            column = ModelColumn(model_table_id=tables[alias], column_name=name, is_primary_key=key,
                                 is_nullable=not key, data_type="integer" if key else "text")
            db.add(column)
            await db.flush()
            fields[name] = column.id
            db.add(Dimension(model_id=ids.root_model, name=name, source_column_id=column.id))
        for group, alias in ((ids.root_group, "regions"), (ids.other_group, "regions"),
                             (ids.other_group, "region_details")):
            db.add(FactGroupTableBinding(fact_group_id=group, model_table_id=tables[alias]))
        for left, left_column, right, right_column in (
            (ids.root_table, ids.root_region, tables["regions"], fields["region_key"]),
            (ids.other_table, ids.other_region, tables["regions"], fields["region_key"]),
            (tables["regions"], fields["region_key"], tables["region_details"], fields["detail_key"]),
        ):
            db.add(Join(model_id=ids.root_model, left_table_id=left, left_column_id=left_column,
                        right_table_id=right, right_column_id=right_column, join_type="inner",
                        cardinality="many_to_one", population_participation="population_defining"))
        await db.flush()
        snapshot = await snapshot_model(ids.root_model, db)
        (await db.get(ModelVersion, ids.root_version)).snapshot_json = snapshot
        (await db.get(Model, ids.root_model)).deploy_epoch += 1
        await db.commit()
    invalidate(ids.root_model)
    return snapshot


def _explore_joins(model_file: str) -> dict[str, list[str]]:
    explores: dict[str, list[str]] = {}
    for line in model_file.splitlines():
        if line.startswith("explore: "):
            current = explores.setdefault(line.split()[1], [])
        elif line.startswith("  join: "):
            current.append(line.split()[1])
    return explores


async def test_each_explore_offers_only_fields_its_fact_group_answers():
    """Bug-18553, Bug-14572: Sales and Budget share Regions, and Region
    details belong to the Budget group only. Every field an explore joins is
    answered with its fact's measure on the governed path, with the source's
    totals; the pairing the Sales explore leaves out has no group to answer it."""
    async with jdbc._isolated_catalog() as (factory, schema):
        ids = await jdbc._seed_same_model_sales_budget(factory, schema)
        snapshot = await _publish_regions(factory, schema, ids)
        await jdbc._clear_published_semantic_programs(factory, ids)
        slug = snapshot["model"]["slug"]
        project = emit_project(ModelSnapshot(
            project_key=str(ids.project), project_name=slug, model_key=str(ids.root_model),
            model_slug=slug, model_display_name=slug, snapshot=snapshot, version_id=str(ids.root_version),
        ), connection="gateway")
        assert _explore_joins(project.files[f"models/{slug}.model.lkml"]) == {
            "phase3_orders_fact": ["regions"],
            "phase3_payments_fact": ["regions", "region_details"],
        }

        def query(field, measure):
            return routes.ExecuteRequest(
                model_id=str(ids.root_model), protocol="jdbc", force_route="source",
                raw_query=f"SELECT {field}, SUM({measure}) AS total FROM {slug} GROUP BY {field} ORDER BY {field}",
            )

        for fact, key, measure, field in (
            ("phase3_orders_fact", "sales_region_key", "actual_sales", "region_name"),
            ("phase3_payments_fact", "budget_region_code", "budget", "region_name"),
            ("phase3_payments_fact", "budget_region_code", "budget", "territory"),
        ):
            async with factory() as db:
                expected = (await db.execute(text(
                    f'SELECT {field}, SUM(f.value) FROM "{schema}".{fact} f '
                    f'JOIN "{schema}".regions r ON f.{key} = r.region_key '
                    f'JOIN "{schema}".region_details d ON d.detail_key = r.region_key '
                    f"GROUP BY {field} ORDER BY {field}"
                ))).all()
            answer = await jdbc._execute(factory, ids, principal=None, request=query(field, measure))
            assert [(row[field], row["total"]) for row in answer.rows] == [tuple(row) for row in expected]
            assert len(expected) == 2

        with pytest.raises(HTTPException) as refused:
            await jdbc._execute(factory, ids, principal=None, request=query("territory", "actual_sales"))
        assert refused.value.status_code == 422
        assert refused.value.detail["error_type"] == "measures_not_available_by_dimensions"
        assert refused.value.detail["offending_pairs"] == [
            {"measure_name": "actual_sales", "dimension_name": "territory"},
        ]
