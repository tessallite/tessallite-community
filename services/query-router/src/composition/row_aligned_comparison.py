"""Certify a single source text comparison for each working-table key."""
from dataclasses import replace
from types import SimpleNamespace

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from shared.connection_behaviour import EMPTY_TEXT, POCKET, TEXT, families_that_differ
from shared.connector_qualify import normalize_type_token
from shared.db.runtime import RuntimeDatabaseUnavailable, get_runtime_db
from shared.postgres_collation import PostgresCollation, RUNTIME_COLLATIONS
from shared.schemas.connection_type import normalize_connection_type
from shared.source_introspection import discover_postgres_column_comparisons
from src.composition.row_aligned_contract import validate_program
from src.ir.logical_query import TextKeyComparisonUnavailableError
from src.routing.cross_connection_parity import own_collation_fields, text_column_source


async def certify_row_aligned_comparisons(program, db):
    shape = validate_program(program)
    comparisons = [None] * len(shape.output_keys)
    catalogue = None
    physical_columns = {}
    workarea_profile = None
    for position, key in enumerate(shape.output_keys):
        if shape.output_key_columns[position].sql_type != "TEXT":
            continue
        if catalogue is None:
            try:
                async with get_runtime_db() as runtime:
                    rows = (await runtime.execute(text(RUNTIME_COLLATIONS))).mappings().all()
            except (OSError, SQLAlchemyError) as exc:
                raise RuntimeDatabaseUnavailable("Working-table text comparisons could not be read") from exc
            catalogue = [definition for row in rows
                         if (definition := PostgresCollation.from_catalogue(row)) is not None]
        bindings = []
        sources = {}
        missing_binding = False
        for operand in program.operands:
            if operand.non_conformed:
                continue
            alignment = operand.alignment[position]
            bound = operand.bound
            deployed = bound.deployed_shape
            if not (alignment.key_column_id and alignment.key_column_name and alignment.key_table_id
                    and deployed is not None):
                missing_binding = True
                continue
            endpoint, connection, relation = await text_column_source(db, bound.model, deployed, alignment.key_table_id)
            sources[endpoint.id] = endpoint.display_name
            native_type = deployed.columns_by_id[alignment.key_column_id]["data_type"]
            bindings.append((alignment, bound, connection, relation, native_type))
        if missing_binding or not bindings:
            raise TextKeyComparisonUnavailableError(key.semantic_key, list(sources.values()))

        matches = catalogue
        for alignment, bound, connection, relation, native_type in bindings:
            if normalize_connection_type(connection.connection_type) == "postgresql" and not relation.catalog:
                relation_key = (connection.id, relation.db, relation.name)
                if relation_key not in physical_columns:
                    try:
                        physical_columns[relation_key] = await discover_postgres_column_comparisons(
                            connection, schema=relation.db or None, table=relation.name, tenant_session=db,
                        )
                    except Exception:  # Unavailable catalogue evidence cannot certify the comparison.
                        physical_columns[relation_key] = {}
                source = physical_columns[relation_key].get(alignment.key_column_name)
                matches = [candidate for candidate in matches
                           if source is not None and candidate.definition == source.definition]
            else:
                token = normalize_type_token(native_type)
                fixed_width = token in {"CHAR", "BPCHAR", "NCHAR"} or (
                    token == "CHARACTER" and not native_type.lower().startswith("character varying")
                )
                field = alignment.dimension_name
                binding = SimpleNamespace(source_column_id=alignment.key_column_id)
                if fixed_width or await own_collation_fields(
                    bound, [field], db, connection, field_bindings={field: binding},
                ):
                    matches = []
                    break
                if workarea_profile is None:
                    from src.api.period_parts_execution import _working_area_connection

                    workarea_profile = await _working_area_connection()
                if families_that_differ(connection, workarea_profile, {TEXT, EMPTY_TEXT}, artifact_kind=POCKET):
                    matches = []
                    break
                matches = [candidate for candidate in matches if candidate.name == ("pg_catalog", "default")]
            if not matches:
                break
        if not matches:
            raise TextKeyComparisonUnavailableError(key.semantic_key, list(sources.values()))
        comparisons[position] = matches[0]
    return replace(program, key_comparisons=tuple(comparisons))
