"""Real-PostgreSQL proof for the Tessallite 2.0 Phase 1 declarations.

The unit suites prove the validation branches, but they cannot prove that a
clean tenant schema carries the new tables, constraints, stable references,
and immutable model-version boundary together.  This module runs the normal
tenant Alembic chain in a disposable schema and then exercises the existing
ORM/snapshot path against that schema.

Run with a disposable PostgreSQL database, for example:

    TESSALLITE_VERSIONING_DB_URL=postgresql+asyncpg://tessallite:password@127.0.0.1:55439/tessallite_system \
      pytest tessallite/services/model-service/tests/integration/test_phase1_declarations_db.py -v

No SQLite or fake session is used at the boundary.  The module skips when no
explicit integration database URL is supplied.
"""
from __future__ import annotations

import copy
import json
import asyncio
import contextvars
import os
import subprocess
import sys
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import AsyncIterator
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
import pytest_asyncio
import yaml
from fastapi import HTTPException
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from shared.tests.schema_setup import delete_all_rows

from shared.db.models import (
    ConformedDimension,
    DataSource,
    Dimension,
    FactGroup,
    FactGroupDimensionBinding,
    FactGroupTableBinding,
    HierarchyDefinition,
    HierarchyLevel,
    Model,
    ModelColumn,
    ModelTable,
    ModelVersion,
    Measure,
    Persona,
    Project,
    ProjectConnection,
    ProjectCrossModelRecipe,
)
from shared.git.model_repo import GitRemote, get_file_at, get_log
from shared.model_snapshot.rehydrator import (
    RehydrationMode,
    rehydrate_into_live,
)
from shared.model_snapshot.project_rehydrator import ProjectImportError, import_project, plan_project_import
from shared.model_snapshot.project_serialiser import export_project
from shared.model_snapshot.serialiser import SnapshotReferenceError, snapshot_model
from shared.db.model_write_lock_guard import model_write_lock_exempt
from src.api._model_lock import acquire_model_definition_lock
from src.api._scope import ensure_ref_in_model
from src.api.conformed_dimensions import (
    _identity_or_404,
    _validate_binding,
)
from shared.schemas.domains.conformed_dimensions import (
    ConformedDimensionCreate,
    ConformedDimensionUpdate,
    FactGroupDimensionBindingCreate,
    FactGroupDimensionBindingUpdate,
)
from shared.schemas.domains.fact_groups import (
    FactGroupTableBindingCreate,
    FactGroupUpdate,
)
from shared.schemas.pydantic_models import MeasureCreate, MeasureUpdate
from shared.semantic.model_alerts import (
    CATEGORY_INVALID_MEASURE,
    CATEGORY_INVALID_SHARED_CALCULATION,
    list_open_alerts,
)
from src.api.conformed_dimensions import (
    add_conformed_dimension_binding,
    conformed_binding_options,
    create_conformed_dimension,
    delete_conformed_dimension,
    delete_conformed_dimension_binding,
    get_conformed_dimension,
    list_conformed_dimensions,
    update_conformed_dimension,
    update_conformed_dimension_binding,
)
from src.api.fact_groups import delete_fact_group, update_fact_group
from src.api.measures import create_measure, delete_measure, update_measure
from src.api.models import delete_model
from src.api.sources import delete_source
from src.api.tables import delete_table
from src.api.versions import (
    CreateVersionBody,
    DeployBody,
    GitRetryBody,
    create_version,
    deploy_model,
    retry_version_git_sync,
    undeploy_model,
)
from src.auth.middleware import CurrentUser


pytestmark = [pytest.mark.integration]

_DB_URL = os.environ.get("TESSALLITE_VERSIONING_DB_URL") or os.environ.get(
    "TESSALLITE_IMPORTER_REHYDRATION_DB_URL"
)
_REPO_ROOT = Path(__file__).resolve().parents[4]
_MIGRATIONS_DIR = _REPO_ROOT / "shared" / "db" / "migrations"


def _engine_for_schema(schema: str):
    return create_async_engine(
        _DB_URL, future=True,
        connect_args={"server_settings": {"search_path": schema}},
    )


_MIGRATED_SCHEMA: str | None = None
_TENANT_DATA_TABLES = text(
    "SELECT table_name FROM information_schema.tables WHERE table_schema = :schema "
    "AND table_type = 'BASE TABLE' "
    "AND table_name NOT IN ('alembic_version', 'kpi_inactive_target_cutover')"
)


@pytest_asyncio.fixture
async def _migrated_db() -> AsyncIterator[tuple[async_sessionmaker, str]]:
    """Create one disposable tenant schema through the real Alembic chain."""
    from shared.config.resolver import clear_cache

    # Reused schemas represent a fresh tenant state in each case. Direct fixture
    # inserts bypass the setting writer's normal cache invalidation.
    clear_cache()
    if not _DB_URL:
        pytest.skip(
            "TESSALLITE_VERSIONING_DB_URL/importer URL is not configured; "
            "real PostgreSQL evidence is required for this module"
        )

    # The real migration chain takes about twelve seconds. It runs once per
    # run; a later case starts from the same schema with tenant data removed.
    # Keep the revision and the durable KPI cutover completion record.
    global _MIGRATED_SCHEMA
    if _MIGRATED_SCHEMA is not None:
        schema = _MIGRATED_SCHEMA
        cleanup = create_async_engine(_DB_URL, future=True)
        async with cleanup.begin() as connection:
            names = (await connection.execute(_TENANT_DATA_TABLES, {"schema": schema})).scalars().all()
            await delete_all_rows(connection, schema, names)
        await cleanup.dispose()
        engine = _engine_for_schema(schema)
        try:
            yield async_sessionmaker(engine, expire_on_commit=False,
                                     info={"tenant_id": schema.removesuffix("_meta")}), schema
        finally:
            await engine.dispose()
        return

    tenant_slug = f"phase1decl_{uuid.uuid4().hex}"
    schema = f"{tenant_slug}_meta"
    environment = os.environ.copy()
    environment.update(
        {
            "DATABASE_URL": _DB_URL,
            "MIGRATE_MODE": "tenant",
            "TENANT_SLUG": tenant_slug,
            "PYTHONPATH": os.pathsep.join(
                part
                for part in (
                    str(_REPO_ROOT),
                    str(_REPO_ROOT / "services" / "model-service"),
                    environment.get("PYTHONPATH", ""),
                )
                if part
            ),
        }
    )
    migration = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "tenant@head"],
        cwd=_MIGRATIONS_DIR,
        env=environment,
        check=False,
        capture_output=True,
        text=True,
    )
    if migration.returncode != 0:
        pytest.fail(
            "tenant@head failed for the disposable Phase 1 schema:\n"
            f"STDOUT:\n{migration.stdout}\nSTDERR:\n{migration.stderr}"
        )

    engine = _engine_for_schema(schema)
    factory = async_sessionmaker(engine, expire_on_commit=False,
                                 info={"tenant_id": schema.removesuffix("_meta")})
    # A separate connection: this check must not touch the session pool the test uses.
    probe_engine = create_async_engine(_DB_URL, future=True)
    async with probe_engine.connect() as probe:
        names = (await probe.execute(_TENANT_DATA_TABLES, {"schema": schema})).scalars().all()
        seeded = (await probe.execute(text("SELECT string_agg(name, ', ') FROM (" + " UNION ALL ".join(
            f"SELECT '{name}' AS name WHERE EXISTS (SELECT 1 FROM \"{schema}\".\"{name}\")" for name in names
        ) + ") filled"))).scalar_one()
    await probe_engine.dispose()
    assert not seeded, f"the migration seeds rows in {seeded}; reuse would remove them"
    _MIGRATED_SCHEMA = schema
    try:
        yield factory, schema
    finally:
        await engine.dispose()


@dataclass(frozen=True)
class _DeclarationFixture:
    project_id: uuid.UUID
    foreign_project_id: uuid.UUID
    model_id: uuid.UUID
    second_model_id: uuid.UUID
    foreign_model_id: uuid.UUID
    source_id: uuid.UUID
    table_id: uuid.UUID
    second_table_id: uuid.UUID
    foreign_table_id: uuid.UUID
    column_id: uuid.UUID
    second_column_id: uuid.UUID
    foreign_column_id: uuid.UUID
    dimension_id: uuid.UUID
    alternate_dimension_id: uuid.UUID
    second_dimension_id: uuid.UUID
    foreign_dimension_id: uuid.UUID
    measure_id: uuid.UUID
    second_measure_id: uuid.UUID
    fact_group_id: uuid.UUID
    second_fact_group_id: uuid.UUID
    conformed_id: uuid.UUID
    first_binding_id: uuid.UUID
    second_binding_id: uuid.UUID
    persona_id: uuid.UUID
    recipe_id: uuid.UUID


async def _seed_declarations(
    session: AsyncSession, *, with_shared_calculation: bool = True,
) -> _DeclarationFixture:
    """Seed the base models and, when needed, their shared calculation."""
    async with model_write_lock_exempt(session, "test: Phase 1 declaration fixture setup"):
        return await _seed_declarations_unlocked(session, with_shared_calculation=with_shared_calculation)


async def _seed_declarations_unlocked(
    session: AsyncSession, *, with_shared_calculation: bool,
) -> _DeclarationFixture:
    project_id = uuid.uuid4()
    foreign_project_id = uuid.uuid4()
    model_id, second_model_id, foreign_model_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    connection_id, foreign_connection_id = uuid.uuid4(), uuid.uuid4()
    source_id, second_source_id, foreign_source_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    table_id, second_table_id, foreign_table_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    column_id, second_column_id, foreign_column_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    dimension_id, alternate_dimension_id, second_dimension_id, foreign_dimension_id = (
        uuid.uuid4(),
        uuid.uuid4(),
        uuid.uuid4(),
        uuid.uuid4(),
    )
    measure_id, second_measure_id = uuid.uuid4(), uuid.uuid4()
    fact_group_id, second_fact_group_id = uuid.uuid4(), uuid.uuid4()
    conformed_id = uuid.uuid4()
    first_binding_id, second_binding_id = uuid.uuid4(), uuid.uuid4()
    persona_id = uuid.uuid4()
    recipe_id = uuid.uuid4()

    session.add_all(
        [
            Project(id=project_id, slug=f"phase1-{project_id.hex[:8]}", display_name="Phase 1"),
            Project(id=foreign_project_id, slug=f"foreign-{foreign_project_id.hex[:8]}", display_name="Foreign"),
        ]
    )
    session.add_all(
        [
            ProjectConnection(
                id=connection_id,
                project_id=project_id,
                display_name="Phase source",
                connection_type="postgresql",
                encrypted_credentials=b"x",
                config={},
            ),
            ProjectConnection(
                id=foreign_connection_id,
                project_id=foreign_project_id,
                display_name="Foreign source",
                connection_type="postgresql",
                encrypted_credentials=b"x",
                config={},
            ),
        ]
    )
    await session.flush()
    session.add_all(
        [
            Model(
                id=model_id,
                project_id=project_id,
                slug=f"sales-{model_id.hex[:8]}",
                display_name="Sales",
                seed=model_id.hex,
            ),
            Model(
                id=second_model_id,
                project_id=project_id,
                slug=f"units-{second_model_id.hex[:8]}",
                display_name="Units",
                seed=second_model_id.hex,
            ),
            Model(
                id=foreign_model_id,
                project_id=foreign_project_id,
                slug=f"foreign-{foreign_model_id.hex[:8]}",
                display_name="Foreign model",
                seed=foreign_model_id.hex,
            ),
        ]
    )
    await session.flush()

    session.add_all(
        [
            DataSource(
                id=source_id,
                model_id=model_id,
                project_connection_id=connection_id,
                source_type="postgresql",
                display_name="Sales source",
                config={},
            ),
            DataSource(
                id=second_source_id,
                model_id=second_model_id,
                project_connection_id=connection_id,
                source_type="postgresql",
                display_name="Units source",
                config={},
            ),
            DataSource(
                id=foreign_source_id,
                model_id=foreign_model_id,
                project_connection_id=foreign_connection_id,
                source_type="postgresql",
                display_name="Foreign source",
                config={},
            ),
        ]
    )
    session.add_all(
        [
            ModelTable(
                id=table_id,
                model_id=model_id,
                source_id=source_id,
                table_type="fact",
                physical_name="sales_fact",
                alias="sales_fact",
                display_name="Sales fact",
            ),
            ModelTable(
                id=second_table_id,
                model_id=second_model_id,
                source_id=second_source_id,
                table_type="fact",
                physical_name="units_fact",
                alias="units_fact",
                display_name="Units fact",
            ),
            ModelTable(
                id=foreign_table_id,
                model_id=foreign_model_id,
                source_id=foreign_source_id,
                table_type="fact",
                physical_name="foreign_fact",
                alias="foreign_fact",
                display_name="Foreign fact",
            ),
        ]
    )
    # The two operand columns serve as both integer customer keys and SUM inputs.
    session.add_all(
        [
            ModelColumn(
                id=column_id,
                model_table_id=table_id,
                column_name="customer_id",
                display_name="Customer ID",
                data_type="integer",
                is_primary_key=True,
            ),
            ModelColumn(
                id=second_column_id,
                model_table_id=second_table_id,
                column_name="customer_id",
                display_name="Customer ID",
                data_type="integer",
                is_primary_key=True,
            ),
            ModelColumn(
                id=foreign_column_id,
                model_table_id=foreign_table_id,
                column_name="customer_id",
                display_name="Customer ID",
                data_type="uuid",
                is_primary_key=True,
            ),
        ]
    )
    await session.flush()
    session.add_all(
        [
            Dimension(
                id=dimension_id,
                model_id=model_id,
                name="Customer",
                display_name="Customer",
                source_column_id=column_id,
            ),
            Dimension(
                id=alternate_dimension_id,
                model_id=model_id,
                name="Customer Alternate",
                display_name="Customer Alternate",
                source_column_id=column_id,
            ),
            Dimension(
                id=second_dimension_id,
                model_id=second_model_id,
                name="Customer",
                display_name="Customer",
                source_column_id=second_column_id,
            ),
            Dimension(
                id=foreign_dimension_id,
                model_id=foreign_model_id,
                name="Customer",
                display_name="Customer",
                source_column_id=foreign_column_id,
            ),
            Measure(
                id=measure_id,
                model_id=model_id,
                name="Revenue",
                display_name="Revenue",
                source_column_id=column_id,
            ),
            Measure(
                id=second_measure_id,
                model_id=second_model_id,
                name="Units",
                display_name="Units",
                # Lane 4: a program operand's measure must belong to its model's
                # fact-group family, which follows its physical column.
                source_column_id=second_column_id,
            ),
        ]
    )
    await session.flush()

    session.add_all(
        [
            FactGroup(
                id=fact_group_id,
                model_id=model_id,
                name="Sales Orders",
                slug="sales_orders",
            ),
            FactGroup(
                id=second_fact_group_id,
                model_id=second_model_id,
                name="Unit Orders",
                slug="unit_orders",
            ),
        ]
    )
    await session.flush()
    session.add_all(
        [
            FactGroupTableBinding(
                fact_group_id=fact_group_id,
                model_table_id=table_id,
            ),
            FactGroupTableBinding(
                fact_group_id=second_fact_group_id,
                model_table_id=second_table_id,
            ),
        ]
    )
    await session.flush()
    session.add(
        ConformedDimension(
            id=conformed_id,
            project_id=project_id,
            name="Customer Identity",
            display_name="Customer",
        )
    )
    await session.flush()
    session.add_all(
        [
            FactGroupDimensionBinding(
                id=first_binding_id,
                model_id=model_id,
                fact_group_id=fact_group_id,
                dimension_id=dimension_id,
                conformed_dimension_id=conformed_id,
            ),
            FactGroupDimensionBinding(
                id=second_binding_id,
                model_id=second_model_id,
                fact_group_id=second_fact_group_id,
                dimension_id=second_dimension_id,
                conformed_dimension_id=conformed_id,
            ),
        ]
    )
    persona = Persona(
        id=persona_id,
        model_id=model_id,
        name="Analyst",
        slug="analyst",
        included_measure_ids=[str(measure_id)],
        included_dimension_ids=[str(dimension_id)],
        included_hierarchy_ids=[],
        audience_roles=["analyst"],
        default_filters={},
        bypass_row_security=False,
        includes_hidden_columns=False,
    )
    session.add(persona)
    if with_shared_calculation:
        operand_a, operand_b = uuid.uuid4(), uuid.uuid4()
        semantic_program = {
            "kind": "table_program",
            "operands": [
                {
                    "id": str(operand_a),
                    "name": "sales",
                    "model_id": str(model_id),
                    "fact_group_id": str(fact_group_id),
                    "measure_ids": [str(measure_id)],
                    "dimension_bindings": [
                        {
                            "conformed_dimension_id": str(conformed_id),
                            "binding_id": str(first_binding_id),
                            "grain_rank": 0,
                        }
                    ],
                },
                {
                    "id": str(operand_b),
                    "name": "units",
                    "model_id": str(second_model_id),
                    "fact_group_id": str(second_fact_group_id),
                    "measure_ids": [str(second_measure_id)],
                    "dimension_bindings": [
                        {
                            "conformed_dimension_id": str(conformed_id),
                            "binding_id": str(second_binding_id),
                            "grain_rank": 0,
                        }
                    ],
                },
            ],
            "combine": {
                "op": "add",
                "args": [
                    {"ref": {"operand_id": str(operand_a), "measure_id": str(measure_id)}},
                    {"ref": {"operand_id": str(operand_b), "measure_id": str(second_measure_id)}},
                ],
            },
            "output": {
                "shape": "row_aligned",
                "columns": [{"name": "combined_value", "data_type": "numeric", "source": None}],
                "alignment": [{"conformed_dimension_id": str(conformed_id), "grain_rank": 0}],
            },
        }
        session.add(
            ProjectCrossModelRecipe(
                id=recipe_id,
                project_id=project_id,
                name="Revenue plus units",
                description="Stable shared calculation declaration",
                parameters=[],
                steps=[],
                combine=None,
                semantic_program=semantic_program,
                notes="Phase 1 declaration",
            )
        )
    await session.commit()
    return _DeclarationFixture(
        project_id=project_id,
        foreign_project_id=foreign_project_id,
        model_id=model_id,
        second_model_id=second_model_id,
        foreign_model_id=foreign_model_id,
        source_id=source_id,
        table_id=table_id,
        second_table_id=second_table_id,
        foreign_table_id=foreign_table_id,
        column_id=column_id,
        second_column_id=second_column_id,
        foreign_column_id=foreign_column_id,
        dimension_id=dimension_id,
        alternate_dimension_id=alternate_dimension_id,
        second_dimension_id=second_dimension_id,
        foreign_dimension_id=foreign_dimension_id,
        measure_id=measure_id,
        second_measure_id=second_measure_id,
        fact_group_id=fact_group_id,
        second_fact_group_id=second_fact_group_id,
        conformed_id=conformed_id,
        first_binding_id=first_binding_id,
        second_binding_id=second_binding_id,
        persona_id=persona_id,
        recipe_id=recipe_id,
    )


@pytest.mark.asyncio
async def test_clean_tenant_chain_and_scoped_declaration_crud(_migrated_db):
    factory, _schema = _migrated_db
    async with factory() as session:
        head = (
            await session.execute(text("SELECT version_num FROM alembic_version"))
        ).scalar_one()
        # The clean tenant chain reaches the newest tenant revision. Bug-10546:
        # read it from the migration scripts; a pinned id went stale at 0247.
        from alembic.config import Config
        from alembic.script import ScriptDirectory

        scripts = ScriptDirectory.from_config(Config(str(_MIGRATIONS_DIR / "alembic.ini")))
        assert head == scripts.revision_map.get_current_head("tenant")
        semantic_column = (
            await session.execute(
                text(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_schema = current_schema() "
                    "AND table_name = 'project_cross_model_recipes' "
                    "AND column_name = 'semantic_program'"
                )
            )
        ).scalar_one()
        assert semantic_column == "semantic_program"

        fixture = await _seed_declarations(session)
        group = await session.get(FactGroup, fixture.fact_group_id)
        assert group is not None
        assert group.name == "Sales Orders"
        table_binding = (
            await session.execute(
                select(FactGroupTableBinding).where(
                    FactGroupTableBinding.fact_group_id == group.id,
                    FactGroupTableBinding.model_table_id == fixture.table_id,
                )
            )
        ).scalar_one()
        assert table_binding.model_table_id == fixture.table_id
        binding = await session.get(FactGroupDimensionBinding, fixture.first_binding_id)
        assert binding is not None
        assert binding.fact_group_id == group.id
        assert binding.dimension_id == fixture.dimension_id
        recipe = await session.get(ProjectCrossModelRecipe, fixture.recipe_id)
        assert recipe is not None
        assert recipe.semantic_program["operands"][1]["model_id"] == str(fixture.second_model_id)

        with pytest.raises(HTTPException) as foreign_table:
            await ensure_ref_in_model(
                session,
                ModelTable,
                ref_id=fixture.foreign_table_id,
                model_id=fixture.model_id,
                project_id=fixture.project_id,
                field_name="table_bindings",
                noun="a model table",
                required=True,
            )
        assert foreign_table.value.status_code == 422

        with pytest.raises(HTTPException) as foreign_binding:
            await _validate_binding(
                session,
                project_id=fixture.project_id,
                model_id=fixture.model_id,
                body=FactGroupDimensionBindingCreate(
                    fact_group_id=fixture.second_fact_group_id,
                    dimension_id=fixture.second_dimension_id,
                ),
            )
        assert foreign_binding.value.status_code == 422
        await session.rollback()


@pytest.mark.asyncio
async def test_published_snapshot_pins_names_and_cross_model_refs(_migrated_db):
    factory, _schema = _migrated_db
    async with factory() as session:
        fixture = await _seed_declarations(session)
        snapshot = await snapshot_model(fixture.model_id, session)
        assert snapshot["fact_groups"][0]["name"] == "Sales Orders"
        assert snapshot["fact_groups"][0]["slug"] == "sales_orders"
        assert snapshot["fact_groups"][0]["table_bindings"][0][
            "model_table_id"
        ] == str(fixture.table_id)
        assert snapshot["conformed_dimensions"][0]["name"] == "Customer Identity"
        assert snapshot["conformed_dimensions"][0]["bindings"][0][
            "dimension_id"
        ] == str(fixture.dimension_id)
        assert "allocation_rules" not in snapshot
        assert snapshot["semantic_programs"][0]["name"] == "Revenue plus units"
        assert snapshot["semantic_programs"][0]["semantic_program"]["operands"][1]["model_id"] == str(fixture.second_model_id)
        assert "audience_bindings" not in snapshot

        stored = ModelVersion(
            id=uuid.uuid4(),
            model_id=fixture.model_id,
            version_number=1,
            snapshot_json=copy.deepcopy(snapshot),
            created_by="phase1-postgres-test",
        )
        stored_id = stored.id
        async with model_write_lock_exempt(
            session, "test: immutable version row fixture"
        ):
            session.add(stored)
            await session.commit()

        group = await session.get(FactGroup, fixture.fact_group_id)
        identity = await session.get(ConformedDimension, fixture.conformed_id)
        persona = await session.get(Persona, fixture.persona_id)
        recipe = await session.get(ProjectCrossModelRecipe, fixture.recipe_id)
        async with model_write_lock_exempt(
            session, "test: draft isolation mutation"
        ):
            group.name = "Draft Sales Orders"
            identity.name = "Draft Customer Identity"
            persona.included_measure_ids = []
            recipe.name = "Draft Revenue plus units"
            recipe.semantic_program = copy.deepcopy(recipe.semantic_program)
            recipe.semantic_program["output"]["columns"][0]["name"] = "draft_value"
            await session.commit()

        version = await session.get(ModelVersion, stored.id)
        assert version.snapshot_json["fact_groups"][0]["name"] == "Sales Orders"
        assert version.snapshot_json["conformed_dimensions"][0]["name"] == "Customer Identity"
        assert version.snapshot_json["semantic_programs"][0]["name"] == "Revenue plus units"

        await acquire_model_definition_lock(session, fixture.model_id)
        await rehydrate_into_live(
            fixture.model_id,
            snapshot,
            session,
            mode=RehydrationMode.RESTORE,
            preserve_aggregates=True,
            preserve_pockets=False,
            restore_governance=True,
            actor="phase1-postgres-test",
        )
        await session.commit()

        restored_group = await session.get(FactGroup, fixture.fact_group_id)
        restored_identity = await session.get(ConformedDimension, fixture.conformed_id)
        restored_persona = await session.get(Persona, fixture.persona_id)
        restored_recipe = await session.get(ProjectCrossModelRecipe, fixture.recipe_id)
        assert restored_group.name == "Sales Orders"
        # Project conformed-dimension metadata is shared authoring state.  The
        # existing restore contract deliberately reuses the live identity
        # rather than replacing a newer project draft with one model's pinned
        # copy.  The immutable snapshot still carries the published name and
        # the binding is restored against that stable identity id.
        assert restored_identity.name == "Draft Customer Identity"
        # F006: a single-model RESTORE must not replace the editable
        # project-scoped recipe with the pinned copy from model A. The version
        # row above still owns that immutable copy; project authority remains
        # the draft edited after publication.
        assert restored_recipe.name == "Draft Revenue plus units"
        assert restored_recipe.semantic_program["output"]["columns"][0]["name"] == "draft_value"
        restored_version = await session.get(ModelVersion, stored_id)
        assert restored_version.snapshot_json["semantic_programs"][0]["name"] == "Revenue plus units"
        assert restored_version.snapshot_json["semantic_programs"][0]["semantic_program"]["output"]["columns"][0]["name"] == "combined_value"
        assert restored_persona.included_measure_ids == [str(fixture.measure_id)]


async def _align_by_segment_rollup(session: AsyncSession, fixture: _DeclarationFixture) -> uuid.UUID:
    """Give both models a Segment > Customer hierarchy and align the calculation by Segment.

    Returns the coarser hierarchy level of the second model.
    """
    coarse_levels = {}
    async with model_write_lock_exempt(session, "test: segment roll-up setup"):
        for model_id, table_id, key_id in (
            (fixture.model_id, fixture.table_id, fixture.column_id),
            (fixture.second_model_id, fixture.second_table_id, fixture.second_column_id),
        ):
            segment = ModelColumn(
                id=uuid.uuid4(), model_table_id=table_id, column_name="segment_id",
                display_name="Segment ID", data_type="integer",
            )
            hierarchy = HierarchyDefinition(id=uuid.uuid4(), model_id=model_id, name="Customers", type="explicit")
            session.add_all([segment, hierarchy])
            await session.flush()
            coarse = HierarchyLevel(
                id=uuid.uuid4(), hierarchy_id=hierarchy.id, name="Segment", ordinal=0,
                key_attribute_id=segment.id, key_attribute_source="physical_column",
            )
            session.add_all([
                Dimension(id=uuid.uuid4(), model_id=model_id, name="Segment",
                          display_name="Segment", source_column_id=segment.id),
                coarse,
                HierarchyLevel(
                    hierarchy_id=hierarchy.id, name="Customer", ordinal=1,
                    key_attribute_id=key_id, key_attribute_source="physical_column",
                ),
            ])
            coarse_levels[model_id] = coarse.id
        recipe = await session.get(ProjectCrossModelRecipe, fixture.recipe_id)
        program = copy.deepcopy(recipe.semantic_program)
        for operand in program["operands"]:
            operand["dimension_bindings"][0]["grain_rank"] = 1
        program["output"]["alignment"][0]["grain_rank"] = 1
        recipe.semantic_program = program
        await session.commit()
    return coarse_levels[fixture.second_model_id]


@pytest.mark.asyncio
@pytest.mark.parametrize("defect", ["measure", "binding", "conformed identity", "key column", "hierarchy level"])
async def test_calculation_publication_uses_the_operand_deployment(_migrated_db, defect):
    """Guards Bug-16999 and Bug-17014."""
    factory, _schema = _migrated_db
    async with factory() as session:
        fixture = await _seed_declarations(session)
        if defect == "hierarchy level":
            second_coarse_level = await _align_by_segment_rollup(session, fixture)
        home_snapshot = await snapshot_model(fixture.model_id, session)
        remote_snapshot = await snapshot_model(fixture.second_model_id, session)
        declaration = home_snapshot["semantic_programs"][0]
        program = declaration["semantic_program"]
        invalid_operand = copy.deepcopy(remote_snapshot)
        if defect == "measure":
            program["kind"] = "composite_measure"
            program["output"].update(shape="scalar", alignment=[])
            for operand in program["operands"]:
                operand["dimension_bindings"] = []
            composite_id = str(uuid.uuid4())
            declaration["home_measure_id"] = composite_id
            home_snapshot["measures"].append({
                "id": composite_id, "name": "Combined", "measure_type": "composite",
                "semantic_program_id": declaration["id"],
            })
            invalid_operand["measures"] = [
                row for row in remote_snapshot["measures"] if row["id"] != str(fixture.second_measure_id)
            ]
            refusal = "missing from its model/FactGroup"
        else:
            identity = invalid_operand["conformed_dimensions"][0]
            if defect == "binding":
                identity["bindings"].clear()
            elif defect == "conformed identity":
                identity["id"] = identity["bindings"][0]["conformed_dimension_id"] = str(uuid.uuid4())
            elif defect == "key column":
                for row in invalid_operand["dimensions"]:
                    if row["id"] == str(fixture.second_dimension_id):
                        row["source_column_id"] = None
            else:
                for hierarchy in invalid_operand["hierarchies"]:
                    hierarchy["levels"] = [level for level in hierarchy["levels"] if level["ordinal"] != 0]
            refusal = "shared dimension binding cannot be used in this model version"
            # This version predates the introduction of the shared calculation.
            invalid_operand["semantic_programs"] = []
        versions = [
            ModelVersion(id=uuid.uuid4(), model_id=model_id, version_number=number,
                         snapshot_json=shape, created_by="publication-test")
            for model_id, number, shape in [
                (fixture.model_id, 1, home_snapshot),
                (fixture.model_id, 2, home_snapshot),
                (fixture.second_model_id, 2, remote_snapshot),
                (fixture.second_model_id, 1, invalid_operand),
            ]
        ]
        home_v1, home_v2, valid_remote_version, older_remote_version = (version.id for version in versions)
        remote = await session.get(Model, fixture.second_model_id)
        async with model_write_lock_exempt(session, "test: stage immutable published versions"):
            session.add_all(versions)
            await session.flush()
            remote.deployed_version_id = valid_remote_version
            remote.last_published_version_id = valid_remote_version
            if defect == "measure":
                draft_operand = await session.get(Measure, fixture.second_measure_id)
                await session.delete(draft_operand)
            await session.commit()

        async def tenant_session(_tenant_id):
            async with factory() as deploy_session:
                yield deploy_session

        user = CurrentUser(
            user_id="publication-test", tenant_id=factory.kw["info"]["tenant_id"],
            email="publication-test@example.test", role="tenant_admin",
        )
        with (
            patch("src.api.versions.get_tenant_db", tenant_session),
            patch("src.api.versions._validate_join_population_on_deploy", AsyncMock(return_value=[])),
            patch("src.api.versions._stale_incompatible_artifacts", AsyncMock()),
            patch("src.api.versions.audit", AsyncMock()),
            patch("src.api.versions._enqueue_pending_kpi_reeval", AsyncMock()),
            patch("src.api.versions._evict_query_router_cache", AsyncMock()),
            patch("src.api.versions.finish_model_publication", AsyncMock()),
        ):
            published = await deploy_model(
                fixture.project_id, fixture.model_id, DeployBody(version_id=home_v1),
                current_user=user, system_db=None,
            )
            assert published["deployed_version_id"] == str(home_v1)

            async with model_write_lock_exempt(session, "test: select the older remote deployment"):
                remote.deployed_version_id = older_remote_version
                remote.last_published_version_id = older_remote_version
                await session.commit()
            with pytest.raises(HTTPException, match=f"operand 'units'.*{refusal}") as exc:
                await deploy_model(
                    fixture.project_id, fixture.model_id, DeployBody(version_id=home_v2),
                    current_user=user, system_db=None,
                )
            assert exc.value.status_code == 409
            home = await session.get(Model, fixture.model_id, populate_existing=True)
            assert home.deployed_version_id == home_v1

            if defect in ("key column", "hierarchy level"):
                async with model_write_lock_exempt(session, "test: break the operand draft"):
                    if defect == "key column":
                        dimension = await session.get(Dimension, fixture.second_dimension_id)
                        dimension.source_column_id = None
                    else:
                        await session.delete(await session.get(HierarchyLevel, second_coarse_level))
                    await session.commit()
                with pytest.raises(SnapshotReferenceError, match=refusal):
                    await snapshot_model(fixture.model_id, session)

            if defect == "measure":
                async with model_write_lock_exempt(session, "test: undeploy the composite operand"):
                    remote.deployed_version_id = None
                    remote.last_published_version_id = valid_remote_version
                    await session.commit()
                with pytest.raises(HTTPException, match="publish the operand model first") as undeployed:
                    await deploy_model(
                        fixture.project_id, fixture.model_id, DeployBody(version_id=home_v2),
                        current_user=user, system_db=None,
                    )
                assert undeployed.value.status_code == 409

                async with factory() as publishing_operand:
                    await publishing_operand.execute(
                        select(Model.id).where(Model.id == fixture.second_model_id).with_for_update()
                    )
                    with pytest.raises(HTTPException, match="Retry publication") as busy:
                        await deploy_model(
                            fixture.project_id, fixture.model_id, DeployBody(version_id=home_v2),
                            current_user=user, system_db=None,
                        )
                    assert busy.value.status_code == 503


@pytest.mark.asyncio
@pytest.mark.parametrize("expanded", [False, True])
async def test_deploy_and_retry_preserve_legacy_version_and_newer_head(_migrated_db, tmp_path, expanded):
    from shared.model_snapshot.yaml_serialiser import legacy_git_artifacts, snapshot_to_yaml

    factory, _ = _migrated_db
    async with factory() as session:
        fixture = await _seed_declarations(session)
        project = await session.get(Project, fixture.project_id)
        model = await session.get(Model, fixture.model_id)
        version_id = uuid.uuid4()
        async with model_write_lock_exempt(session, "test: previously synchronised model"):
            model.slug = model.slug.replace("-", "_")
            await session.flush()
            snapshot = await snapshot_model(model.id, session)
            # The shared calculation needs a saved Units operand before Sales can publish.
            session.add(ModelVersion(
                model_id=fixture.second_model_id, version_number=1,
                snapshot_json=await snapshot_model(fixture.second_model_id, session),
                created_by="publication-test",
            ))
            session.add(ModelVersion(
                id=version_id, model_id=model.id, version_number=1, snapshot_json=snapshot,
                created_by="publication-test", git_save_status="success", git_save_attempts=1,
            ))
            await session.commit()

    def git(*args, cwd=tmp_path):
        return subprocess.run(
            ["git", *args], cwd=cwd, check=True, capture_output=True, text=True,
        ).stdout.strip()

    bare = tmp_path / "remote.git"
    work = tmp_path / "writer"
    git("init", "-q", "-b", "main", str(work))
    path = work / "projects" / project.slug / "models" / model.slug
    path.mkdir(parents=True)
    content = snapshot_to_yaml(snapshot) if expanded else list(legacy_git_artifacts(snapshot))[-1]
    table = yaml.safe_load(content)["tables"][0]
    if expanded:
        assert table["columns"][0]["data_type"] == "integer"
    else:
        assert "columns" not in table
    (path / "model.yaml").write_text(content, encoding="utf-8")
    (path / "canvas_layout.json").write_text(json.dumps(snapshot["model"].get("canvas_layout") or {}))
    (path / ".version").write_text(json.dumps({"version": 1}))
    git("add", ".", cwd=work)
    author = ("-c", "user.name=Modeler", "-c", "user.email=modeler@example.test")
    git(*author, "commit", "-qm", "[model] v1: saved", cwd=work)
    prefix = f"{project.slug}/{model.slug}"
    legacy = f"{prefix}/v1"
    git("tag", legacy, cwd=work)
    saved = git("rev-parse", "HEAD", cwd=work)
    (path / "model.yaml").write_text("model: {name: newer}\n")
    git(*author, "commit", "-qam", "[model] v2: newer", cwd=work)
    tip = git("rev-parse", "HEAD", cwd=work)
    git("clone", "--bare", str(work), str(bare))

    async def tenant_session(_tenant_id):
        async with factory() as db:
            yield db

    user = CurrentUser(
        user_id="publication-test", tenant_id=factory.kw["info"]["tenant_id"],
        email="publication-test@example.test", role="tenant_admin",
    )
    target = (GitRemote(url=bare.as_uri()), project.slug)
    with (
        patch("src.api.versions.get_tenant_db", tenant_session),
        patch("src.api.versions.git_target", AsyncMock(return_value=target)),
        patch("src.api.versions._validate_join_population_on_deploy", AsyncMock(return_value=[])),
        patch("src.api.versions._stale_incompatible_artifacts", AsyncMock()),
        patch("src.api.versions.audit", AsyncMock()),
        patch("src.api.versions._enqueue_pending_kpi_reeval", AsyncMock()),
        patch("src.api.versions._evict_query_router_cache", AsyncMock()),
        patch("src.api.versions.finish_model_publication", AsyncMock()),
    ):
        offline = bare.rename(tmp_path / "offline.git")
        body = DeployBody(version_id=version_id)
        failed = await deploy_model(project.id, model.id, body, current_user=user, system_db=None)
        assert failed["git_deploy_status"] == "failure"
        assert failed["git_deploy_error"] == "remote_unavailable"
        offline.rename(bare)
        retried = await retry_version_git_sync(
            project.id, model.id, version_id, GitRetryBody(operation="deploy"), user,
        )
        assert retried.git_deploy_status == "success", retried.git_deploy_error
        assert retried.git_deploy_attempts == 2
        assert git("rev-parse", f"{prefix}/{version_id}/deploy/v1", cwd=bare) == saved
        published = await deploy_model(project.id, model.id, body, current_user=user, system_db=None)
        assert published["git_deploy_status"] == "success", published["git_deploy_error"]
        assert git("rev-parse", f"{prefix}/{version_id}/deploy/v1", cwd=bare) == saved
        assert git("rev-parse", legacy, cwd=bare) == saved
        assert git("rev-parse", "main", cwd=bare) == tip


@pytest.mark.asyncio
async def test_standalone_calculation_can_republish_either_undeployed_model_first(_migrated_db):
    factory, _schema = _migrated_db
    async with factory() as session:
        fixture = await _seed_declarations(session)
        models = [fixture.model_id, fixture.second_model_id]
        versions = {}
        for model_id in models:
            snapshot = await snapshot_model(model_id, session)
            versions[model_id] = ModelVersion(
                id=uuid.uuid4(), model_id=model_id, version_number=1,
                snapshot_json=snapshot, created_by="publication-test",
            )
        async with model_write_lock_exempt(session, "test: stage immutable versions"):
            session.add_all(versions.values())
            await session.commit()

        async def tenant_session(_tenant_id):
            async with factory() as deploy_session:
                yield deploy_session

        user = CurrentUser(
            user_id="publication-test", tenant_id=factory.kw["info"]["tenant_id"],
            email="publication-test@example.test", role="tenant_admin",
        )

        async def publish(model_id):
            version_id = versions[model_id].id
            result = await deploy_model(
                fixture.project_id, model_id, DeployBody(version_id=version_id),
                current_user=user, system_db=None,
            )
            assert result["deployed_version_id"] == str(version_id)

        with (
            patch("src.api.versions.get_tenant_db", tenant_session),
            patch("src.api.versions._validate_join_population_on_deploy", AsyncMock(return_value=[])),
            patch("src.api.versions._stale_incompatible_artifacts", AsyncMock()),
            patch("src.api.versions.audit", AsyncMock()),
            patch("src.api.versions._enqueue_pending_kpi_reeval", AsyncMock()),
            patch("src.api.versions._evict_query_router_cache", AsyncMock()),
            patch("src.api.versions.finish_model_publication", AsyncMock()),
            patch("src.api.versions.emit_webhook", AsyncMock()),
        ):
            for model_id in models:
                await publish(model_id)

            async with model_write_lock_exempt(session, "test: stage newer independent saves"):
                for model_id, version in versions.items():
                    newer = {**version.snapshot_json, "semantic_programs": [], "conformed_dimensions": []}
                    session.add(ModelVersion(
                        id=uuid.uuid4(), model_id=model_id, version_number=2,
                        snapshot_json=newer, created_by="publication-test",
                    ))
                await session.commit()

            for first, second in (models, models[::-1]):
                for model_id in models:
                    await undeploy_model(fixture.project_id, model_id, current_user=user)
                await publish(first)
                peer = await session.get(Model, second, populate_existing=True)
                assert peer.deployed_version_id is None
                assert peer.last_published_version_id == versions[second].id
                await publish(second)


@pytest.mark.asyncio
async def test_project_import_inserts_shared_programs_before_composite_measures(
    _migrated_db,
):
    """Lane 12.3: a composite measure references its shared program
    (fk_measures_semantic_program_id). Import must create the program rows before
    the models' measures, or the round trip of any project with a composite
    measure fails at the foreign key."""
    factory, _schema = _migrated_db
    async with factory() as session:
        fixture = await _seed_declarations(session)
        async with model_write_lock_exempt(session, "test: composite measure fixture"):
            session.add(Measure(
                id=uuid.uuid4(), model_id=fixture.model_id, name="Combined",
                display_name="Combined", measure_type="composite",
                semantic_program_id=fixture.recipe_id,
            ))
            await session.flush()
        await session.commit()

        bundle = await export_project(
            fixture.project_id, session, tenant_slug="phase1-source",
            sections={"connections", "conformed_dimensions", "cross_model_recipes"},
        )
        for model_snapshot in bundle["models"]:
            model_snapshot["model"]["slug"] = model_snapshot["model"]["slug"].replace("-", "_")
        bundle["project"]["slug"] = f"phase1_composite_{uuid.uuid4().hex[:10]}"
        result = await import_project(bundle, session, mode="create", actor="phase1-import-test")
        await session.commit()

        target_project_id = uuid.UUID(result["project_id"])
        composite = (
            await session.execute(
                select(Measure)
                .join(Model, Model.id == Measure.model_id)
                .where(Model.project_id == target_project_id, Measure.name == "Combined")
            )
        ).scalar_one()
        program = await session.get(ProjectCrossModelRecipe, composite.semantic_program_id)
        assert program is not None
        assert program.project_id == target_project_id
        assert composite.measure_type == "composite"


@pytest.mark.asyncio
async def test_deleted_composite_history_survives_same_release_project_round_trip(
    _migrated_db,
):
    """A deleted composite is history, not an editable import dependency."""
    factory, _schema = _migrated_db
    async with factory() as session:
        fixture = await _seed_declarations(session)
        composite_id = uuid.uuid4()
        async with model_write_lock_exempt(session, "test: create composite"):
            session.add(Measure(
                id=composite_id, model_id=fixture.model_id, name="Combined",
                display_name="Combined", measure_type="composite",
                semantic_program_id=fixture.recipe_id,
            ))
            await session.commit()

        saved = await snapshot_model(fixture.model_id, session)
        assert any(row["id"] == str(composite_id) for row in saved["measures"])
        assert any(row["id"] == str(fixture.recipe_id) for row in saved["semantic_programs"])
        async with model_write_lock_exempt(session, "test: save then delete composite"):
            session.add(ModelVersion(
                id=uuid.uuid4(), model_id=fixture.model_id, version_number=1,
                snapshot_json=copy.deepcopy(saved), created_by="a5-round-trip",
            ))
            await session.flush()
            await session.delete(await session.get(Measure, composite_id))
            await session.flush()
            await session.delete(await session.get(ProjectCrossModelRecipe, fixture.recipe_id))
            await session.commit()

        bundle = await export_project(
            fixture.project_id, session, tenant_slug="phase1-source",
            sections={"connections", "conformed_dimensions", "cross_model_recipes"},
        )
        home_bundle = next(row for row in bundle["models"] if row["model"]["id"] == str(fixture.model_id))
        assert not home_bundle["semantic_programs"]
        assert not any(row["id"] == str(composite_id) for row in home_bundle["measures"])
        assert any(row["id"] == str(fixture.recipe_id) for row in home_bundle["model_versions"][0]["snapshot_json"]["semantic_programs"])
        assert not any(row["id"] == str(fixture.recipe_id) for row in bundle["cross_model_recipes"])
        for model_snapshot in bundle["models"]:
            model_snapshot["model"]["slug"] = model_snapshot["model"]["slug"].replace("-", "_")
        bundle["project"]["slug"] = f"phase1_history_{uuid.uuid4().hex[:10]}"
        imported = await import_project(bundle, session, mode="create", actor="a5-round-trip")
        await session.commit()

        target_id = uuid.UUID(imported["project_id"])
        target = (
            await session.execute(select(Model).where(
                Model.project_id == target_id, Model.display_name == "Sales",
            ))
        ).scalar_one()
        live_composites = (
            await session.execute(select(Measure).where(
                Measure.model_id == target.id, Measure.measure_type == "composite",
            ))
        ).scalars().all()
        live_recipes = (
            await session.execute(select(ProjectCrossModelRecipe).where(
                ProjectCrossModelRecipe.project_id == target_id,
            ))
        ).scalars().all()
        assert live_composites == []
        assert live_recipes == []
        history = (
            await session.execute(select(ModelVersion).where(
                ModelVersion.model_id == target.id,
                ModelVersion.version_number == 1,
            ))
        ).scalar_one()
        assert history.snapshot_unavailable is not True
        historical = history.snapshot_json
        historical_measure = next(row for row in historical["measures"] if row["name"] == "Combined")
        historical_recipe = next(row for row in historical["semantic_programs"] if row["id"] == historical_measure["semantic_program_id"])
        assert historical_measure["id"] != str(composite_id)
        assert historical_recipe["id"] != str(fixture.recipe_id)
        assert historical_recipe["semantic_program"]["operands"]


@pytest.mark.asyncio
async def test_project_import_pins_remapped_shared_program_before_recipe_stage(
    _migrated_db, tmp_path,
):
    """Bug-13105: project import publishes under its declared tenant authority.

    Project recipes are staged after model loops. The model import path must
    therefore pass each already-remapped pinned declaration to the authentic
    version writer instead of relying on a live recipe row that does not exist
    yet in the destination project.

    The new version must also carry the imported model's persona requirement
    into Git on retry, regardless of whether a custom persona was imported
    (Bug-14651, Bug-17977).
    """
    factory, _schema = _migrated_db
    async with factory() as session:
        fixture = await _seed_declarations(session)
        await acquire_model_definition_lock(
            session, fixture.model_id, model_ids=[fixture.second_model_id],
        )
        for model_id in (fixture.model_id, fixture.second_model_id):
            snapshot = await snapshot_model(model_id, session)
            version = ModelVersion(
                id=uuid.uuid4(),
                model_id=model_id,
                version_number=1,
                snapshot_json=copy.deepcopy(snapshot),
                created_by="phase1-import-test",
            )
            session.add(version)
            await session.flush()
            model = await session.get(Model, model_id)
            assert model is not None
            model.deployed_version_id = version.id
        await session.commit()

        bundle = await export_project(
            fixture.project_id,
            session,
            tenant_slug="phase1-source",
            sections={
                "connections",
                "conformed_dimensions",
                "cross_model_recipes",
            },
        )
        # The fixture intentionally inserts model rows directly, so its slugs
        # use hyphens even though the import contract accepts only BI-safe
        # slugs.  Normalize the exported test payload at that existing boundary
        # rather than weakening the production import validator.
        for model_snapshot in bundle["models"]:
            model_snapshot["model"]["slug"] = model_snapshot["model"][
                "slug"
            ].replace("-", "_")
        bundle["project"]["slug"] = f"phase1_import_{uuid.uuid4().hex[:10]}"
        result = await import_project(
            bundle,
            session,
            mode="create",
            actor="phase1-import-test@example.test",
        )
        await session.commit()

        target_project_id = uuid.UUID(result["project_id"])
        target_models = (
            await session.execute(
                select(Model)
                .where(Model.project_id == target_project_id)
                .order_by(Model.slug)
            )
        ).scalars().all()
        assert len(target_models) == 2

        target_model = next(model for model in target_models if model.display_name == "Sales")
        assert target_model.deployed_version_id is None
        assert target_model.slug in result["models_requiring_deploy"]
        assert "redeploy_required" in result["post_import_actions"]
        authentic = (
            await session.execute(
                select(ModelVersion)
                .where(
                    ModelVersion.model_id == target_model.id,
                    ModelVersion.snapshot_unavailable.is_distinct_from(True),
                )
                .order_by(ModelVersion.version_number.desc())
                .limit(1)
            )
        ).scalar_one()
        assert authentic is not None
        pinned = authentic.snapshot_json["semantic_programs"]
        assert len(pinned) == 1
        declaration = pinned[0]
        assert declaration["id"] != str(fixture.recipe_id)
        assert len(declaration["semantic_program"]["operands"]) == 2
        operands = declaration["semantic_program"]["operands"]
        assert {operand["model_id"] for operand in operands} == {
            str(model.id) for model in target_models
        }
        assert all(
            operand["model_id"] not in {
                str(fixture.model_id),
                str(fixture.second_model_id),
            }
            for operand in operands
        )
        assert all(
            measure_id not in {
                str(fixture.measure_id),
                str(fixture.second_measure_id),
            }
            for operand in operands
            for measure_id in operand["measure_ids"]
        )

        async def _target_tenant_db(_tenant_id):
            async with factory() as deploy_session:
                yield deploy_session

        admin = CurrentUser(
            user_id="phase1-import-test",
            tenant_id=factory.kw["info"]["tenant_id"],
            email="phase1-import-test@example.test",
            role="tenant_admin",
        )
        bare = tmp_path / "import-history.git"
        subprocess.run(["git", "init", "--quiet", "--bare", "-b", "main", str(bare)], check=True)
        remote = GitRemote(url=bare.as_uri())
        project = await session.get(Project, target_project_id)
        assert project is not None
        with (
            patch("src.api.versions.get_tenant_db", _target_tenant_db),
            patch("src.api.versions.git_target", AsyncMock(return_value=(remote, project.slug))),
        ):
            for model in target_models:
                assert model.require_persona is (model.display_name == "Sales")
                latest_version = await session.scalar(
                    select(ModelVersion)
                    .where(ModelVersion.model_id == model.id)
                    .order_by(ModelVersion.version_number.desc())
                    .limit(1)
                )
                assert latest_version is not None
                assert latest_version.version_number == 2
                assert latest_version.snapshot_json["require_persona"] is model.require_persona
                synced = await retry_version_git_sync(
                    target_project_id, model.id, latest_version.id, GitRetryBody(operation="save"), admin,
                )
                assert synced.git_save_status == "success", synced.git_save_error
                entry, = get_log(remote, project.slug, model.slug)
                content = get_file_at(remote, project.slug, model.slug, entry["sha"], "model.yaml")
                assert yaml.safe_load(content)["git_history"]["require_persona"] is model.require_persona

        # Exercise the existing publication route after import.  Its source
        # probing, cache/webhook, and post-deploy work are outside this import
        # boundary, so isolate those hooks while leaving pointer, epoch,
        # snapshot validation, and transaction behavior real.
        with (
            patch("src.api.versions.get_tenant_db", _target_tenant_db),
            patch(
                "src.api.versions._validate_join_population_on_deploy",
                AsyncMock(return_value=[]),
            ),
            patch("src.api.versions._stale_incompatible_artifacts", AsyncMock()),
            patch("src.api.versions.audit", AsyncMock()),
            patch("src.api.versions._enqueue_pending_kpi_reeval", AsyncMock()),
            patch("src.api.versions._evict_query_router_cache", AsyncMock()),
            patch("src.api.versions.emit_webhook", AsyncMock()),
            patch("src.api.versions.trigger_predictive_cold_start", AsyncMock()),
        ):
            deploy_result = await deploy_model(
                target_project_id,
                target_model.id,
                DeployBody(version_id=authentic.id),
                current_user=admin,
                system_db=None,
            )

        await session.refresh(target_model)
        assert target_model.deployed_version_id == authentic.id
        assert deploy_result["deployed_version_id"] == str(authentic.id)

        target_recipe = (
            await session.execute(
                select(ProjectCrossModelRecipe).where(
                    ProjectCrossModelRecipe.project_id == target_project_id,
                    ProjectCrossModelRecipe.name == "Revenue plus units",
                )
            )
        ).scalar_one()
        assert target_recipe.semantic_program == declaration["semantic_program"]

        # The same production import preflight must reject a relationship that
        # parses correctly but points operand A at operand B's measure.  This is
        # the scoped-reference boundary, not a UUID-shape check; the destination
        # project must not be created after the rejection.
        malformed_bundle = copy.deepcopy(bundle)
        malformed_slug = f"phase1_invalid_{uuid.uuid4().hex[:10]}"
        malformed_bundle["project"]["slug"] = malformed_slug
        malformed_model_snapshot = next(
            model_snapshot
            for model_snapshot in malformed_bundle["models"]
            if model_snapshot["model"]["display_name"] == "Sales"
        )
        malformed_program = malformed_model_snapshot["semantic_programs"][0][
            "semantic_program"
        ]
        malformed_program["operands"][1]["measure_ids"] = [str(fixture.measure_id)]
        malformed_program["combine"]["args"][1]["ref"]["measure_id"] = str(fixture.measure_id)
        original = copy.deepcopy(malformed_bundle)
        with pytest.raises(ProjectImportError, match=r"operands\[1\].measure_ids") as preview:
            await plan_project_import(malformed_bundle, session, mode="create")
        with pytest.raises(ProjectImportError) as imported:
            await import_project(malformed_bundle, session, mode="create", actor="phase1-import-test")
        assert str(preview.value) == str(imported.value)
        assert malformed_bundle == original
        await session.rollback()
        assert (
            await session.execute(
                select(Project).where(Project.slug == malformed_slug)
            )
        ).scalar_one_or_none() is None

        malformed_shape_bundle = copy.deepcopy(bundle)
        malformed_shape_slug = f"phase1_invalid_shape_{uuid.uuid4().hex[:10]}"
        malformed_shape_bundle["project"]["slug"] = malformed_shape_slug
        malformed_shape_model = next(
            model_snapshot
            for model_snapshot in malformed_shape_bundle["models"]
            if model_snapshot["model"]["display_name"] == "Sales"
        )
        malformed_shape_model["semantic_programs"][0].pop("semantic_program")
        with pytest.raises(
            ProjectImportError,
            match="requires semantic_program",
        ):
            await import_project(
                malformed_shape_bundle,
                session,
                mode="create",
                actor="phase1-import-test",
            )
        await session.rollback()
        assert (
            await session.execute(
                select(Project).where(Project.slug == malformed_shape_slug)
            )
        ).scalar_one_or_none() is None


@pytest.mark.asyncio
async def test_f005_opposite_model_conformed_writers_share_one_sorted_lock_set(
    _migrated_db,
):
    """F005 / TP-T2P1-05: opposite model routes cannot form an ABBA cycle.

    Each transaction invokes the production conformed-dimension mutation route.
    A narrow test wrapper pauses the real advisory-lock helper after route
    participant discovery so both routes reach the same lock boundary together;
    the wrapper delegates to the unchanged PostgreSQL helper.  The old
    current-model-first sequence could hold A while waiting for B and hold B
    while waiting for A; this guard must complete both route writes within the
    bounded wait.
    """
    factory, _schema = _migrated_db
    async with factory() as setup:
        fixture = await _seed_declarations(setup)

    barrier = asyncio.Barrier(2)
    route_session: contextvars.ContextVar[AsyncSession | None] = contextvars.ContextVar(
        "phase1_route_session", default=None
    )

    def _route_db(_tenant_id: object):
        async def _session_generator():
            session = route_session.get()
            assert session is not None
            yield session

        return _session_generator()

    async def _coordinated_lock(
        session: AsyncSession,
        model_id: uuid.UUID,
        *,
        model_ids: set[uuid.UUID] | None = None,
    ) -> None:
        assert model_ids == {fixture.model_id, fixture.second_model_id}, (
            "F005 regression: the route must supply the complete current "
            "identity participant set before its first lock acquisition"
        )
        await barrier.wait()
        await acquire_model_definition_lock(
            session, model_id, model_ids=model_ids
        )

    async def _write_from_model(model_id: uuid.UUID, label: str) -> None:
        async with factory() as session:
            token = route_session.set(session)
            try:
                response = await update_conformed_dimension(
                    project_id=fixture.project_id,
                    model_id=model_id,
                    conformed_dimension_id=fixture.conformed_id,
                    body=ConformedDimensionUpdate(display_name=label),
                    current_user=SimpleNamespace(tenant_id="phase1-test"),
                )
                assert response.display_name == label
            finally:
                route_session.reset(token)

    with (
        patch(
            "src.api.conformed_dimensions.get_tenant_db",
            side_effect=_route_db,
        ),
        patch(
            "src.api.conformed_dimensions.acquire_model_definition_lock",
            side_effect=_coordinated_lock,
        ),
    ):
        await asyncio.wait_for(
            asyncio.gather(
                _write_from_model(fixture.model_id, "Sales writer"),
                _write_from_model(fixture.second_model_id, "Units writer"),
            ),
            timeout=8,
        )

    async with factory() as verify:
        identity = await verify.get(ConformedDimension, fixture.conformed_id)
        assert identity.display_name in {"Sales writer", "Units writer"}


@pytest.mark.asyncio
async def test_first_writers_cannot_attach_incompatible_keys_to_an_empty_shared_dimension(_migrated_db):
    """Bug-13709: concurrent first bindings must not bypass the peer type check."""
    factory, _schema = _migrated_db
    async with factory() as db:
        fixture = await _seed_declarations(db)
        async with model_write_lock_exempt(db, "test: empty declaration and different key types"):
            identity = ConformedDimension(
                project_id=fixture.project_id, owner_model_id=fixture.model_id, name="Unmapped customer",
            )
            db.add(identity)
            other_key = await db.get(ModelColumn, fixture.second_column_id)
            other_key.data_type = "text"
            await db.commit()
            identity_id = identity.id

    barrier = asyncio.Barrier(2)
    current_session = contextvars.ContextVar("shared_dimension_session")

    async def provider(_tenant):
        yield current_session.get()

    async def concurrent_lock(db, model_id, *, model_ids):
        if len(model_ids) == 1:
            await barrier.wait()
        await acquire_model_definition_lock(db, model_id, model_ids=model_ids)

    async def attach(model_id, group_id, dimension_id):
        async with factory() as db:
            token = current_session.set(db)
            try:
                try:
                    await add_conformed_dimension_binding(
                        fixture.project_id, model_id, identity_id,
                        FactGroupDimensionBindingCreate(fact_group_id=group_id, dimension_id=dimension_id),
                        SimpleNamespace(tenant_id="phase1-test"),
                    )
                except HTTPException as exc:
                    return exc.status_code
                return 200
            finally:
                current_session.reset(token)

    with (
        patch("src.api.conformed_dimensions.get_tenant_db", provider),
        patch("src.api.conformed_dimensions.acquire_model_definition_lock", concurrent_lock),
    ):
        statuses = await asyncio.wait_for(asyncio.gather(
            attach(fixture.model_id, fixture.fact_group_id, fixture.dimension_id),
            attach(fixture.second_model_id, fixture.second_fact_group_id, fixture.second_dimension_id),
        ), timeout=8)
        assert sorted(statuses) == [200, 409]
        loser = (
            (fixture.model_id, fixture.fact_group_id, fixture.dimension_id) if statuses[0] == 409
            else (fixture.second_model_id, fixture.second_fact_group_id, fixture.second_dimension_id)
        )
        assert await attach(*loser) == 422
    async with factory() as db:
        bindings = (await db.execute(select(FactGroupDimensionBinding.id).where(
            FactGroupDimensionBinding.conformed_dimension_id == identity_id,
        ))).scalars().all()
        assert len(bindings) == 1


@pytest.mark.asyncio
async def test_conformed_patch_preserves_binding_id_and_published_reference(
    _migrated_db,
):
    """Bug-13709: replacement keeps the binding identity and restore checks group and key compatibility."""
    factory, _schema = _migrated_db
    async with factory() as session:
        fixture = await _seed_declarations(session)
        body = ConformedDimensionUpdate(
            display_name="Customer identity revised",
            bindings=[
                FactGroupDimensionBindingCreate(
                    fact_group_id=fixture.fact_group_id,
                    dimension_id=fixture.dimension_id,
                )
            ],
        )

        async def _tenant_db(_tenant_id: str):
            yield session

        with patch(
            "src.api.conformed_dimensions.get_tenant_db",
            new=_tenant_db,
        ):
            response = await update_conformed_dimension(
                project_id=fixture.project_id,
                model_id=fixture.model_id,
                conformed_dimension_id=fixture.conformed_id,
                body=body,
                current_user=SimpleNamespace(tenant_id="phase1-test"),
            )

        assert response.display_name == "Customer identity revised"
        binding = await session.get(
            FactGroupDimensionBinding, fixture.first_binding_id
        )
        assert binding is not None
        assert binding.id == fixture.first_binding_id
        assert binding.conformed_dimension_id == fixture.conformed_id
        assert binding.dimension_id == fixture.dimension_id
        rows = (
            await session.execute(
                select(FactGroupDimensionBinding.id).where(
                    FactGroupDimensionBinding.model_id == fixture.model_id,
                    FactGroupDimensionBinding.conformed_dimension_id
                    == fixture.conformed_id,
                )
            )
        ).scalars().all()
        assert rows == [fixture.first_binding_id]

        snapshot = await snapshot_model(fixture.model_id, session)
        assert snapshot["semantic_programs"][0]["semantic_program"]["operands"][0][
            "dimension_bindings"
        ][0]["binding_id"] == str(fixture.first_binding_id)

        from shared.model_snapshot.preflight import snapshot_conformed_dimension_problems
        from shared.model_snapshot.rehydrator import SnapshotSchemaError, _insert_conformed_dimension_bindings

        invalid_group = copy.deepcopy(snapshot)
        invalid_group["fact_groups"][0]["table_bindings"] = []
        assert any(
            "key table is not in its fact group" in problem
            for problem in snapshot_conformed_dimension_problems(invalid_group)
        )
        for column in snapshot["columns"]:
            if column["id"] == str(fixture.column_id):
                column["data_type"] = "text"
        with pytest.raises(SnapshotSchemaError, match="incompatible key types"):
            await _insert_conformed_dimension_bindings(fixture.model_id, snapshot, session)



@pytest.mark.asyncio
async def test_candidate_evidence_spreads_samples_and_uses_declared_keys_first(_migrated_db, monkeypatch):
    """Bug-14690 / Bug-14183: a small subset and an earlier name cannot hide the best match.

    Bug-17255: the key's own brackets are part of its name; the neighbouring
    "Full Key" column holds other values.
    """
    from shared.config.settings import get_settings
    from src.api import conformed_dimensions as api

    monkeypatch.setattr(get_settings(), "CONFORMED_CANDIDATE_SAMPLE_LIMIT", 4)
    monkeypatch.setattr(get_settings(), "CONFORMED_CANDIDATE_MEASURED_LIMIT", 2)
    factory, _schema = _migrated_db
    async with factory() as session:
        fixture = await _seed_declarations(session)
        tiny_id, decoy_id, full_id = (uuid.UUID(int=value) for value in (1, 2, 3))
        async with model_write_lock_exempt(session, "test: physical keys for overlap evidence"):
            reference_key = await session.get(ModelColumn, fixture.second_column_id)
            reference_key.data_type = "integer"
            original = await session.get(ModelColumn, fixture.column_id)
            original.is_primary_key = False
            for dimension_id, name, physical, primary in (
                (tiny_id, "Alpha low values", "tiny_key", False),
                (decoy_id, "Beta decoy", "decoy_key", False),
                (full_id, "Zulu customer ID", "[Full Key]", True),
            ):
                col = ModelColumn(
                    model_table_id=fixture.table_id, column_name=physical,
                    data_type="integer", is_primary_key=primary,
                )
                session.add(col)
                await session.flush()
                session.add(Dimension(
                    id=dimension_id, model_id=fixture.model_id, name=name, source_column_id=col.id,
                ))
            await session.commit()
        await session.execute(text(
            "CREATE TEMP TABLE candidate_reference AS "
            "SELECT n AS customer_id FROM generate_series(1, 100) AS n"
        ))
        await session.execute(text(
            "CREATE TEMP TABLE candidate_source AS "
            'SELECT n AS "[Full Key]", n + 200 AS "Full Key", ((n - 1) % 3) + 1 AS tiny_key, n + 100 AS decoy_key '
            "FROM generate_series(1, 100) AS n"
        ))

        async def provider(_tenant):
            yield session

        async def source_context(_session, table_id, *, expected_project_id):
            assert expected_project_id == fixture.project_id
            relation = "candidate_reference" if table_id == fixture.second_table_id else "candidate_source"
            return "postgresql", None, f"pg_temp.{relation}", None

        reference_samples = []

        async def introspect(model_id, sql, bearer, *, source_id):
            assert bearer == "modeler-token"
            assert (model_id, source_id) in {
                (str(fixture.model_id), str(fixture.source_id)),
                (str(fixture.second_model_id), str((await session.get(ModelTable, fixture.second_table_id)).source_id)),
            }
            rows = [dict(row) for row in (await session.execute(text(sql))).mappings()]
            if model_id == str(fixture.second_model_id) and rows and "v" in rows[0]:
                reference_samples.extend(row["v"] for row in rows)
            return rows, []

        with (
            patch.object(api, "get_tenant_db", provider),
            patch.object(api, "_resolve_table_context", source_context),
            patch.object(api, "_introspect_via_router", introspect),
            patch.object(api, "_extract_bearer", return_value="modeler-token"),
        ):
            evidence = await api.conformed_dimension_candidates(
                None, fixture.project_id, fixture.model_id, fixture.conformed_id,
                SimpleNamespace(tenant_id="phase1-test"),
            )

        assert evidence.candidates[0].dimension_id == full_id
        by_id = {candidate.dimension_id: candidate for candidate in evidence.candidates}
        assert by_id[full_id].overlap == 1
        assert by_id[tiny_id].overlap == pytest.approx(4 / 7)
        assert by_id[decoy_id].overlap is None
        assert len(reference_samples) == 4 and min(reference_samples) == 1 and max(reference_samples) > 70


@pytest.mark.asyncio
async def test_two_bindings_in_one_model_complete_authoring_lifecycle(_migrated_db):
    """Bug-10414 / Bug-13709: a shared identity binds one compatible key per group."""
    factory, _schema = _migrated_db
    async with factory() as session:
        fixture = await _seed_declarations(session)
        other_group_id = uuid.uuid4()
        other_table_id, key_id, text_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
        other_dim, alternate_dim, text_dim = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
        async with model_write_lock_exempt(session, "test: second fact group and its keys"):
            session.add_all([
                ModelTable(
                    id=other_table_id, model_id=fixture.model_id, source_id=fixture.source_id,
                    table_type="fact", physical_name="stock_fact", alias="stock_fact", display_name="Stock",
                ),
                FactGroup(
                    id=other_group_id, model_id=fixture.model_id, name="Stock", slug="stock",
                ),
            ])
            await session.flush()
            session.add_all([
                FactGroupTableBinding(fact_group_id=other_group_id, model_table_id=other_table_id),
                ModelColumn(id=key_id, model_table_id=other_table_id, column_name="customer_id", data_type="integer"),
                ModelColumn(id=text_id, model_table_id=other_table_id, column_name="account", data_type="text"),
            ])
            await session.flush()
            session.add_all([
                Dimension(id=other_dim, model_id=fixture.model_id, name="Stock Customer", source_column_id=key_id),
                Dimension(id=alternate_dim, model_id=fixture.model_id, name="Stock Buyer", source_column_id=key_id),
                Dimension(id=text_dim, model_id=fixture.model_id, name="Stock Account", source_column_id=text_id),
            ])
            await session.commit()

        async def _tenant_db(_tenant_id: str):
            yield session

        user = SimpleNamespace(tenant_id="phase1-test")
        with patch("src.api.conformed_dimensions.get_tenant_db", new=_tenant_db):
            options = await conformed_binding_options(fixture.project_id, fixture.model_id, user)
            assert set(options[fixture.fact_group_id]) == {fixture.dimension_id, fixture.alternate_dimension_id}
            assert set(options[other_group_id]) == {other_dim, alternate_dim, text_dim}
            for candidate, message in (
                (fixture.dimension_id, "in this fact group"),
                (text_dim, "compatible key types"),
            ):
                with pytest.raises(HTTPException, match=message) as refused:
                    await add_conformed_dimension_binding(
                        fixture.project_id, fixture.model_id, fixture.conformed_id,
                        FactGroupDimensionBindingCreate(fact_group_id=other_group_id, dimension_id=candidate),
                        user,
                    )
                assert refused.value.status_code == 422
                await session.rollback()

            created = await create_conformed_dimension(
                project_id=fixture.project_id, model_id=fixture.model_id,
                body=ConformedDimensionCreate(
                    name="Two bindings", display_name="Two bindings",
                    bindings=[
                        FactGroupDimensionBindingCreate(
                            fact_group_id=fixture.fact_group_id,
                            dimension_id=fixture.dimension_id,
                        ),
                        FactGroupDimensionBindingCreate(
                            fact_group_id=other_group_id,
                            dimension_id=other_dim,
                        ),
                    ],
                ),
                current_user=user,
            )
            identity_id = created.id
            assert len(created.bindings) == 2
            with pytest.raises(HTTPException) as foreign:
                await _identity_or_404(
                    session, project_id=fixture.foreign_project_id,
                    conformed_dimension_id=identity_id,
                    model_id=fixture.model_id,
                )
            assert foreign.value.status_code == 404
            with pytest.raises(HTTPException) as unbound:
                await _identity_or_404(
                    session, project_id=fixture.project_id,
                    conformed_dimension_id=identity_id,
                    model_id=fixture.second_model_id,
                )
            assert unbound.value.status_code == 404
            listed = await list_conformed_dimensions(
                project_id=fixture.project_id, model_id=fixture.model_id,
                include_project=False, current_user=user,
            )
            assert any(item.id == identity_id for item in listed)
            fetched = await get_conformed_dimension(
                project_id=fixture.project_id, model_id=fixture.model_id,
                conformed_dimension_id=identity_id, current_user=user,
            )
            assert len(fetched.bindings) == 2
            patched = await update_conformed_dimension(
                project_id=fixture.project_id, model_id=fixture.model_id,
                conformed_dimension_id=identity_id,
                body=ConformedDimensionUpdate(display_name="Revised"),
                current_user=user,
            )
            assert patched.display_name == "Revised"
            second = next(b for b in patched.bindings if b.fact_group_id == other_group_id)
            with pytest.raises(HTTPException, match="compatible key types") as refused:
                await update_conformed_dimension_binding(
                    fixture.project_id, fixture.model_id, identity_id, second.id,
                    FactGroupDimensionBindingUpdate(dimension_id=text_dim), user,
                )
            assert refused.value.status_code == 422
            await session.rollback()
            updated = await update_conformed_dimension_binding(
                project_id=fixture.project_id, model_id=fixture.model_id,
                conformed_dimension_id=identity_id, binding_id=second.id,
                body=FactGroupDimensionBindingUpdate(dimension_id=alternate_dim),
                current_user=user,
            )
            assert next(b for b in updated.bindings if b.id == second.id).dimension_id == alternate_dim
            await delete_conformed_dimension_binding(
                project_id=fixture.project_id, model_id=fixture.model_id,
                conformed_dimension_id=identity_id, binding_id=second.id,
                current_user=user,
            )
            assert await session.get(ConformedDimension, identity_id) is not None
            await delete_conformed_dimension(
                project_id=fixture.project_id, model_id=fixture.model_id,
                conformed_dimension_id=identity_id, current_user=user,
            )
            assert await session.get(ConformedDimension, identity_id) is None


@pytest.mark.asyncio
async def test_save_refuses_stale_program_before_model_version_insert(_migrated_db):
    """F003 / TP-T2P1-03: Save fails closed before ModelVersion creation."""
    factory, _schema = _migrated_db
    async with factory() as session:
        fixture = await _seed_declarations(session)
        recipe = await session.get(ProjectCrossModelRecipe, fixture.recipe_id)
        assert recipe is not None
        stale_program = copy.deepcopy(recipe.semantic_program)
        stale_program["operands"][0]["measure_ids"] = [str(uuid.uuid4())]
        recipe.semantic_program = stale_program
        await session.commit()

        async def _tenant_db(_tenant_id: str):
            yield session

        async def _snapshot(_tenant_id: str, model_id: uuid.UUID):
            return await snapshot_model(model_id, session)

        user = CurrentUser(
            user_id="phase1-test",
            tenant_id="phase1-test",
            email="admin@phase1.test",
            role="tenant_admin",
        )
        with (
            patch("src.api.versions.get_tenant_db", new=_tenant_db),
            patch("src.api.versions._consistent_snapshot", new=_snapshot),
        ):
            with pytest.raises(HTTPException) as exc:
                await create_version(
                    project_id=fixture.project_id,
                    model_id=fixture.model_id,
                    body=CreateVersionBody(summary="stale should refuse"),
                    current_user=user,
                )
        assert exc.value.status_code == 409
        assert "cannot be published" in str(exc.value.detail)
        await session.rollback()
        version_ids = (
            await session.execute(
                select(ModelVersion.id).where(
                    ModelVersion.model_id == fixture.model_id
                )
            )
        ).scalars().all()
        assert version_ids == []


@pytest.mark.asyncio
async def test_malformed_shared_calculation_is_reported_only_to_its_models(_migrated_db):
    """Bug-13745: a malformed shared calculation blocks only the models it
    computes from, and Pending Changes reports it with Save's own refusal
    instead of failing."""
    from fastapi import Response

    from src.api.versions import pending_changes

    factory, _schema = _migrated_db
    async with factory() as session:
        fixture = await _seed_declarations(session)
        recipe = await session.get(ProjectCrossModelRecipe, fixture.recipe_id)
        broken = copy.deepcopy(recipe.semantic_program)
        broken["operands"][0]["name"] = ""
        recipe.semantic_program = broken
        unrelated_id = uuid.uuid4()
        async with model_write_lock_exempt(session, "test: a model outside the calculation"):
            session.add(Model(
                id=unrelated_id, project_id=fixture.project_id,
                slug=f"other-{unrelated_id.hex[:8]}", display_name="Other", seed=unrelated_id.hex,
            ))
            await session.commit()

        with pytest.raises(SnapshotReferenceError, match="definition is not valid"):
            await snapshot_model(fixture.model_id, session)
        assert (await snapshot_model(unrelated_id, session))["semantic_programs"] == []

        async def _tenant_db(_tenant_id: str):
            yield session

        async def _snapshot(_tenant_id: str, model_id: uuid.UUID):
            return await snapshot_model(model_id, session)

        user = CurrentUser(
            user_id="phase1-test", tenant_id="phase1-test",
            email="admin@phase1.test", role="tenant_admin",
        )
        with (
            patch("src.api.versions.get_tenant_db", new=_tenant_db),
            patch("src.api.versions._consistent_snapshot", new=_snapshot),
        ):
            pending = await pending_changes(
                project_id=fixture.project_id, model_id=fixture.model_id,
                http_response=Response(), current_user=user,
            )
        assert pending.unsaved.diff is None
        assert "cannot be published" in pending.unsaved.draft_error

        async with model_write_lock_exempt(session, "test: malformed shared calculation payload"):
            recipe.semantic_program = {**broken, "operands": None}
            await session.flush()
        assert (await snapshot_model(unrelated_id, session))["semantic_programs"] == []


@pytest.mark.asyncio
async def test_table_and_source_delete_refuse_declaration_dependencies(_migrated_db):
    """F004 / TP-T2P1-04: declaration dependencies fail before cleanup/FK errors."""
    factory, _schema = _migrated_db
    async with factory() as session:
        fixture = await _seed_declarations(session)
        user = SimpleNamespace(tenant_id="phase1-test", email="modeller@example.test")

        async def _tenant_db(_tenant_id: str):
            yield session

        with patch("src.api.tables.get_tenant_db", new=_tenant_db):
            with pytest.raises(HTTPException) as table_exc:
                await delete_table(
                    project_id=fixture.project_id,
                    model_id=fixture.model_id,
                    source_id=fixture.source_id,
                    table_id=fixture.table_id,
                    current_user=user,
                )
        assert table_exc.value.status_code == 409
        assert "FactGroup" in str(table_exc.value.detail)
        assert "ConformedDimension" in str(table_exc.value.detail)
        await session.rollback()
        assert await session.get(ModelTable, fixture.table_id) is not None

        with patch("src.api.sources.get_tenant_db", new=_tenant_db):
            with pytest.raises(HTTPException) as source_exc:
                await delete_source(
                    project_id=fixture.project_id,
                    model_id=fixture.model_id,
                    source_id=fixture.source_id,
                    current_user=user,
                )
        assert source_exc.value.status_code == 409
        assert "FactGroup" in str(source_exc.value.detail)
        await session.rollback()
        assert await session.get(DataSource, fixture.source_id) is not None

        free_table_id = uuid.uuid4()
        session.add(
            ModelTable(
                id=free_table_id,
                model_id=fixture.model_id,
                source_id=fixture.source_id,
                table_type="dim_detail",
                physical_name="unreferenced_dimension",
                alias="unreferenced_dimension",
                display_name="Unreferenced dimension",
            )
        )
        await session.commit()

        with patch("src.api.tables.get_tenant_db", new=_tenant_db):
            await delete_table(
                project_id=fixture.project_id,
                model_id=fixture.model_id,
                source_id=fixture.source_id,
                table_id=free_table_id,
                current_user=user,
            )
        assert await session.get(ModelTable, free_table_id) is None


@pytest.mark.asyncio
async def test_typed_program_references_block_destructive_and_identity_writes(
    _migrated_db,
):
    """F003 / TP-T2P1-03: every referenced declaration write fails atomically."""
    factory, _schema = _migrated_db
    async with factory() as session:
        fixture = await _seed_declarations(session)

        async def _tenant_db(_tenant_id: str):
            yield session

        route_patches = (
            patch("src.api.fact_groups.get_tenant_db", new=_tenant_db),
            patch("src.api.conformed_dimensions.get_tenant_db", new=_tenant_db),
            patch("src.api.measures.get_tenant_db", new=_tenant_db),
        )
        user = SimpleNamespace(tenant_id="phase1-test")
        with route_patches[0], route_patches[1], route_patches[2]:
            with pytest.raises(HTTPException) as fact_group_delete:
                await delete_fact_group(
                    project_id=fixture.project_id,
                    model_id=fixture.model_id,
                    group_id=fixture.fact_group_id,
                    current_user=user,
                )
            assert fact_group_delete.value.status_code == 409
            await session.rollback()
            group = await session.get(FactGroup, fixture.fact_group_id)
            measure = await session.get(Measure, fixture.measure_id)
            assert group is not None
            assert measure is not None and measure.source_column_id == fixture.column_id

            with pytest.raises(HTTPException) as fact_group_reassign:
                await update_fact_group(
                    project_id=fixture.project_id,
                    model_id=fixture.model_id,
                    group_id=fixture.fact_group_id,
                    body=FactGroupUpdate(table_bindings=[]),
                    current_user=user,
                )
            assert fact_group_reassign.value.status_code == 409
            await session.rollback()
            binding = (
                await session.execute(
                    select(FactGroupTableBinding).where(
                        FactGroupTableBinding.fact_group_id
                        == fixture.fact_group_id,
                        FactGroupTableBinding.model_table_id == fixture.table_id,
                    )
                )
            ).scalar_one_or_none()
            assert binding is not None and binding.model_table_id == fixture.table_id

            with pytest.raises(HTTPException) as binding_grain:
                await update_conformed_dimension_binding(
                    project_id=fixture.project_id,
                    model_id=fixture.model_id,
                    conformed_dimension_id=fixture.conformed_id,
                    binding_id=fixture.first_binding_id,
                    body=FactGroupDimensionBindingUpdate(
                        dimension_id=fixture.alternate_dimension_id
                    ),
                    current_user=user,
                )
            assert binding_grain.value.status_code == 409
            await session.rollback()
            binding = await session.get(
                FactGroupDimensionBinding, fixture.first_binding_id
            )
            assert binding is not None and binding.dimension_id == fixture.dimension_id

            with pytest.raises(HTTPException) as binding_delete:
                await delete_conformed_dimension_binding(
                    project_id=fixture.project_id,
                    model_id=fixture.model_id,
                    conformed_dimension_id=fixture.conformed_id,
                    binding_id=fixture.first_binding_id,
                    current_user=user,
                )
            assert binding_delete.value.status_code == 409
            await session.rollback()
            assert (
                await session.get(
                    FactGroupDimensionBinding, fixture.first_binding_id
                )
            ) is not None

            with pytest.raises(HTTPException) as identity_delete:
                await delete_conformed_dimension(
                    project_id=fixture.project_id,
                    model_id=fixture.model_id,
                    conformed_dimension_id=fixture.conformed_id,
                    current_user=user,
                )
            assert identity_delete.value.status_code == 409
            await session.rollback()
            assert await session.get(ConformedDimension, fixture.conformed_id) is not None

            with pytest.raises(HTTPException) as measure_delete:
                await delete_measure(
                    project_id=fixture.project_id,
                    model_id=fixture.model_id,
                    measure_id=fixture.measure_id,
                    request=None,
                    current_user=user,
                )
            assert measure_delete.value.status_code == 409
            await session.rollback()
            measure = await session.get(Measure, fixture.measure_id)
            assert measure is not None and measure.source_column_id == fixture.column_id


@pytest.mark.asyncio
async def test_a_lookup_table_joins_a_referenced_fact_group_and_a_fact_table_does_not(
    _migrated_db,
):
    """Bug-11039. While a shared calculation refers to a fact group, a table
    that is not a fact table (a lookup, a calendar) can still be added to it:
    the group's fact rows and the calculation's operands are unchanged. A
    second fact table is still refused. A lookup table that no calculation is
    built from leaves the group again without a warning: nothing depends on it."""
    factory, _schema = _migrated_db
    async with factory() as session:
        fixture = await _seed_declarations(session)
        lookup_id, second_fact_id = uuid.uuid4(), uuid.uuid4()
        session.add_all([
            ModelTable(
                id=lookup_id, model_id=fixture.model_id, source_id=fixture.source_id,
                table_type="dim_detail", physical_name="fiscal_calendar",
                alias="fiscal_calendar", display_name="Fiscal calendar",
            ),
            ModelTable(
                id=second_fact_id, model_id=fixture.model_id, source_id=fixture.source_id,
                table_type="fact", physical_name="returns_fact",
                alias="returns_fact", display_name="Returns fact",
            ),
        ])
        await session.commit()

        async def _tenant_db(_tenant_id: str):
            yield session

        async def _bound() -> set:
            return set((await session.execute(
                select(FactGroupTableBinding.model_table_id).where(
                    FactGroupTableBinding.fact_group_id == fixture.fact_group_id
                )
            )).scalars().all())

        def _bindings(*table_ids):
            return FactGroupUpdate(table_bindings=[
                FactGroupTableBindingCreate(model_table_id=t) for t in table_ids
            ])

        user = SimpleNamespace(tenant_id="phase1-test")
        with patch("src.api.fact_groups.get_tenant_db", new=_tenant_db):
            await update_fact_group(
                project_id=fixture.project_id, model_id=fixture.model_id,
                group_id=fixture.fact_group_id,
                body=_bindings(fixture.table_id, lookup_id), current_user=user,
            )
            assert await _bound() == {fixture.table_id, lookup_id}

            with pytest.raises(HTTPException) as second_fact:
                await update_fact_group(
                    project_id=fixture.project_id, model_id=fixture.model_id,
                    group_id=fixture.fact_group_id,
                    body=_bindings(fixture.table_id, lookup_id, second_fact_id),
                    current_user=user,
                )
            assert second_fact.value.status_code == 409
            assert "shared calculation still references" in str(second_fact.value.detail)
            await session.rollback()

            await update_fact_group(
                project_id=fixture.project_id, model_id=fixture.model_id,
                group_id=fixture.fact_group_id,
                body=_bindings(fixture.table_id), current_user=user,
            )
            assert await _bound() == {fixture.table_id}


@pytest.mark.asyncio
async def test_remapping_an_operand_revalidates_calculations_in_other_models(_migrated_db):
    from src.api._composite_measures import composite_program_view

    factory, _schema = _migrated_db
    async with factory() as session:
        fixture = await _seed_declarations(session)
        alternate_fact_id = uuid.uuid4()
        alternate_group_id = uuid.uuid4()
        async with model_write_lock_exempt(session, "test: add a second fact group"):
            session.add(ModelTable(
                id=alternate_fact_id, model_id=fixture.model_id, source_id=fixture.source_id,
                table_type="fact", physical_name="returns", alias="returns", display_name="Returns",
            ))
            session.add(FactGroup(
                id=alternate_group_id, model_id=fixture.model_id, name="Returns", slug="returns",
            ))
            await session.flush()
            session.add(ModelColumn(
                model_table_id=alternate_fact_id, column_name="amount", data_type="numeric",
            ))
            session.add(FactGroupTableBinding(
                fact_group_id=alternate_group_id, model_table_id=alternate_fact_id,
            ))
            await session.commit()

        async def _tenant_db(_tenant_id):
            yield session

        async def _alerts():
            return {
                alert.related_object_id for alert in await list_open_alerts(session, model_id=fixture.second_model_id)
                if alert.category == CATEGORY_INVALID_SHARED_CALCULATION
            }

        user = SimpleNamespace(tenant_id="phase1-test")
        recipe = await session.get(ProjectCrossModelRecipe, fixture.recipe_id)
        program = composite_program_view(recipe.semantic_program)
        source = await session.get(Measure, fixture.measure_id)
        original_column = (await session.get(ModelColumn, source.source_column_id)).column_name
        with patch("src.api.measures.get_tenant_db", new=_tenant_db):
            composite = await create_measure(
                fixture.project_id, fixture.second_model_id,
                MeasureCreate(name="Combined", measure_type="composite", composite_program=program),
                current_user=user,
            )

            async def remap(table_id, column_name):
                return await update_measure(
                    fixture.project_id, fixture.model_id, fixture.measure_id,
                    MeasureUpdate(source_table_id=table_id, source_column_name=column_name),
                    current_user=user,
                )

            changed = await remap(alternate_fact_id, "amount")
            assert not changed.is_invalid
            row = await session.get(Measure, composite.id, populate_existing=True)
            assert row.is_invalid and "no longer in its fact group" in row.invalid_reason
            assert await _alerts() == {composite.id, fixture.recipe_id}
            assert not (await session.get(Measure, fixture.second_measure_id)).is_invalid

            await remap(fixture.table_id, original_column)
            await session.refresh(row)
            assert (row.is_invalid, row.invalid_reason) == (False, None)
            assert await _alerts() == set()


@pytest.mark.asyncio
async def test_composite_definition_tracks_physical_operand_drift(_migrated_db):
    from shared.semantic.model_validator import revalidate_model
    from src.api._composite_measures import composite_program_view

    factory, _schema = _migrated_db
    async with factory() as session:
        fixture = await _seed_declarations(session)
        recipe = await session.get(ProjectCrossModelRecipe, fixture.recipe_id)
        program = composite_program_view(recipe.semantic_program)

        async def tenant_db(_tenant_id):
            yield session

        with patch("src.api.measures.get_tenant_db", new=tenant_db):
            composite = await create_measure(
                fixture.project_id, fixture.second_model_id,
                MeasureCreate(name="Combined", measure_type="composite", composite_program=program),
                current_user=SimpleNamespace(tenant_id="phase1-test"),
            )
        source = await session.get(Measure, fixture.measure_id)
        column_id = source.source_column_id
        for removed in (True, False):
            await acquire_model_definition_lock(session, fixture.model_id)
            column = await session.get(ModelColumn, column_id)
            column.drift_removed = removed
            await session.commit()

            await acquire_model_definition_lock(session, fixture.second_model_id)
            await revalidate_model(fixture.second_model_id, session)
            await session.commit()
            dependent = await session.get(Measure, composite.id, populate_existing=True)
            assert dependent.is_invalid is removed
            if removed:
                assert dependent.invalid_reason
                with pytest.raises(SnapshotReferenceError, match="composite measure 'Combined' is invalid"):
                    await snapshot_model(fixture.second_model_id, session)
            else:
                assert dependent.invalid_reason is None
                snapshot = await snapshot_model(fixture.second_model_id, session)
                assert any(row["name"] == "Combined" for row in snapshot["measures"])


async def _add_downstream_measure_home(session, fixture):
    """A third same-project home reached only through a derived measure."""
    model_id, source_id = uuid.uuid4(), uuid.uuid4()
    source = await session.get(DataSource, fixture.source_id)
    session.add(Model(
        id=model_id, project_id=fixture.project_id, slug=f"totals-{model_id.hex[:8]}",
        display_name="Totals", seed=model_id.hex,
    ))
    await session.flush()
    session.add(DataSource(
        id=source_id, model_id=model_id, project_connection_id=source.project_connection_id,
        source_type="postgresql", display_name="Totals source", config={},
    ))
    await session.flush()
    session.add(ModelTable(
        model_id=model_id, source_id=source_id, table_type="fact",
        physical_name="totals", alias="totals", display_name="Totals",
    ))
    return model_id


@pytest.mark.asyncio
async def test_editing_a_base_revalidates_composites_that_use_its_variant(_migrated_db):
    from src.api._composite_measures import composite_program_view

    factory, _schema = _migrated_db
    async with factory() as session:
        fixture = await _seed_declarations(session)
        date_id = uuid.uuid4()
        alternate_fact_id = uuid.uuid4()
        alternate_group_id = uuid.uuid4()
        async with model_write_lock_exempt(session, "test: add a date dimension and an alternate source"):
            downstream_home = await _add_downstream_measure_home(session, fixture)
            session.add(ModelTable(
                id=alternate_fact_id, model_id=fixture.model_id, source_id=fixture.source_id,
                table_type="fact", physical_name="returns", alias="returns", display_name="Returns",
            ))
            session.add(FactGroup(
                id=alternate_group_id, model_id=fixture.model_id, name="Returns", slug="returns",
            ))
            await session.flush()
            session.add(ModelColumn(
                model_table_id=alternate_fact_id, column_name="amount", data_type="numeric",
            ))
            session.add(FactGroupTableBinding(
                fact_group_id=alternate_group_id, model_table_id=alternate_fact_id,
            ))
            session.add(ModelColumn(
                id=date_id, model_table_id=fixture.table_id, column_name="business_date", data_type="date",
            ))
            await session.flush()
            session.add(Dimension(
                model_id=fixture.model_id, name="Business Date", source_column_id=date_id,
            ))
            await session.commit()

        async def _tenant_db(_tenant_id):
            yield session

        async def _alerts():
            return {
                alert.related_object_id for alert in await list_open_alerts(session, model_id=fixture.second_model_id)
                if alert.category == CATEGORY_INVALID_SHARED_CALCULATION
            }

        user = SimpleNamespace(tenant_id="phase1-test")
        recipe = await session.get(ProjectCrossModelRecipe, fixture.recipe_id)
        with (
            patch("src.api.measures.get_tenant_db", new=_tenant_db),
            patch("src.api.measures.acquire_model_definition_lock", acquire_model_definition_lock),
        ):
            async def edit_base(**fields):
                arguments = (fixture.project_id, fixture.model_id, fixture.measure_id, MeasureUpdate(**fields))
                try:
                    return await update_measure(*arguments, current_user=user)
                except HTTPException as warning:
                    if not isinstance(warning.detail, dict) or warning.detail.get("code") != "IMPACT_ACKNOWLEDGEMENT_REQUIRED":
                        raise
                    await session.rollback()
                    return await update_measure(
                        *arguments, current_user=user,
                        request=SimpleNamespace(headers={"X-Impact-Acknowledged": warning.detail["analysis_id"]}),
                    )

            await edit_base(default_agg="sum", date_dimension_column_id=date_id)
            variant = await create_measure(
                fixture.project_id, fixture.model_id,
                MeasureCreate(
                    name="trailing_revenue", variant_kind="trailing_n", variant_n=3,
                    variant_of_measure_id=fixture.measure_id,
                ),
                current_user=user,
            )
            program = composite_program_view(json.loads(
                json.dumps(recipe.semantic_program).replace(str(fixture.measure_id), str(variant.id))
            ))
            composite = await create_measure(
                fixture.project_id, fixture.second_model_id,
                MeasureCreate(name="Combined", measure_type="composite", composite_program=program),
                current_user=user,
            )
            downstream = await create_measure(
                fixture.project_id, downstream_home,
                MeasureCreate(
                    name="Reference to Combined", cross_model_source_model_id=fixture.second_model_id,
                    cross_model_source_measure_id=composite.id,
                ),
                current_user=user,
            )

            async def downstream_alerts():
                return {
                    alert.related_object_id for alert in await list_open_alerts(
                        session, model_id=downstream_home,
                    ) if alert.category == CATEGORY_INVALID_MEASURE
                }

            for change, repair, message in (
                ({"default_agg": "avg"}, {"default_agg": "sum"}, "avg"),
                (
                    {"date_dimension_column_id": None},
                    {"date_dimension_column_id": date_id},
                    "Default date dimension",
                ),
            ):
                await edit_base(**change)
                variant_row = await session.get(Measure, variant.id, populate_existing=True)
                row = await session.get(Measure, composite.id, populate_existing=True)
                assert variant_row.is_invalid and message in variant_row.invalid_reason
                assert row.is_invalid and variant.name in row.invalid_reason and message in row.invalid_reason
                assert await _alerts() == {composite.id}
                downstream_row = await session.get(Measure, downstream.id, populate_existing=True)
                assert downstream_row.is_invalid and "Cross-model source measure is invalid" in downstream_row.invalid_reason
                assert await downstream_alerts() == {downstream.id}

                await edit_base(**repair)
                await session.refresh(variant_row)
                await session.refresh(row)
                await session.refresh(downstream_row)
                assert (variant_row.is_invalid, variant_row.invalid_reason) == (False, None)
                assert (row.is_invalid, row.invalid_reason) == (False, None)
                assert (downstream_row.is_invalid, downstream_row.invalid_reason) == (False, None)
                assert await _alerts() == set()
                assert await downstream_alerts() == set()

            await edit_base(
                source_table_id=alternate_fact_id, source_column_name="amount",
                date_dimension_column_id=None,
            )
            row = await session.get(Measure, composite.id, populate_existing=True)
            assert row.is_invalid and "no longer in its fact group" in row.invalid_reason
            await edit_base(source_table_id=fixture.table_id, source_column_name="customer_id")
            await session.refresh(row)
            assert row.is_invalid and "Default date dimension" in row.invalid_reason
            await edit_base(date_dimension_column_id=date_id)
            await session.refresh(row)
            assert (row.is_invalid, row.invalid_reason) == (False, None)
            assert await _alerts() == set()

            # The free-standing declaration follows the same variant verdict.
            async with model_write_lock_exempt(session, "test: point shared calculation at the variant"):
                recipe.semantic_program = json.loads(
                    json.dumps(recipe.semantic_program).replace(str(fixture.measure_id), str(variant.id))
                )
                await session.commit()
            await edit_base(default_agg="avg")
            with pytest.raises(SnapshotReferenceError, match="Revenue plus units.*trailing_revenue"):
                await snapshot_model(fixture.model_id, session)
            await edit_base(default_agg="sum")
            repaired = await snapshot_model(fixture.model_id, session)
            assert {program["name"] for program in repaired["semantic_programs"]} >= {"Revenue plus units"}


@pytest.mark.asyncio
async def test_editing_a_base_revalidates_chained_cross_model_references(_migrated_db):
    factory, _schema = _migrated_db
    async with factory() as session:
        fixture = await _seed_declarations(session)
        date_id = uuid.uuid4()
        async with model_write_lock_exempt(session, "test: isolate ordinary measure references"):
            downstream_home = await _add_downstream_measure_home(session, fixture)
            await session.delete(await session.get(ProjectCrossModelRecipe, fixture.recipe_id))
            session.add(ModelColumn(
                id=date_id, model_table_id=fixture.table_id, column_name="business_date", data_type="date",
            ))
            await session.flush()
            session.add(Dimension(
                model_id=fixture.model_id, name="Business Date", source_column_id=date_id,
            ))
            await session.commit()

        async def tenant_db(_tenant_id):
            yield session

        user = SimpleNamespace(tenant_id="phase1-test")
        home = fixture.second_model_id
        with patch("src.api.measures.get_tenant_db", new=tenant_db):
            async def edit_base(aggregation, **fields):
                return await update_measure(
                    fixture.project_id, fixture.model_id, fixture.measure_id,
                    MeasureUpdate(default_agg=aggregation, **fields), current_user=user,
                )

            async def reference(name, source_model_id, source_measure_id, *, target=home):
                return await create_measure(
                    fixture.project_id, target, MeasureCreate(
                        name=name, cross_model_source_model_id=source_model_id,
                        cross_model_source_measure_id=source_measure_id,
                    ), current_user=user,
                )

            await edit_base("sum", date_dimension_column_id=date_id)
            variant = await create_measure(
                fixture.project_id, fixture.model_id, MeasureCreate(
                    name="Trailing revenue", variant_kind="trailing_n", variant_n=3,
                    variant_of_measure_id=fixture.measure_id,
                ), current_user=user,
            )
            direct = await reference("Revenue from Sales", fixture.model_id, variant.id)
            chained = await reference("Referenced revenue", home, direct.id)
            assert not direct.is_invalid and not chained.is_invalid
            downstream = await reference(
                "Reference to chained revenue", home, chained.id, target=downstream_home,
            )

            await edit_base("avg")
            variant_row = await session.get(Measure, variant.id, populate_existing=True)
            assert variant_row.is_invalid and "avg" in variant_row.invalid_reason
            for measure in (direct, chained, downstream):
                row = await session.get(Measure, measure.id, populate_existing=True)
                assert row.is_invalid and "Cross-model source measure is invalid" in row.invalid_reason
                assert variant.name not in row.invalid_reason
            with pytest.raises(HTTPException) as refused:
                await reference("Another reference", fixture.model_id, variant.id)
            assert refused.value.status_code == 422 and "avg" in refused.value.detail
            async def invalid_measure_alerts(model_id):
                return {
                    alert.related_object_id for alert in await list_open_alerts(session, model_id=model_id)
                    if alert.category == CATEGORY_INVALID_MEASURE
                }

            assert await invalid_measure_alerts(home) == {direct.id, chained.id}
            assert await invalid_measure_alerts(downstream_home) == {downstream.id}
            await edit_base("sum")
            for measure in (variant, direct, chained, downstream):
                row = await session.get(Measure, measure.id, populate_existing=True)
                assert (row.is_invalid, row.invalid_reason) == (False, None)
            assert await invalid_measure_alerts(home) == set()
            assert await invalid_measure_alerts(downstream_home) == set()

            # Bug-19441: a model in use may be deleted; every model that refers
            # to it reports the break in its health without a manual re-check.
            async with model_write_lock_exempt(session, "test: a table on another model's source"):
                shared_table = ModelTable(
                    model_id=downstream_home, source_id=fixture.source_id, table_type="dimension",
                    physical_name="regions", alias="regions", display_name="Regions",
                )
                session.add(shared_table)
                await session.flush()
                shared_column = ModelColumn(
                    model_table_id=shared_table.id, column_name="region", data_type="text",
                )
                session.add(shared_column)
                await session.flush()
                region = Dimension(model_id=downstream_home, name="Region", source_column_id=shared_column.id)
                session.add(region)
                await session.commit()
            region_id = region.id
            with (
                patch("src.api.models.get_tenant_db", new=tenant_db),
                patch("src.api.models.emit_webhook", AsyncMock()),
                patch("src.api.versions._evict_query_router_cache", AsyncMock()),
                patch("src.api.versions._notify_agent_service_refresh_derived", AsyncMock()),
            ):
                await delete_model(
                    fixture.project_id, fixture.model_id,
                    SimpleNamespace(tenant_id="phase1-test", email="modeller@example.test"),
                )
            assert await session.get(Model, fixture.model_id, populate_existing=True) is None
            for measure in (direct, chained, downstream):
                row = await session.get(Measure, measure.id, populate_existing=True)
                assert row.is_invalid and row.invalid_reason
            assert await invalid_measure_alerts(home) >= {direct.id, chained.id}
            assert await invalid_measure_alerts(downstream_home) == {downstream.id}
            assert (await session.get(Dimension, region_id, populate_existing=True)).is_invalid


@pytest.mark.asyncio
@pytest.mark.parametrize("declared_non_additive", [False, True])
async def test_measure_preferences_roundtrip_after_an_aggregation_change(_migrated_db, declared_non_additive):
    """An ineligible aggregation preserves only a real declaration. Null preferences leave prior choices intact."""
    factory, _schema = _migrated_db
    async with factory() as session:
        f = await _seed_declarations(session)

        async def tenant_db(_tenant_id):
            async with factory() as db:
                yield db

        user = SimpleNamespace(tenant_id="phase1-test")
        declaration = {"is_additive": False} if declared_non_additive else {}
        with patch("src.api.measures.get_tenant_db", new=tenant_db):
            saved = await create_measure(f.project_id, f.model_id, MeasureCreate(
                name="Visitor count", default_agg="avg", source_table_id=f.table_id,
                source_column_name="customer_id", is_hidden=True, **declaration,
            ), current_user=user)
            assert saved.is_additive is False
            assert saved.non_additive_declared is declared_non_additive
            snapshot = await snapshot_model(f.model_id, session)
            row = next(row for row in snapshot["measures"] if row["id"] == str(saved.id))
            assert row.get("non_additive_declared", False) is declared_non_additive
            for change, hidden in (
                (MeasureUpdate(default_agg="count"), True),
                (MeasureUpdate(default_agg="sum", is_additive=None, is_hidden=None), True),
                (MeasureUpdate(default_agg="count", is_additive=None, is_hidden=False), False),
            ):
                result = await update_measure(f.project_id, f.model_id, saved.id, change, current_user=user)
                assert result.is_hidden is hidden
                assert result.is_additive is not declared_non_additive
                assert result.non_additive_declared is declared_non_additive
                async with factory() as check:
                    persisted = await check.get(Measure, saved.id)
                    assert persisted.default_agg == change.default_agg
                    assert persisted.is_hidden is hidden
                    assert persisted.is_additive is not declared_non_additive
                    assert bool(persisted.non_additive_declared) is declared_non_additive
                    snapshot = await snapshot_model(f.model_id, check)
                    row = next(row for row in snapshot["measures"] if row["id"] == str(saved.id))
                    assert row.get("non_additive_declared", False) is declared_non_additive
                    assert row["is_additive"] is not declared_non_additive
                    assert row["is_hidden"] is hidden

            for preference in (False, True):
                if preference:
                    await update_measure(f.project_id, f.model_id, saved.id,
                                         MeasureUpdate(is_hidden=True), current_user=user)
                for inherited in (True, False):
                    async with factory() as writer, model_write_lock_exempt(writer, "test: change column visibility"):
                        column = await writer.get(ModelColumn, f.column_id)
                        column.is_hidden = inherited
                        await writer.commit()
                    edited = await update_measure(
                        f.project_id, f.model_id, saved.id,
                        MeasureUpdate(description=f"Column hidden {inherited}"), current_user=user,
                    )
                    assert edited.declared_is_hidden is preference
                    assert edited.source_is_hidden is inherited
                    assert edited.is_hidden is (inherited or preference)
                    async with factory() as check:
                        assert (await check.get(ModelColumn, f.column_id)).is_hidden is inherited
                        assert (await check.get(Measure, saved.id)).is_hidden is preference
                        snapshot = await snapshot_model(f.model_id, check)
                        row = next(row for row in snapshot["measures"] if row["id"] == str(saved.id))
                        assert row["is_hidden"] is preference
            if declared_non_additive:
                allowed = await update_measure(
                    f.project_id, f.model_id, saved.id, MeasureUpdate(is_additive=True), current_user=user,
                )
                assert allowed.is_additive and not allowed.non_additive_declared


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["composite", "cross-model"])
async def test_calculated_measure_refuses_operands_without_local_backing(_migrated_db, kind):
    """Bug-13714. The editor preview and both writes refuse unsupported operands."""
    from shared.schemas.pydantic_models import CalculatedExpressionValidateRequest
    from src.api._composite_measures import composite_program_view
    from src.api.measures import validate_calculated_expression

    factory, schema = _migrated_db
    async with factory() as session:
        f = await _seed_declarations(session)
        local = await session.get(Measure, f.measure_id)
        user = CurrentUser(user_id="operator", email="operator@example.test",
                           tenant_id=schema.removesuffix("_meta"), role="tenant_admin")

        async def tenant_db(_tenant_id):
            yield session

        with patch("src.api.measures.get_tenant_db", new=tenant_db):
            if kind == "composite":
                recipe = await session.get(ProjectCrossModelRecipe, f.recipe_id)
                operand = MeasureCreate(
                    name="Other value", measure_type="composite",
                    composite_program=composite_program_view(recipe.semantic_program),
                )
            else:
                operand = MeasureCreate(
                    name="Other value", cross_model_source_model_id=f.second_model_id,
                    cross_model_source_measure_id=f.second_measure_id,
                )
            await create_measure(f.project_id, f.model_id, operand, current_user=user)
            valid_expression = f'measure("{local.name}") * 2'
            invalid_expression = 'measure("Other value") * 2'
            calculation = await create_measure(f.project_id, f.model_id, MeasureCreate(
                name="Local calculation", measure_type="calculated",
                calc_agg_mode="expression_as_written", expression=valid_expression,
            ), current_user=user)

            verdict = await validate_calculated_expression(
                f.project_id, f.model_id,
                CalculatedExpressionValidateRequest(expression=invalid_expression), current_user=user,
            )
            assert not verdict.valid and "Other value" in verdict.error
            with pytest.raises(HTTPException, match="cannot reference composite or cross-model") as refused:
                await create_measure(f.project_id, f.model_id, MeasureCreate(
                    name="Unsupported calculation", measure_type="calculated",
                    calc_agg_mode="expression_as_written", expression=invalid_expression,
                ), current_user=user)
            assert refused.value.status_code == 400
            await session.rollback()
            with pytest.raises(HTTPException, match="cannot reference composite or cross-model") as refused:
                await update_measure(f.project_id, f.model_id, calculation.id,
                                     MeasureUpdate(expression=invalid_expression), current_user=user)
            assert refused.value.status_code == 400
            await session.rollback()
            row = await session.get(Measure, calculation.id)
            assert row.expression == valid_expression


@pytest.mark.asyncio
async def test_composite_dependencies_refuse_competing_sources(_migrated_db):
    from src.api._composite_measures import composite_program_view
    from src.api.validation import validate_model

    factory, _schema = _migrated_db
    async with factory() as session:
        fixture = await _seed_declarations(session)
        origin, home = fixture.model_id, fixture.second_model_id
        start_id = fixture.measure_id
        user = SimpleNamespace(tenant_id="phase1-test")

        async def tenant_db(_tenant_id):
            yield session

        with (
            patch("src.api.measures.get_tenant_db", new=tenant_db),
            patch("src.api.validation.get_tenant_db", new=tenant_db),
        ):
            recipe = await session.get(ProjectCrossModelRecipe, fixture.recipe_id)
            definition = MeasureCreate(
                name="Derived", measure_type="composite",
                composite_program=composite_program_view(recipe.semantic_program),
            )
            derived = await create_measure(fixture.project_id, home, definition, current_user=user)

            proposed_source = {
                "cross_model_source_model_id": home, "cross_model_source_measure_id": derived.id,
            }
            expected = "cannot also have a local source"
            with pytest.raises(HTTPException, match=expected) as refused:
                await update_measure(
                    fixture.project_id, origin, start_id, MeasureUpdate(**proposed_source),
                    current_user=user,
                )
            assert refused.value.status_code == 422
            await session.rollback()
            start_row = await session.get(Measure, start_id)
            assert start_row.cross_model_source_measure_id is None

            async with model_write_lock_exempt(session, "test: load a stored competing source"):
                for field, value in proposed_source.items():
                    setattr(start_row, field, value)
                await session.commit()

            report = await validate_model(fixture.project_id, home, current_user=user)
            reasons = {fault.object_id: fault.reason for fault in report.violations}
            assert "Cross-model source measure is invalid" in reasons[str(derived.id)]
            origin_report = await validate_model(fixture.project_id, origin, current_user=user)
            source_reason = next(
                fault.reason for fault in origin_report.violations if fault.object_id == str(start_id)
            )
            assert expected in source_reason

            with pytest.raises(HTTPException, match=expected) as refused:
                await create_measure(
                    fixture.project_id, origin, MeasureCreate(name="Another reference", **proposed_source),
                    current_user=user,
                )
            assert refused.value.status_code == 422

            edit = MeasureUpdate(composite_program=definition.composite_program)
            with pytest.raises(HTTPException, match=expected) as refused:
                await update_measure(fixture.project_id, home, derived.id, edit, current_user=user)
            assert refused.value.status_code == 422
            await session.rollback()

            with pytest.raises(HTTPException, match=expected) as refused:
                await create_measure(
                    fixture.project_id, home, definition.model_copy(update={"name": "Another derived measure"}),
                    current_user=user,
                )
            assert refused.value.status_code == 422


@pytest.mark.asyncio
async def test_definition_validation_rejects_unresolvable_cross_model_sources(_migrated_db):
    from src.api.validation import validate_model

    factory, _schema = _migrated_db
    async with factory() as session:
        fixture = await _seed_declarations(session)
        cyclic_id, return_id, missing_id, other_project_id = (uuid.uuid4() for _ in range(4))
        async with model_write_lock_exempt(session, "test: load persisted broken reference definitions"):
            session.add_all([
                Measure(
                    id=cyclic_id, name="Cyclic", display_name="Cyclic", model_id=fixture.model_id,
                    cross_model_source_model_id=fixture.second_model_id,
                    cross_model_source_measure_id=return_id,
                ),
                Measure(
                    id=return_id, name="Return leg", display_name="Return leg",
                    model_id=fixture.second_model_id,
                    cross_model_source_model_id=fixture.model_id,
                    cross_model_source_measure_id=cyclic_id,
                ),
                Measure(
                    id=missing_id, name="Missing", display_name="Missing", model_id=fixture.model_id,
                    cross_model_source_model_id=fixture.second_model_id,
                    cross_model_source_measure_id=fixture.measure_id,
                ),
                Measure(
                    id=other_project_id, name="Foreign target", display_name="Foreign target",
                    model_id=fixture.model_id, cross_model_source_model_id=fixture.foreign_model_id,
                    cross_model_source_measure_id=uuid.uuid4(),
                ),
            ])
            await session.commit()

        async def tenant_db(_tenant_id):
            yield session

        user = SimpleNamespace(tenant_id="phase1-test")
        with patch("src.api.validation.get_tenant_db", new=tenant_db):
            result = await validate_model(fixture.project_id, fixture.model_id, current_user=user)
        reasons = {fault.object_id: fault.reason for fault in result.violations}
        assert "cycle" in reasons[str(cyclic_id)]
        assert "no longer exists in the referenced model" in reasons[str(missing_id)]
        assert "no longer exists in this project" in reasons[str(other_project_id)]


@pytest.mark.asyncio
async def test_composite_save_rejects_unsupported_nested_operator_and_keeps_previous_expression(
    _migrated_db, monkeypatch,
):
    from shared.schemas.domains.dimensions_measures import MeasureCreate, MeasureUpdate
    from src.api import measures

    factory, schema = _migrated_db
    async with factory() as session:
        fixture = await _seed_declarations(session)
        await session.commit()

    async def tenant_db(_tenant_id):
        async with factory() as session:
            yield session

    monkeypatch.setattr(measures, "get_tenant_db", tenant_db)
    monkeypatch.setattr(measures, "acquire_model_definition_lock", acquire_model_definition_lock)
    user = CurrentUser(
        user_id="operator", email="operator@example.test",
        tenant_id=schema.removesuffix("_meta"), role="tenant_admin",
    )
    operand_id = str(uuid.uuid4())
    measure_id = str(fixture.second_measure_id)
    ref = {"ref": {"operand_id": operand_id, "measure_id": measure_id}}
    combine = {"op": "round", "args": [
        {"op": "sum", "args": [ref, {"const": "9007199254740993"}, {"const": 9007199254740995}]},
        {"const": "2"},
    ]}
    program = {
        "operands": [{
            "id": operand_id, "model_id": str(fixture.second_model_id),
            "fact_group_id": str(fixture.second_fact_group_id), "measure_id": measure_id,
        }],
        "combine": combine,
    }
    created = await measures.create_measure(
        fixture.project_id, fixture.model_id,
        MeasureCreate.model_validate_json(json.dumps({
            "name": "rounded_budget", "measure_type": "composite", "composite_program": program,
        })),
        current_user=user,
    )
    editor_program = copy.deepcopy(program)
    editor_program["combine"]["args"][0]["args"][2]["const"] = "9007199254740995"
    assert json.loads(created.model_dump_json())["composite_program"] == editor_program

    unsupported = {"op": "round", "args": [{"op": "pow", "args": [ref, {"const": 2}]}]}
    with pytest.raises(HTTPException, match="operator 'pow' is unsupported") as exc:
        await measures.update_measure(
            fixture.project_id, fixture.model_id, created.id,
            MeasureUpdate(composite_program={**program, "combine": unsupported}),
            current_user=user,
        )
    assert exc.value.status_code == 422
    async with factory() as session:
        measure = await session.get(Measure, created.id)
        recipe = await session.get(ProjectCrossModelRecipe, measure.semantic_program_id)
        assert recipe.semantic_program["combine"] == combine


@pytest.mark.asyncio
async def test_removing_a_lookup_does_not_repair_its_legacy_composite_operand(_migrated_db):
    """A legacy measure backed by a lookup remains invalid when membership is restored."""
    from src.api._composite_measures import build_composite_program, save_program

    factory, _schema = _migrated_db
    async with factory() as session:
        fixture = await _seed_declarations(session)
        lookup_id, weight_column_id = uuid.uuid4(), uuid.uuid4()
        weight_id, composite_id, plain_composite_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
        async with model_write_lock_exempt(session, "test: composite fixture setup"):
            # The fixture's free-standing shared calculation is not a composite
            # measure; this test is about composite measures only.
            await session.delete(await session.get(ProjectCrossModelRecipe, fixture.recipe_id))
            session.add(ModelTable(
                id=lookup_id, model_id=fixture.model_id, source_id=fixture.source_id,
                table_type="dim_detail", physical_name="product_lookup",
                alias="product_lookup", display_name="Product lookup",
            ))
            await session.flush()
            session.add(ModelColumn(
                id=weight_column_id, model_table_id=lookup_id, column_name="weight",
                display_name="Weight", data_type="numeric",
            ))
            session.add(FactGroupTableBinding(
                fact_group_id=fixture.fact_group_id, model_table_id=lookup_id,
            ))
            await session.flush()
            session.add(Measure(
                id=weight_id, model_id=fixture.model_id, name="Weight",
                display_name="Weight", source_column_id=weight_column_id,
            ))
            await session.flush()
            second_model = await session.get(Model, fixture.second_model_id)

            async def _composite(measure_id, name, first_operand_measure):
                operand_a, operand_b = str(uuid.uuid4()), str(uuid.uuid4())
                program = await build_composite_program(
                    session, project_id=fixture.project_id, measure_name=name,
                    composite_program={
                        "operands": [
                            {"id": operand_a, "model_id": str(fixture.model_id),
                             "measure_id": str(first_operand_measure),
                             "fact_group_id": str(fixture.fact_group_id)},
                            {"id": operand_b, "model_id": str(fixture.second_model_id),
                             "measure_id": str(fixture.second_measure_id)},
                        ],
                        "combine": {"op": "add", "args": [
                            {"ref": {"operand_id": operand_a, "measure_id": str(first_operand_measure)}},
                            {"ref": {"operand_id": operand_b, "measure_id": str(fixture.second_measure_id)}},
                        ]},
                    },
                )
                row = await save_program(
                    session, project_id=fixture.project_id, model=second_model,
                    measure_name=name, description=None, program=program,
                )
                session.add(Measure(
                    id=measure_id, model_id=fixture.second_model_id, name=name,
                    display_name=name, measure_type="composite",
                    semantic_program_id=row.id,
                ))

            # One composite measure is built from the measure on the lookup
            # table; the other only from measures on fact tables.
            await _composite(composite_id, "units_plus_weight", weight_id)
            await _composite(plain_composite_id, "units_plus_revenue", fixture.measure_id)
            await session.commit()

        async def _tenant_db(_tenant_id: str):
            yield session

        async def _bound() -> set:
            return set((await session.execute(
                select(FactGroupTableBinding.model_table_id).where(
                    FactGroupTableBinding.fact_group_id == fixture.fact_group_id
                )
            )).scalars().all())

        async def _state(measure_id) -> tuple:
            session.expire_all()
            row = (await session.execute(
                select(Measure.is_invalid, Measure.invalid_reason).where(Measure.id == measure_id)
            )).one()
            return bool(row[0]), row[1]

        def _bindings(*table_ids):
            return FactGroupUpdate(table_bindings=[
                FactGroupTableBindingCreate(model_table_id=t) for t in table_ids
            ])

        user = SimpleNamespace(tenant_id="phase1-test")
        confirmed = SimpleNamespace(headers={"X-Impact-Acknowledged": "true"})
        call = dict(
            project_id=fixture.project_id, model_id=fixture.model_id,
            group_id=fixture.fact_group_id, current_user=user,
        )
        with patch("src.api.fact_groups.get_tenant_db", new=_tenant_db):
            with pytest.raises(SnapshotReferenceError, match="composite measure 'units_plus_weight' is invalid"):
                await snapshot_model(fixture.second_model_id, session)
            await session.rollback()
            assert await _bound() == {fixture.table_id, lookup_id}

            # Removing the lookup cannot newly invalidate an already-invalid operand.
            await update_fact_group(body=_bindings(fixture.table_id), **call)
            assert await _bound() == {fixture.table_id}
            invalid, reason = await _state(composite_id)
            assert invalid is True
            assert "Add the table back to the fact group" in reason
            assert await _state(plain_composite_id) == (False, None)
            assert await _state(fixture.second_measure_id) == (False, None)
            assert await _state(fixture.measure_id) == (False, None)

            # A version of the model that holds the invalid composite measure
            # cannot be saved, and the refusal names it and how to repair it.
            with pytest.raises(SnapshotReferenceError) as unsaved:
                await snapshot_model(fixture.second_model_id, session)
            await session.rollback()
            assert "composite measure 'units_plus_weight' is invalid" in str(unsaved.value)
            assert "Add the table back to the fact group" in str(unsaved.value)

            await update_fact_group(body=_bindings(fixture.table_id, lookup_id), **call)
            assert (await _state(composite_id))[0] is True
            assert await _state(plain_composite_id) == (False, None)
            with pytest.raises(SnapshotReferenceError, match="composite measure 'units_plus_weight' is invalid"):
                await snapshot_model(fixture.second_model_id, session)
            await session.rollback()

            # The group's fact table still cannot be taken out, confirmed or not.
            with pytest.raises(HTTPException) as fact_out:
                await update_fact_group(
                    body=_bindings(lookup_id), request=confirmed, **call,
                )
            await session.rollback()
            assert fact_out.value.status_code == 409
            assert "shared calculation still references" in str(fact_out.value.detail)
            assert await _bound() == {fixture.table_id, lookup_id}


@pytest.mark.asyncio
async def test_restoring_lookup_membership_keeps_a_legacy_shared_calculation_invalid(_migrated_db):
    """A lookup-backed operand remains invalid even when its table is in the FactGroup."""
    from shared.semantic.model_alerts import list_open_alerts
    from src.api.validation import validate_model

    factory, _schema = _migrated_db
    async with factory() as session:
        fixture = await _seed_declarations(session)
        lookup_id, weight_column_id, weight_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
        async with model_write_lock_exempt(session, "test: shared calculation fixture setup"):
            session.add(ModelTable(
                id=lookup_id, model_id=fixture.model_id, source_id=fixture.source_id,
                table_type="dim_detail", physical_name="product_lookup",
                alias="product_lookup", display_name="Product lookup",
            ))
            await session.flush()
            session.add(ModelColumn(
                id=weight_column_id, model_table_id=lookup_id, column_name="weight",
                display_name="Weight", data_type="numeric",
            ))
            session.add(FactGroupTableBinding(
                fact_group_id=fixture.fact_group_id, model_table_id=lookup_id,
            ))
            await session.flush()
            session.add(Measure(
                id=weight_id, model_id=fixture.model_id, name="Weight",
                display_name="Weight", source_column_id=weight_column_id,
            ))
            await session.flush()
            # The fixture's free-standing shared calculation now computes from
            # the measure on the lookup table instead of the one on the fact.
            recipe = await session.get(ProjectCrossModelRecipe, fixture.recipe_id)
            recipe.semantic_program = json.loads(
                json.dumps(recipe.semantic_program).replace(
                    str(fixture.measure_id), str(weight_id)
                )
            )
            await session.commit()

        async def _tenant_db(_tenant_id: str):
            yield session

        async def _bound() -> set:
            return set((await session.execute(
                select(FactGroupTableBinding.model_table_id).where(
                    FactGroupTableBinding.fact_group_id == fixture.fact_group_id
                )
            )).scalars().all())

        async def _listed(model_id) -> list[tuple]:
            session.expire_all()
            return [
                (a.category, a.related_object_type, a.related_object_id, a.title)
                for a in await list_open_alerts(
                    session, model_id=model_id,
                    category="invalid_shared_calculation",
                )
            ]

        def _bindings(*table_ids):
            return FactGroupUpdate(table_bindings=[
                FactGroupTableBindingCreate(model_table_id=t) for t in table_ids
            ])

        user = SimpleNamespace(tenant_id="phase1-test")
        confirmed = SimpleNamespace(headers={"X-Impact-Acknowledged": "true"})
        call = dict(
            project_id=fixture.project_id, model_id=fixture.model_id,
            group_id=fixture.fact_group_id, current_user=user,
        )
        with (
            patch("src.api.fact_groups.get_tenant_db", new=_tenant_db),
            patch("src.api.validation.get_tenant_db", new=_tenant_db),
        ):
            for model_id in (fixture.model_id, fixture.second_model_id):
                with pytest.raises(SnapshotReferenceError, match="shared calculation 'Revenue plus units'"):
                    await snapshot_model(model_id, session)
            await session.rollback()
            assert await _bound() == {fixture.table_id, lookup_id}

            await update_fact_group(body=_bindings(fixture.table_id), **call)
            assert await _bound() == {fixture.table_id}
            expected = [(
                "invalid_shared_calculation", "shared_calculation",
                fixture.recipe_id, "Shared calculation 'Revenue plus units' is invalid",
            )]
            assert await _listed(fixture.model_id) == expected
            assert await _listed(fixture.second_model_id) == expected
            alert = (await list_open_alerts(
                session, model_id=fixture.model_id,
                category="invalid_shared_calculation",
            ))[0]
            previous_detail = alert.detail
            assert (alert.severity, previous_detail) == (
                "warning",
                "A measure this shared calculation is built from is on a table "
                "that is no longer in its fact group. Add the table back to "
                "the fact group, or change the shared calculation so that it "
                "no longer uses that measure.",
            )
            # The validation of the model reports it, with the same text.
            result = await validate_model(
                project_id=fixture.project_id, model_id=fixture.second_model_id,
                current_user=user,
            )
            assert result.valid is False
            assert [
                (v.object_type, v.object_id, v.object_name, v.reason)
                for v in result.violations
            ] == [(
                "shared_calculation", str(fixture.recipe_id),
                "Revenue plus units", alert.detail,
            )]

            # No version of a model it computes from can be saved, and the
            # refusal names it and how to repair it.
            for model_id in (fixture.model_id, fixture.second_model_id):
                with pytest.raises(SnapshotReferenceError) as unsaved:
                    await snapshot_model(model_id, session)
                await session.rollback()
                assert "shared calculation 'Revenue plus units' cannot be published" in str(unsaved.value)
                assert "Add the table back to the fact group" in str(unsaved.value)

            await update_fact_group(body=_bindings(fixture.table_id, lookup_id), **call)
            assert await _listed(fixture.model_id) == expected
            assert await _listed(fixture.second_model_id) == expected
            current = (await list_open_alerts(
                session, model_id=fixture.model_id, category="invalid_shared_calculation",
            ))[0]
            assert current.detail != previous_detail
            assert "Cross-model source measure is invalid" in current.detail
            for model_id in (fixture.model_id, fixture.second_model_id):
                with pytest.raises(SnapshotReferenceError, match="shared calculation 'Revenue plus units'"):
                    await snapshot_model(model_id, session)
            await session.rollback()

            # A second fact table is still refused while it computes from the group.
            second_fact_id = uuid.uuid4()
            async with model_write_lock_exempt(session, "test: second fact table"):
                session.add(ModelTable(
                    id=second_fact_id, model_id=fixture.model_id,
                    source_id=fixture.source_id, table_type="fact",
                    physical_name="returns_fact", alias="returns_fact",
                    display_name="Returns fact",
                ))
                await session.commit()
            with pytest.raises(HTTPException) as second_fact:
                await update_fact_group(
                    body=_bindings(fixture.table_id, lookup_id, second_fact_id),
                    request=confirmed, **call,
                )
            await session.rollback()
            assert second_fact.value.status_code == 409
            assert "shared calculation still references" in str(second_fact.value.detail)


@pytest.mark.asyncio
async def test_shared_dimension_candidates_measure_offset_subset_membership(_migrated_db, monkeypatch):
    """Bug-12254: sample candidates, then test the reference's complete domain."""
    from starlette.requests import Request
    from src.api import conformed_dimensions as api

    factory, schema = _migrated_db
    async with factory() as db:
        f = await _seed_declarations(db)
        async with model_write_lock_exempt(db, "test: candidate source fixtures"):
            for name, data_type in (("unmatched", "integer"), ("wrong_type", "text")):
                column_id = uuid.uuid4()
                db.add(ModelColumn(id=column_id, model_table_id=f.second_table_id,
                                   column_name=name, display_name=name, data_type=data_type))
                await db.flush()
                db.add(Dimension(model_id=f.second_model_id, name=name,
                                 source_column_id=column_id))
            alternate = ProjectConnection(id=uuid.uuid4(), project_id=f.project_id,
                display_name="Reference keys", connection_type="postgresql", encrypted_credentials=b"", config={})
            db.add(alternate)
            await db.flush()
            reference_source = DataSource(id=uuid.uuid4(), model_id=f.model_id,
                project_connection_id=alternate.id, source_type="postgresql", display_name="Reference keys", config={})
            db.add(reference_source)
            await db.flush()
            (await db.get(ModelTable, f.table_id)).source_id = reference_source.id
            reference_source_id = reference_source.id
            await db.execute(text("CREATE TABLE wrong_keys (customer_id integer)"))
            await db.execute(text("INSERT INTO wrong_keys SELECT generate_series(20000, 30000)"))
            await db.execute(text("CREATE TABLE sales_fact (customer_id integer)"))
            await db.execute(text("CREATE TABLE units_fact (customer_id integer, unmatched integer, wrong_type text)"))
            await db.execute(text("INSERT INTO sales_fact SELECT generate_series(1, 10000)"))
            await db.execute(text("INSERT INTO units_fact SELECT n, n + 20000, n::text FROM generate_series(5000, 5999) n"))
            await db.commit()

    async def tenant_db(_tenant):
        async with factory() as db:
            yield db

    async def introspect(model_id, sql, bearer, *, source_id=None):
        # The external HTTP transport is isolated; generated source SQL and
        # native membership/count semantics are the boundary under test.
        assert uuid.UUID(model_id) in {f.model_id, f.second_model_id}
        assert bearer == "candidate-test"
        async with factory() as db:
            # Each source has a different key domain. Omitted source selection
            # follows the router's first-source fallback and sees the wrong one.
            source_query = select(DataSource).where(DataSource.model_id == uuid.UUID(model_id))
            if source_id is not None:
                source_query = source_query.where(DataSource.id == uuid.UUID(source_id))
            source = (await db.execute(source_query.limit(1))).scalar_one()
            if uuid.UUID(model_id) == f.model_id and source.id != reference_source_id:
                sql = sql.replace('"sales_fact"', '"wrong_keys"')
            result = await db.execute(text(sql))
            return [dict(row) for row in result.mappings()], list(result.keys())

    monkeypatch.setattr(api, "get_tenant_db", tenant_db)
    import httpx
    from src.api import table_preview
    real_client = httpx.AsyncClient

    async def transport(request):
        payload = json.loads(request.content)
        rows, columns = await introspect(payload["model_id"], payload["raw_sql"],
                                         "candidate-test", source_id=payload.get("source_id"))
        return httpx.Response(200, json={"rows": rows, "columns": columns})

    monkeypatch.setattr(table_preview.httpx, "AsyncClient", lambda **kwargs: real_client(
        transport=httpx.MockTransport(transport), **kwargs))
    request = Request({"type": "http", "headers": [(b"authorization", b"Bearer candidate-test")]})
    response = await api.conformed_dimension_candidates(
        request, f.project_id, f.second_model_id, f.conformed_id,
        CurrentUser(user_id="operator", email="operator@example.test", tenant_id=schema.removesuffix("_meta"), role="tenant_admin"),
    )
    assert response.candidates[0].dimension_id == f.second_dimension_id
    by_name = {candidate.dimension_name: candidate for candidate in response.candidates}
    assert (response.candidates[0].overlap, response.candidates[0].matched_values,
            response.candidates[0].sampled_values) == (0.55, 1100, 2000)
    assert "sampled" in response.candidates[0].notes
    assert by_name["unmatched"].overlap == 0.0
    assert by_name["wrong_type"].overlap is None and not by_name["wrong_type"].type_match


@pytest.mark.asyncio
async def test_measure_case_collision_refuses_authoring_and_import_without_rewriting(_migrated_db):
    """Bug-7833: names ignore case; existing measure identities never merge."""
    from shared.schemas.pydantic_models import MeasureCreate
    from shared.model_snapshot.preflight import validate_snapshot_values
    from shared.model_snapshot.rehydrator import SnapshotSchemaError
    from src.api import measures as api

    factory, schema = _migrated_db
    async with factory() as db:
        f = await _seed_declarations(db)
        original = (await db.execute(select(Measure).where(Measure.model_id == f.model_id))).scalar_one()
        before = (original.id, original.name, original.source_column_id)
        snapshot = await snapshot_model(f.model_id, db)
        duplicate = copy.deepcopy(snapshot["measures"][0])
        duplicate.update(id=str(uuid.uuid4()), name=original.name.swapcase())
        snapshot["measures"].append(duplicate)
        with pytest.raises(SnapshotSchemaError, match="collide ignoring letter case"):
            validate_snapshot_values(snapshot)
        await acquire_model_definition_lock(db, f.model_id)
        with pytest.raises(HTTPException) as refused:
            await api.create_measure_in_session(
                db, f.project_id, f.model_id,
                MeasureCreate(name=original.name.swapcase(), source_table_id=f.table_id,
                              source_column_name="customer_id", data_type="numeric"),
                CurrentUser(user_id="operator", email="operator@example.test",
                            tenant_id=schema.removesuffix("_meta"), role="tenant_admin"),
            )
        assert refused.value.status_code == 409
    async with factory() as db:
        remaining = (await db.execute(select(Measure).where(Measure.model_id == f.model_id))).scalars().all()
        assert [(m.id, m.name, m.source_column_id) for m in remaining] == [before]


@pytest.mark.asyncio
async def test_cross_model_patch_checks_the_merged_source_and_preserves_the_row(_migrated_db):
    factory, _schema = _migrated_db
    async with factory() as session:
        fixture = await _seed_declarations(session)
        await session.commit()

        async def tenant_db(_tenant_id):
            yield session

        with (
            patch("src.api.measures.get_tenant_db", new=tenant_db),
            patch("src.api.measures.acquire_model_definition_lock", acquire_model_definition_lock),
        ):
            with pytest.raises(HTTPException, match="cannot also have a local source"):
                await update_measure(
                    fixture.project_id, fixture.model_id, fixture.measure_id,
                    MeasureUpdate(
                        cross_model_source_model_id=fixture.second_model_id,
                        cross_model_source_measure_id=fixture.second_measure_id,
                    ),
                    current_user=SimpleNamespace(tenant_id="phase1-test"),
                )
        await session.rollback()
        measure = await session.get(Measure, fixture.measure_id)
        assert measure.source_column_id == fixture.column_id
        assert measure.cross_model_source_measure_id is None


@pytest.mark.asyncio
@pytest.mark.parametrize("backing", ["calculated", "attribute"])
async def test_composite_operands_use_the_fact_group_of_their_backing(_migrated_db, backing):
    from shared.db.models import UserDefinedAttribute

    factory, _schema = _migrated_db
    async with factory() as session:
        fixture = await _seed_declarations(session)
        second_group = uuid.uuid4()
        attribute = uuid.uuid4()
        async with model_write_lock_exempt(session, "test: install fact group and attribute"):
            session.add(FactGroup(
                id=second_group, model_id=fixture.model_id, name="Other", slug="other",
            ))
            session.add(UserDefinedAttribute(
                id=attribute, model_id=fixture.model_id, table_id=fixture.table_id,
                name="SourceValue", expression="customer_id + 1", output_data_type="integer",
                validated=True,
            ))
            await session.commit()

        async def tenant_db(_tenant_id):
            yield session

        user = SimpleNamespace(tenant_id="phase1-test")
        with (
            patch("src.api.measures.get_tenant_db", new=tenant_db),
            patch("src.api.measures.acquire_model_definition_lock", acquire_model_definition_lock),
        ):
            fields = (
                dict(measure_type="calculated", expression='measure("Revenue") + 1',
                     calc_agg_mode="expression_as_written")
                if backing == "calculated" else dict(user_defined_attribute_id=attribute)
            )
            operand_measure = await create_measure(
                fixture.project_id, fixture.model_id, MeasureCreate(name="Operand", **fields),
                current_user=user,
            )
            if backing == "calculated":
                operand_measure = await create_measure(
                    fixture.project_id, fixture.model_id,
                    MeasureCreate(name="Layer", measure_type="calculated",
                                  expression='measure("Operand") * 2', calc_agg_mode="expression_as_written"),
                    current_user=user,
                )
                layer_id = operand_measure.id
                with pytest.raises(HTTPException, match="expression_as_written"):
                    await update_measure(
                        fixture.project_id, fixture.model_id, layer_id,
                        MeasureUpdate(calc_agg_mode="per_row_then_aggregate"), current_user=user,
                    )
                await session.rollback()
                operand_measure = await session.get(Measure, layer_id)
                assert operand_measure.calc_agg_mode == "expression_as_written"
            operand_id, measure_id = str(uuid.uuid4()), str(operand_measure.id)
            operand = {"id": operand_id, "model_id": str(fixture.model_id), "measure_id": measure_id}
            combine = {"ref": {"operand_id": operand_id, "measure_id": measure_id}}

            async def create(fact_group_id):
                return await create_measure(
                    fixture.project_id, fixture.second_model_id,
                    MeasureCreate(
                        name="Combined operand", measure_type="composite",
                        composite_program={
                            "operands": [{**operand, "fact_group_id": fact_group_id}],
                            "combine": combine,
                        },
                    ),
                    current_user=user,
                )

            from src.api._measure_sample import sample_composite_measure

            async def preview(group):
                return await sample_composite_measure(
                    session, project_id=fixture.project_id, model_id=fixture.second_model_id, current_user=user,
                    composite_program={"operands": [{**operand, "fact_group_id": str(group)}], "combine": combine},
                )

            _, error = await preview(second_group)
            assert "FactGroup" in error
            if backing == "calculated":
                with patch("src.api._measure_sample._sample_probe", AsyncMock(return_value=("12", None))):
                    assert await preview(fixture.fact_group_id) == ("12", None)

            with pytest.raises(HTTPException, match="no longer in its fact group"):
                await create(str(second_group))
            await session.rollback()
            created = await create(None)
            assert created.composite_program["operands"][0]["fact_group_id"] == str(fixture.fact_group_id)

        snapshot = await snapshot_model(fixture.second_model_id, session)
        assert {row["name"] for row in snapshot["measures"]} >= {"Combined operand"}
        bundle = await export_project(
            fixture.project_id, session, tenant_slug="phase1-source",
            sections={"connections", "conformed_dimensions", "cross_model_recipes"},
        )
        for model_snapshot in bundle["models"]:
            model_snapshot["model"]["slug"] = model_snapshot["model"]["slug"].replace("-", "_")
        bundle["project"]["slug"] = f"phase1_operand_{uuid.uuid4().hex[:10]}"
        result = await import_project(bundle, session, mode="create", actor="phase1-import-test")
        await session.commit()
        combined = (await session.execute(
            select(Measure)
            .join(Model, Model.id == Measure.model_id)
            .where(Model.project_id == uuid.UUID(result["project_id"]), Measure.name == "Combined operand")
        )).scalar_one()
        assert combined.semantic_program_id is not None


@pytest.mark.asyncio
async def test_calculated_comparison_publishes_with_the_current_base_definition(_migrated_db):
    from shared.model_snapshot.preflight import validate_snapshot_variant_eligibility

    factory, _schema = _migrated_db
    async with factory() as session:
        f = await _seed_declarations(session, with_shared_calculation=False)
        day, hierarchy = uuid.uuid4(), uuid.uuid4()
        async with model_write_lock_exempt(session, "test: calendar and measure inputs"):
            session.add_all([
                ModelColumn(id=day, model_table_id=f.table_id, column_name="sale_date", data_type="date"),
                ModelColumn(model_table_id=f.table_id, column_name="cost", data_type="numeric"),
                HierarchyDefinition(id=hierarchy, model_id=f.model_id, name="Calendar", type="explicit",
                                    dimension_kind="time", date_config={"source_attribute_id": str(day)}),
            ])
            await session.flush()
            session.add(Dimension(model_id=f.model_id, name="Sale date", source_column_id=day))
            session.add(HierarchyLevel(hierarchy_id=hierarchy, name="Year", ordinal=0, time_unit="year",
                                       key_attribute_id=day, key_attribute_source="physical_column"))
            revenue = await session.get(Measure, f.measure_id)
            revenue.date_dimension_column_id = day
            await session.commit()

    async def tenant_db(_tenant):
        async with factory() as session:
            yield session

    user = SimpleNamespace(tenant_id="phase1-test")

    async def create(**fields):
        return await create_measure(f.project_id, f.model_id, MeasureCreate(**fields), current_user=user)

    with patch("src.api.measures.get_tenant_db", tenant_db):
        await create(name="Cost", source_table_id=f.table_id, source_column_name="cost",
                     date_dimension_column_id=day)
        margin = await create(
            name="Margin", measure_type="calculated", calc_agg_mode="expression_as_written",
            expression='measure("Revenue") - measure("Cost")', date_dimension_column_id=day,
        )
        comparison = await create(
            name="Margin_prior_year", measure_type="standard", variant_kind="prior_year",
            variant_of_measure_id=margin.id, default_agg="sum", data_type="numeric",
        )
        formula = 'safe_div(measure("Revenue") - measure("Cost"), measure("Revenue"))'
        await update_measure(f.project_id, f.model_id, margin.id, MeasureUpdate(expression=formula), current_user=user)

    async with factory() as check:
        snapshot = await snapshot_model(f.model_id, check)
        await validate_snapshot_variant_eligibility(snapshot, action="published")
        rows = {row["id"]: row for row in snapshot["measures"]}
        variant = rows[str(comparison.id)]
        assert variant["variant_of_measure_id"] == str(margin.id)
        assert variant.get("expression") is None and variant.get("calc_agg_mode") is None
        assert rows[variant["variant_of_measure_id"]]["expression"] == formula
