"""A small, real metadata model for recorded-workload binding contracts."""
from __future__ import annotations

import copy
import uuid
from types import SimpleNamespace

from sqlalchemy import select

from shared.db.model_write_lock_guard import model_write_lock_exempt
from shared.db.models import (
    DataSource, DataTag, Dimension, LocalUser, Model, ModelColumn, ModelTable, ModelVersion, Persona,
    PersonaTagRestriction, Project, ProjectConnection, RowSecurityRule, data_tag_columns,
)


def workload_test_account_id(identity: str) -> uuid.UUID:
    """Use the same fixture row ID in the test process and its router subprocess."""
    return uuid.uuid5(uuid.NAMESPACE_URL, f"tessallite.test/workload/{identity}")


def joined_population_snapshot():
    """Two independent facts; only sales declares a mandatory lookup join."""
    return {
        "data_sources": [{"id": "lookup_source", "default_schema": "original"}],
        "tables": [{"id": "sales", "table_type": "fact", "physical_name": "sales"},
                   {"id": "stock", "table_type": "fact", "physical_name": "stock"},
                   {"id": "lookup", "table_type": "dim_detail", "source_id": "lookup_source",
                    "physical_name": "lookup"}],
        "columns": [{"id": "amount", "model_table_id": "sales", "column_name": "amount"},
                    {"id": "units", "model_table_id": "stock", "column_name": "units"},
                    {"id": "lookup_key", "model_table_id": "lookup", "column_name": "code", "data_type": "text"}],
        "measures": [{"id": "revenue", "name": "revenue", "source_column_id": "amount"},
                     {"id": "on_hand", "name": "on_hand", "source_column_id": "units"}],
        "joins": [{"id": "lookup_join", "left_table_id": "sales", "right_table_id": "lookup",
                   "left_column_id": "amount", "right_column_id": "lookup_key", "join_type": "inner",
                   "population_participation": "population_defining"}],
        "fact_groups": [{"id": "sales_group", "table_bindings": [
            {"id": "sales_binding", "model_table_id": "sales"},
            {"id": "lookup_binding", "model_table_id": "lookup"}]},
            {"id": "stock_group", "table_bindings": [{"id": "stock_binding", "model_table_id": "stock"}]}],
    }


def shared_dimension_population_snapshot():
    """Two populations share Region; only Sales has the mandatory lookup."""
    snapshot = joined_population_snapshot()
    snapshot["tables"].append({"id": "regions", "table_type": "dim_detail", "physical_name": "regions"})
    # A dimension's column id is typed by its UUID column (Bug-13111).
    region_code = str(uuid.uuid5(uuid.NAMESPACE_OID, "region_code"))
    snapshot["columns"].append({"id": region_code, "model_table_id": "regions", "column_name": "region"})
    snapshot["dimensions"] = [{"id": "region", "name": "region", "source_column_id": region_code}]
    for group in snapshot["fact_groups"]:
        group["table_bindings"].append({"id": group["id"] + "_region", "model_table_id": "regions"})
    return snapshot


def conformed_workload_snapshots(snapshot):
    """Two facts share native Region/Country; only Sales remaps Region."""
    old = copy.deepcopy(snapshot)
    mid = old["model"]["id"]
    fact = old["tables"][0]
    region = old["dimensions"][0]
    lookup, other_fact, other_key, other_amount = [str(uuid.uuid4()) for _ in range(4)]
    region_column, country_column, country_id, other_measure = [str(uuid.uuid4()) for _ in range(4)]
    old["tables"] += [{**fact, "id": lookup, "table_type": "dim_detail", "alias": "geo",
                       "physical_name": "geography"},
                      {**fact, "id": other_fact, "alias": "other_fact", "physical_name": "other_sales"}]
    old["columns"] += [{"id": cid, "model_table_id": table, "column_name": name,
                        "data_type": dtype, "is_hidden": False}
                       for cid, table, name, dtype in [
                           (region_column, lookup, "region", "text"), (country_column, lookup, "country", "text"),
                           (other_key, other_fact, "region", "text"), (other_amount, other_fact, "amount", "numeric")]]
    region["source_column_id"] = region_column
    old["dimensions"].append({**region, "id": country_id, "name": "country", "source_column_id": country_column})
    old["measures"].append({**old["measures"][0], "id": other_measure, "name": "other_revenue",
                            "source_column_id": other_amount})
    old["joins"] = [{"id": str(uuid.uuid4()), "left_table_id": table, "right_table_id": lookup,
                     "left_column_id": key, "right_column_id": region_column, "join_type": "left",
                     "population_participation": "preserve_base_rows"}
                    for table, key in [(fact["id"], old["columns"][0]["id"]), (other_fact, other_key)]]
    old["fact_groups"] = [{"id": str(uuid.uuid4()), "model_id": mid, "name": name,
                           "table_bindings": [{"id": str(uuid.uuid4()), "model_table_id": table}
                                              for table in [table_id, lookup]]}
                          for name, table_id in [("Sales", fact["id"]), ("Other", other_fact)]]
    identity = str(uuid.uuid4())
    old["conformed_dimensions"] = [{"id": identity, "name": "region", "bindings": [
        {"id": str(uuid.uuid4()), "model_id": mid, "fact_group_id": group["id"],
         "conformed_dimension_id": identity, "dimension_id": region["id"],
         "key_column_id": region_column, "key_data_type": "text", "compatibility": "exact", "grain_rank": 0}
        for group in old["fact_groups"]]}]
    new = copy.deepcopy(old)
    new["conformed_dimensions"][0]["bindings"][0].update(
        dimension_id=country_id, key_column_id=country_column,
    )
    return old, new


async def seed_workload_model(session, *, mode="allow_list"):
    """Two personas, two measures; only the first persona's scope changes."""
    mid, project, connection, source, table = [uuid.uuid4() for _ in range(5)]
    region, revenue, margin, pid, other, old_id, new_id = [uuid.uuid4() for _ in range(7)]
    column_ids = [uuid.uuid4() for _ in range(3)]
    with_settings = {"included_measure_ids": [str(revenue), str(margin)]}
    async with model_write_lock_exempt(session, "test: recorded workload fixture"):
        if (await session.execute(select(LocalUser).where(
                LocalUser.email == "recorded-analyst"))).scalar_one_or_none() is None:
            session.add(LocalUser(id=workload_test_account_id("recorded-analyst"),
                                  username="recorded-analyst", email="recorded-analyst",
                                  hashed_password="unused", role="viewer", is_active=True))
        session.add(Project(id=project, slug=f"p{project.hex}", display_name="P"))
        await session.flush()
        session.add(Model(id=mid, project_id=project, slug="sales", display_name="Sales", seed="s"))
        session.add(ProjectConnection(id=connection, project_id=project, display_name="unused test source",
                                      connection_type="postgresql", encrypted_credentials=b"unused", config={}))
        await session.flush()
        session.add(DataSource(id=source, model_id=mid, project_connection_id=connection,
                               source_type="postgresql", display_name="Source", config={}))
        await session.flush()
        session.add(ModelTable(id=table, model_id=mid, source_id=source, table_type="fact",
                               physical_name="source_sales", alias="f", display_name="Sales"))
        await session.flush()
        columns = [{"id": str(cid), "model_table_id": str(table), "column_name": name,
                    "data_type": dtype, "is_hidden": False}
                   for cid, name, dtype in zip(column_ids, ("region", "amount", "profit"), ("text", "numeric", "numeric"))]
        session.add_all([ModelColumn(id=uuid.UUID(c["id"]), model_table_id=table,
                                    column_name=c["column_name"], data_type=c["data_type"]) for c in columns])
        await session.flush()
        session.add(Dimension(id=region, model_id=mid, name="region", source_column_id=column_ids[0]))
        personas = [{"id": str(p), "model_id": str(mid), "name": name, "slug": slug, **with_settings}
                    for p, name, slug in ((pid, "Scoped", "scoped"), (other, "Other", "other"))]
        session.add_all([Persona(id=uuid.UUID(p["id"]), model_id=mid, name=p["name"], slug=p["slug"],
                                **with_settings) for p in personas])
        old = {"model": {"id": str(mid), "slug": "sales"},
               "tables": [{"id": str(table), "model_id": str(mid), "source_id": str(source),
                           "table_type": "fact", "physical_name": "source_sales", "alias": "f"}],
               "columns": columns,
               "dimensions": [{"id": str(region), "model_id": str(mid), "name": "region",
                               "source_column_id": str(column_ids[0]), "is_hidden": False}],
               "measures": [{"id": str(m), "model_id": str(mid), "name": name,
                             "source_column_id": str(c), "measure_type": "standard", "default_agg": "sum",
                             "data_type": "numeric", "is_additive": True, "is_hidden": False}
                            for m, c, name in ((revenue, column_ids[1], "revenue"), (margin, column_ids[2], "margin"))],
               "data_sources": [{"id": str(source), "model_id": str(mid), "source_type": "postgresql"}],
               "personas": personas}
        selected = copy.deepcopy(old)
        await session.flush()
        persona = await session.get(Persona, pid)
        if mode == "allow_list":
            persona.included_measure_ids = [str(margin)]
            selected["personas"][0]["included_measure_ids"] = [str(margin)]
        elif mode == "cls":
            tag = uuid.uuid4()
            session.add(DataTag(id=tag, model_id=mid, tag_name="restricted"))
            await session.flush()
            await session.execute(data_tag_columns.insert().values(tag_id=tag, model_column_id=column_ids[1]))
            session.add(PersonaTagRestriction(persona_id=pid, data_tag_id=tag))
            selected["data_tags"] = [{"id": str(tag), "column_ids": [str(column_ids[1])]}]
            selected["persona_tag_restrictions"] = [{"persona_id": str(pid), "data_tag_id": str(tag)}]
        elif mode == "row_security":
            rule = uuid.uuid4()
            policy = {"rule_type": "role_predicate", "is_enabled": True,
                      "dimension_path": "region", "applies_to_roles": ["analyst"],
                      "predicate_expression": "dimension_equals('region', 'E')"}
            session.add(RowSecurityRule(id=rule, model_id=mid, name="Regions", **policy))
            selected["row_security_rules"] = [{"id": str(rule), **policy}]
        else:
            raise ValueError(mode)
        session.add_all([
            ModelVersion(id=old_id, model_id=mid, version_number=1, snapshot_json=old, created_by="test"),
            ModelVersion(id=new_id, model_id=mid, version_number=2, snapshot_json=selected, created_by="test"),
        ])
        await session.flush()
        model = await session.get(Model, mid)
        model.deployed_version_id, model.deploy_epoch = new_id, 2
        await session.commit()
    return SimpleNamespace(model_id=mid, persona_id=pid, other_persona_id=other,
                           old_version=old_id, new_version=new_id, old=old, selected=selected)
