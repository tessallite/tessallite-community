"""External catalog import — one-time metadata retrieve from DataHub,
OpenMetadata, or Alation into a Tessallite model.

POST /projects/{project_id}/import/catalog

Bug-7288: the outbound HTTPS call to the external catalog API is a sanctioned
metadata-only exception to the gateway-only traffic pattern (tenant-admin
only, no row data, no source SQL, SSRF-safe client). See "Sanctioned
exception: external catalog metadata import" in
docs/architecture/architecture_cross-cutting-contracts.md. It must not grow
into a data path.
"""
from __future__ import annotations

from datetime import datetime, timezone
import uuid as _uuid
from typing import Any
from urllib.parse import urlparse
from uuid import UUID

import httpcore
import httpx
from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlglot import exp
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from shared.audit.logger import audit_required
from shared.auth.middleware import CurrentUser, require_tenant_admin
from shared.config.settings import get_settings
from shared.connector_qualify import is_date_anchor_type
from shared.db.models import Model, ModelColumn, Project, ProjectConnection
from shared.db.session import get_tenant_db
from shared.importers.import_warnings import (
    ImportWarningResponse,
    extend_known_import_warnings,
    make_import_warning,
)
from shared.model_snapshot.importer import prepare_snapshot_for_import
from shared.db.model_write_lock_guard import model_write_lock_exempt
from shared.model_snapshot.rehydrator import rehydrate_into_live
from src.api.personas import seed_technical_persona
from shared.model_snapshot.slug_utils import (
    insert_model_with_slug_retry,
    resolve_slug_collision,
    slugify as _shared_slugify,
)
from src.licensing_guard import enforce_demo_source_locked, enforce_import_model_cap
from shared.model_defaults import DEFAULT_INCLUDE_ALL_MEASURES
from shared.type_family import parse_scalar_type
from shared.webhooks.ssrf import is_blocked_host, ssrf_safe_transport
from src.api._catalog_reply import catalog_tables

router = APIRouter()


def _validate_catalog_url(url: str) -> str:
    parsed = urlparse(url)
    if parsed.scheme not in ("https", "http"):
        raise ValueError(f"Catalog URL must use http(s), got {parsed.scheme!r}")
    # Bug-5937: every caller of this function goes on to send an
    # Authorization token (DataHub/OpenMetadata/Alation) to `url`. Plain
    # `http://` would put that token on the wire in cleartext, observable
    # or tamperable by any network intermediary. Require HTTPS by default;
    # CATALOG_IMPORT_ALLOW_HTTP is an explicit, off-by-default operator
    # opt-in for self-hosted deployments with a genuinely unencrypted
    # internal catalog service. SSRF host/IP checks below still apply
    # either way — this flag only affects the transport-encryption gate.
    if parsed.scheme == "http" and not get_settings().CATALOG_IMPORT_ALLOW_HTTP:
        raise ValueError(
            "Catalog URL must use https:// (the request sends your API "
            "token as a bearer header). Set CATALOG_IMPORT_ALLOW_HTTP=true "
            "on the model-service to allow http:// for a trusted internal "
            "catalog service."
        )
    hostname = parsed.hostname or ""
    if not hostname:
        raise ValueError("Catalog URL has no hostname")
    if parsed.username is not None or "?" in url or "#" in url or parsed.port == 0:
        raise ValueError("Use a catalog base URL without credentials, query or fragment")
    if is_blocked_host(hostname):
        raise ValueError(f"Catalog URL host {hostname!r} is not allowed")
    return url


def _ssrf_safe_client(api_url: str, timeout: float = 60.0) -> httpx.AsyncClient:
    """Use a dedicated pool for one request to an exact operator-approved base."""
    base = _validate_catalog_url(api_url).rstrip("/")
    approved = any(
        base == entry.strip().rstrip("/")
        for entry in get_settings().CATALOG_IMPORT_PRIVATE_URLS.split(",")
    )
    return httpx.AsyncClient(
        timeout=timeout,
        transport=ssrf_safe_transport(allow_private=approved),
        follow_redirects=False,
    )


class CatalogImportRequest(BaseModel):
    catalog_type: str  # "datahub" | "openmetadata" | "alation"
    api_url: str
    api_token: str
    dataset_filter: str | None = None
    model_name: str | None = Field(default=None, max_length=Model.__table__.c.display_name.type.length)


class CatalogImportResponse(BaseModel):
    models_created: int
    model_names: list[str]
    tables_imported: int
    dimensions_imported: int
    measures_imported: int
    # Bug-10265: structured, catalogue-coded warnings (as dbt/Cube/YAML import).
    warnings: list[ImportWarningResponse]


# Bug-6301: one catalog request returns at most this many tables. The import
# reports when a catalog answered with a full page, so a larger catalog is not
# silently cut short.
_CATALOG_PAGE_LIMIT = 200


def _truncation_warnings(returned: int) -> list[ImportWarningResponse]:
    """A ``catalog_import.results_truncated`` warning when a page was full."""
    warnings: list[ImportWarningResponse] = []
    if returned >= _CATALOG_PAGE_LIMIT:
        warnings.append(make_import_warning(
            code="catalog_import.results_truncated",
            params={"limit": _CATALOG_PAGE_LIMIT},
            detail=(
                f"The catalog returned {returned} tables, the request limit; "
                "more tables may exist."
            ),
        ))
    return warnings


async def _fetch_datahub(
    api_url: str, api_token: str, dataset_filter: str | None,
) -> tuple[list[dict], list[ImportWarningResponse]]:
    """Fetch dataset metadata from DataHub's GraphQL API."""
    headers = {"Authorization": f"Bearer {api_token}"}
    # F-020-20: pass the dataset filter as a GraphQL variable, not via string
    # interpolation. Quotes/braces in the filter previously corrupted the query.
    query = """
    query Search($q: String!, $count: Int!) {
      search(input: {type: DATASET, query: $q, start: 0, count: $count}) {
        searchResults {
          entity {
            ... on Dataset {
              name
              properties { description }
              editableSchemaMetadata { editableSchemaFieldInfo { fieldPath description } }
              schemaMetadata {
                fields { fieldPath nativeDataType description }
              }
              editableProperties { description }
            }
          }
        }
      }
    }
    """

    async with _ssrf_safe_client(api_url) as client:
        resp = await client.post(
            f"{api_url.rstrip('/')}/api/graphql",
            json={
                "query": query,
                "variables": {"q": dataset_filter or "*", "count": _CATALOG_PAGE_LIMIT},
            },
            headers=headers,
        )
    tables = catalog_tables(resp, "DataHub")
    return tables, _truncation_warnings(len(tables))


async def _fetch_openmetadata(
    api_url: str, api_token: str, dataset_filter: str | None,
) -> tuple[list[dict], list[ImportWarningResponse]]:
    """Fetch table metadata from OpenMetadata's REST API."""
    headers = {"Authorization": f"Bearer {api_token}"}

    async with _ssrf_safe_client(api_url) as client:
        params: dict[str, Any] = {"limit": _CATALOG_PAGE_LIMIT}
        if dataset_filter:
            params["database"] = dataset_filter
        resp = await client.get(
            f"{api_url.rstrip('/')}/api/v1/tables",
            params=params,
            headers=headers,
        )
    tables = catalog_tables(resp, "OpenMetadata")
    return tables, _truncation_warnings(len(tables))


async def _fetch_alation(
    api_url: str, api_token: str, dataset_filter: str | None,
) -> tuple[list[dict], list[ImportWarningResponse]]:
    """Fetch table metadata from Alation's REST API."""
    headers = {"Token": api_token}

    params: dict[str, Any] = {"limit": _CATALOG_PAGE_LIMIT}
    if dataset_filter:
        params["name__icontains"] = dataset_filter

    async with _ssrf_safe_client(api_url) as client:
        resp = await client.get(
            f"{api_url.rstrip('/')}/integration/v2/table/",
            params=params,
            headers=headers,
        )
    tables = catalog_tables(resp, "Alation")
    return tables, _truncation_warnings(len(tables))


_FETCHERS = {
    "datahub": _fetch_datahub,
    "openmetadata": _fetch_openmetadata,
    "alation": _fetch_alation,
}


def _catalog_to_bundle(
    tables: list[dict], model_id: str, model_slug: str, model_display_name: str,
) -> tuple[dict[str, Any], int, int, int]:
    """Convert fetched catalog tables into a per-model snapshot (v2).

    F-020-04: the bundle must match the contract ``rehydrate_into_live``
    consumes — ``schema_version`` on the snapshot, a ``data_sources`` entry
    (placeholder source, ``project_connection_id`` injected by the endpoint),
    and ``data_type``-normalised columns. The previous shape used a
    ``"sources"`` key (never read) and omitted ``schema_version``, so every
    call raised ``SnapshotSchemaError`` → HTTP 500.
    """
    source_id = str(_uuid.uuid4())
    bundle_tables = []
    bundle_columns = []
    bundle_dimensions = []

    aliases: set[str] = set()
    dimension_names: set[str] = set()
    for tbl in tables:
        table_id = str(_uuid.uuid4())
        alias = resolve_slug_collision(_slugify(tbl["name"]), aliases)
        aliases.add(alias)
        bundle_tables.append({
            "id": table_id,
            "model_id": model_id,
            "source_id": source_id,
            "physical_name": tbl.get("physical_name", tbl["name"]),
            "alias": alias,
            "display_name": tbl["name"],
            "description": tbl.get("description", "") or None,
            # F-020-23: default to a documented table_type (fact | dim_aggregate
            # | dim_detail) rather than the undocumented "unclassified" value.
            "table_type": "dim_detail",
        })

        for field in tbl.get("fields", []):
            col_id = str(_uuid.uuid4())
            raw_type = (field.get("data_type") or "string").strip()
            if len(raw_type) > ModelColumn.__table__.c.data_type.type.length:
                raise HTTPException(status_code=502, detail="Received an invalid catalog response")
            # Keep native precision and connector-dependent declarations until binding.
            scalar = parse_scalar_type(raw_type)
            if raw_type.casefold() == "rowversion" or (
                scalar and scalar.this in (
                    exp.DataType.REAL_TYPES | exp.DataType.INTEGER_TYPES
                    | (exp.DataType.TEMPORAL_TYPES - {exp.DType.INTERVAL})
                    | {exp.DType.TIME, exp.DType.TIMETZ}
                )
            ):
                data_type = "date" if raw_type.casefold() == "date" else raw_type
            else:
                data_type = "string"
            dimension = f"{alias}_{field['name']}"[:255]
            if dimension.casefold() in dimension_names:
                dimension = resolve_slug_collision(_slugify(dimension), dimension_names)
            dimension_names.add(dimension.casefold())
            bundle_columns.append({
                "id": col_id,
                "model_table_id": table_id,
                "column_name": field["name"],
                "data_type": data_type,
            })

            # Catalog metadata supplies column types. Fact roles and
            # aggregations require a modelling decision after import.
            bundle_dimensions.append({
                "id": str(_uuid.uuid4()),
                "model_id": model_id,
                "name": dimension,
                "display_name": field["name"].replace("_", " ").title()[:255],
                "description": field.get("description", "") or None,
                "source_column_id": col_id,
                "is_time_dim": is_date_anchor_type(data_type),
            })

    snapshot: dict[str, Any] = {
        "schema_version": 2,
        "model_id": model_id,
        "model": {
            "id": model_id,
            "slug": model_slug,
            "display_name": model_display_name,
            "description": None,
            "refresh_strategy": "manual",
            "max_aggregates": 20,
            "aggregations_enabled": True,
            "include_all_measures": DEFAULT_INCLUDE_ALL_MEASURES,
        },
        "tables": bundle_tables,
        "columns": bundle_columns,
        "joins": [],
        "dimensions": bundle_dimensions,
        "measures": [],
        "hierarchies": [],
        "personas": [{
            "id": str(_uuid.uuid4()),
            "model_id": model_id,
            "slug": "everyone",
            "name": "Everyone",
            "description": "Default persona — full access",
        }],
        "user_defined_attributes": [],
        "uda_column_refs": [],
        "aggregates": [],
        "data_sources": [{
            "id": source_id,
            "model_id": model_id,
            "source_type": "import_placeholder",
            "display_name": "Catalog Import Source",
            "config": {},
        }],
        "data_targets": [],
    }

    bundle: dict[str, Any] = {
        "schema_version": 1,
        "export_format": "tessallite-project/v1",
        "models": [snapshot],
    }
    return bundle, len(bundle_tables), len(bundle_dimensions), 0


def _slugify(name: str) -> str:
    """Slugify and bound to the 64-char column (F-020-20).

    Bug-7622: delegate to the shared BI-safe generator so digit-leading and
    symbol-only catalog names (e.g. a table named ``123_orders`` or ``$$$``)
    produce a valid slug rather than one that trips validate_bi_safe_slug and
    500s the catalog import endpoint.
    """
    return _shared_slugify(name, fallback="catalog_model", separator="_")


def _description_provenance(snapshot: dict[str, Any], source: str, imported_at: str) -> list[dict[str, str]]:
    """Describe only non-empty catalog descriptions applied to the draft."""
    return [
        {
            "object_type": object_type,
            "object_id": item["id"],
            "object_name": item[name_key],
            "property": "description",
            "source": source,
            "imported_at": imported_at,
        }
        for section, object_type, name_key in (
            ("tables", "table", "display_name"),
            ("dimensions", "dimension", "name"),
            ("measures", "measure", "name"),
        )
        for item in snapshot[section]
        if item.get("description")
    ]


@router.post(
    "/projects/{project_id}/import/catalog",
    response_model=CatalogImportResponse,
    tags=["catalog-import"],
)
async def import_from_catalog(
    project_id: UUID,
    body: CatalogImportRequest,
    current_user: CurrentUser = Depends(require_tenant_admin),
) -> CatalogImportResponse:
    await enforce_demo_source_locked(current_user.tenant_id)

    fetcher = _FETCHERS.get(body.catalog_type)
    if not fetcher:
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported catalog type: {body.catalog_type}. "
            f"Supported: {', '.join(_FETCHERS)}",
        )

    # Bug-5268: translate URL validation errors and network failures into
    # user-facing 4xx/502 responses instead of letting them propagate as 500s.
    warnings: list[ImportWarningResponse] = []
    try:
        tables, fetch_warnings = await fetcher(body.api_url, body.api_token, body.dataset_filter)
    except (ValueError, httpx.InvalidURL) as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Invalid catalog URL. Check the scheme, host and port.",
        ) from exc
    except (httpcore.TimeoutException, httpx.TimeoutException) as exc:
        raise HTTPException(status_code=504, detail="Catalog request timed out") from exc
    except (httpcore.NetworkError, httpcore.ProtocolError, httpcore.ProxyError,
            httpcore.UnsupportedProtocol, httpx.HTTPError) as exc:
        raise HTTPException(status_code=502, detail="Could not retrieve catalog metadata") from exc
    extend_known_import_warnings(warnings, fetch_warnings)
    if not tables:
        warnings.append(make_import_warning(
            code="catalog_import.no_tables_found",
            params={},
            detail="No tables found in catalog",
        ))
        return CatalogImportResponse(
            models_created=0,
            model_names=[],
            tables_imported=0,
            dimensions_imported=0,
            measures_imported=0,
            warnings=warnings,
        )

    model_slug = _slugify(body.model_name or f"catalog-{body.catalog_type}")
    model_display = body.model_name or f"Catalog Import ({body.catalog_type.title()})"

    model_id = str(_uuid.uuid4())
    bundle, tbl_count, dim_count, meas_count = _catalog_to_bundle(
        tables, model_id, model_slug, model_display,
    )

    for table in bundle["models"][0]["tables"]:
        if table["alias"] != _slugify(table["display_name"]):
            warnings.append(make_import_warning(
                code="catalog_import.alias_collision",
                params={"table": table["physical_name"], "alias": table["alias"]},
                detail=f"Assigned {table['alias']} to {table['physical_name']} to avoid a duplicate alias.",
            ))

    async for db in get_tenant_db(current_user.tenant_id):
        project = await db.get(Project, project_id)
        if project is None:
            raise HTTPException(status_code=404, detail="Project not found")

        # Bug-7468: enforce the licensed model cap BEFORE creating the model.
        from sqlalchemy import func as sa_func

        async def _count_models() -> int:
            r = await db.execute(select(sa_func.count()).select_from(Model))
            return int(r.scalar() or 0)

        # Bug-6567: pass db so imports and direct creates serialise via
        # the same advisory lock, preventing concurrent cap bypass.
        await enforce_import_model_cap(1, _count_models, db=db)

        # Bug-7307: always create a clearly unconfigured placeholder
        # connection for imported models instead of silently binding to an
        # arbitrary existing project connection.  See dbt_import.py for the
        # full rationale.
        from shared.security.credential_crypto import encrypt_json
        placeholder_conn = ProjectConnection(
            project_id=project_id,
            display_name="(catalog import — configure me)",
            connection_type="postgresql",
            encrypted_credentials=encrypt_json({}),
            config={"unconfigured": True, "import_placeholder": True},
        )
        db.add(placeholder_conn)
        await db.flush()
        default_conn_id = str(placeholder_conn.id)
        warnings.append(make_import_warning(
            code="catalog_import.connection_placeholder_created",
            params={},
            detail=(
                "Created an unconfigured placeholder connection for imported "
                "models. Configure it with real credentials and rebind data "
                "sources before querying."
            ),
        ))

        model_snap = bundle["models"][0]
        slug = model_snap["model"]["slug"]

        for ds in model_snap.get("data_sources", []):
            if not ds.get("project_connection_id"):
                ds["project_connection_id"] = default_conn_id

        existing_q = await db.execute(
            select(Model.slug).where(Model.project_id == project_id)
        )
        existing_slugs = {r[0] for r in existing_q.all()}

        new_model_id = _uuid.uuid4()
        rewritten, _missing = prepare_snapshot_for_import(
            model_snap, new_model_id=new_model_id,
        )
        rewritten.setdefault("model", {})
        rewritten["model"]["display_name"] = model_display

        # Bug-5561: use the shared slug utility (50-attempt, SAVEPOINT-safe)
        # instead of the private 5-attempt retry loop.
        try:
            new_model, candidate = await insert_model_with_slug_retry(
                db,
                project_id=project_id,
                base_slug=slug,
                existing_slugs=existing_slugs,
                display_name=model_display,
                new_model_id=new_model_id,
            )
        except IntegrityError:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Could not allocate a unique model slug after retries",
            )
        except ValueError as exc:
            # Bug-7622: validate_bi_safe_slug (inside insert_model_with_slug_retry)
            # raises ValueError for a non-BI-safe slug. Surface it as a clean 422
            # like the YAML/project import path, never an uncaught 500.
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"Invalid model slug for imported catalog model: {exc}",
            ) from exc
        rewritten["model"]["slug"] = candidate

        # Bug-7982 R7: DELIBERATE non-holder. This rehydrates into a model created in THIS transaction, so no other writer can reference it yet and there is nothing to serialise against. Declared explicitly so the runtime write guard does not report (and thereby drown out) a benign wholesale rebuild.
        async with model_write_lock_exempt(
            db, "import: wholesale rebuild into a model created in this transaction"
        ):
            await rehydrate_into_live(
                new_model_id,
                rewritten,
                db,
                actor=current_user.email or current_user.user_id,
                force_aggregate_pending=True,
                force_pocket_stale=True,
                preserve_destination_seed=True,
                import_warnings=warnings,
            )
        imported_at = datetime.now(timezone.utc).isoformat()
        new_model.catalog_import_provenance = _description_provenance(
            rewritten, body.catalog_type, imported_at,
        )
        # Bug-6138: importer-created models bypass create_model, so seed the
        # canonical Technical persona here too (idempotent).
        await seed_technical_persona(db, new_model_id)
        # The record names the catalogue the definition was read from; the
        # caller's token is never recorded.
        await audit_required(
            db, action="model.import", severity="warn",
            actor_email=current_user.email or current_user.user_id,
            target_type="model", target_id=new_model_id, target_name=model_display,
            detail={
                "project_id": str(project_id),
                "format": "catalog",
                "catalog_type": body.catalog_type,
                "catalog_host": urlparse(body.api_url).hostname,
            },
        )
        await db.commit()

        return CatalogImportResponse(
            models_created=1,
            model_names=[candidate],
            tables_imported=tbl_count,
            dimensions_imported=dim_count,
            measures_imported=meas_count,
            warnings=warnings,
        )
