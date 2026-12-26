"""Entity translations API — CRUD, export/import, bootstrap, coverage for i18n."""
from __future__ import annotations

import csv
import io
import json
import logging
from collections import Counter
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, UploadFile, File
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from sqlalchemy import func, select, delete
from sqlalchemy.dialects.postgresql import insert as pg_insert

from src.api.audit import _csv_safe
from src.auth.middleware import CurrentUser, enforce_model_scope, forbid_embed_user, get_current_user
from src.auth.rbac import require_role
from src.api._field_surface import catalogue_snapshot, catalogue_surface, requested_query_scope
from src.api._model_lock import acquire_model_definition_lock
from shared.db.models import (
    Dimension,
    EntityTranslation,
    GlossaryEntry,
    Measure,
    Model,
)
from shared.db.session import get_tenant_db
from shared.db.transaction_release import release_task_sessions
from shared.deploy_resolver_core import index_snapshot_rows
from shared.config.bootstrap import system_snapshot_get
from shared.config.settings import get_settings
from shared.semantic.published_glossary import published_entries, published_translations
from src.api._scope import ensure_model_in_project

logger = logging.getLogger(__name__)
router = APIRouter(tags=["translations"])

SUPPORTED_LOCALES = {"en", "ar", "fr", "es", "de", "pt", "zh", "ja"}
_settings = get_settings()


def resolve_locale(
    accept_language: str | None = Header(None, alias="Accept-Language"),
) -> str:
    """Parse Accept-Language header and return best matching supported locale."""
    if not accept_language:
        return "en"
    candidates: list[tuple[str, float]] = []
    for part in accept_language.split(","):
        part = part.strip()
        if not part:
            continue
        if ";q=" in part:
            tag, q_str = part.split(";q=", 1)
            try:
                q = float(q_str.strip())
            except ValueError:
                q = 0.0
        else:
            tag = part
            q = 1.0
        candidates.append((tag.strip().lower(), q))
    candidates.sort(key=lambda x: x[1], reverse=True)
    for tag, _ in candidates:
        base = tag.split("-")[0]
        if base in SUPPORTED_LOCALES:
            return base
        if tag in SUPPORTED_LOCALES:
            return tag
    return "en"
SUPPORTED_ENTITY_TYPES = {"glossary_entry", "measure", "dimension", "model"}
SUPPORTED_FIELD_NAMES = {
    "dimension": {"display_name", "description"},
    "measure": {"display_name", "description"},
    "glossary_entry": {"term", "definition"},
    "model": {"display_name", "description"},
}


class TranslationCreate(BaseModel):
    entity_type: str
    entity_id: UUID
    field_name: str
    locale: str
    translated_text: str
    source: str = "user"


class TranslationResponse(BaseModel):
    id: UUID
    model_id: UUID
    entity_type: str
    entity_id: UUID
    field_name: str
    locale: str
    translated_text: str
    source: str


class TranslationBulkRequest(BaseModel):
    translations: list[TranslationCreate]


class TranslationBulkResponse(BaseModel):
    translations: list[TranslationResponse]
    skipped: int
    errors: list[str]


async def _verify_model_in_project(db, model_id: UUID, project_id: UUID) -> None:
    try:
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
    except HTTPException as exc:
        if exc.status_code != 404:
            raise
        raise HTTPException(status_code=404, detail="Model not found in project") from exc


_ENTITY_TYPE_MODEL_CLASS = {
    "dimension": Dimension,
    "measure": Measure,
    # "glossary_entry" is NOT here — it needs an extra superseded_by check
    # (see _validate_translation_target's dedicated branch below).
}


async def _validate_translation_target(
    db, model_id: UUID, entity_type: str, entity_id: UUID,
) -> bool:
    """True when *entity_id* refers to a live entity of *entity_type*
    scoped to *model_id*, i.e. a valid target for ``EntityTranslation``.

    Bug-5981 (F-029-02): ``EntityTranslation.entity_id`` is a polymorphic
    soft reference with no database foreign key — create/bulk/import
    previously validated only the ``entity_type``/``locale`` enum strings,
    never that ``entity_id`` actually resolves. An orphan translation
    (typo'd id, id from a different model, id of a since-deleted entity)
    silently inflates translation coverage while never rendering anywhere
    (``useModelTranslations.ts`` matches by exact entity id). Call this
    from every write path before persisting a translation row.
    """
    if entity_type == "model":
        # A model translates its own display_name/description; the
        # convention is entity_id == the model itself.
        return entity_id == model_id
    if entity_type == "glossary_entry":
        # Bug-5981 review round 1 (M3): translation_coverage's numerator
        # and denominator both exclude superseded glossary entries
        # (superseded_by IS NOT NULL) — a superseded entry is being
        # actively replaced and its own text is no longer live. Accepting
        # a translation for one here would create exactly the write/read
        # asymmetry this bug is about: accepted at write time, never
        # counted or rendered.
        row = await db.get(GlossaryEntry, entity_id)
        return (
            row is not None
            and row.model_id == model_id
            and row.superseded_by is None
        )
    model_class = _ENTITY_TYPE_MODEL_CLASS.get(entity_type)
    if model_class is None:
        return False
    row = await db.get(model_class, entity_id)
    return row is not None and row.model_id == model_id


def _validate_translation_field(entity_type: str, field_name: str) -> bool:
    return field_name in SUPPORTED_FIELD_NAMES.get(entity_type, set())


def _source_fields(kind, row):
    if kind == "glossary_entry":
        fields = {"term": row.get("term"), "definition": row.get("definition")}
    else:
        fields = {"display_name": row.get("display_name") or row.get("name"),
                  "description": row.get("description")}
    return {(kind, str(row["id"]), field): text for field, text in fields.items() if text}


async def _draft_sources(db, model_id):
    sources = {}
    for kind, entity in _ENTITY_TYPE_MODEL_CLASS.items():
        rows = await db.execute(
            select(entity.id, entity.name, entity.display_name, entity.description)
            .where(entity.model_id == model_id)
        )
        for row in rows.all():
            sources.update(_source_fields(kind, row._mapping))
    entries = await db.execute(
        select(GlossaryEntry.id, GlossaryEntry.term, GlossaryEntry.definition)
        .where(GlossaryEntry.model_id == model_id, GlossaryEntry.superseded_by.is_(None))
    )
    for row in entries.all():
        sources.update(_source_fields("glossary_entry", row._mapping))
    models = await db.execute(
        select(Model.id, Model.display_name, Model.description).where(Model.id == model_id)
    )
    for row in models.all():
        sources.update(_source_fields("model", row._mapping))
    return sources


async def _published_translations(
    db, model_id: UUID, surface: dict, *, filter_dimension_ids: list[UUID] | None = None,
):
    catalogue = await catalogue_snapshot(db, model_id, "entity_translations", surface)
    targets = {
        kind: set(surface[family]) & index_snapshot_rows(catalogue.snapshot, family).keys()
        for kind, family in (
            ("dimension", "dimensions"), ("measure", "measures"), ("column", "columns"),
        )
    }
    available = {(kind, target_id) for kind, ids in targets.items() for target_id in ids}
    entries = index_snapshot_rows(catalogue.snapshot, "glossary_entries")
    glossary_ids = {str(entry["id"]) for entry in published_entries(entries.values(), available)}
    sources = {}
    for kind, family in (("dimension", "dimensions"), ("measure", "measures")):
        indexed = index_snapshot_rows(catalogue.snapshot, family)
        for target in targets[kind]:
            sources.update(_source_fields(kind, indexed[target]))
    for target in glossary_ids:
        sources.update(_source_fields("glossary_entry", entries[target]))
    sources.update(_source_fields("model", {**(catalogue.snapshot.get("model") or {}), "id": model_id}))
    targets.update({"glossary_entry": glossary_ids, "model": {str(model_id)}})
    retained_filters = set(surface.get("filter_dimensions", ())).intersection(
        map(str, filter_dimension_ids or ()),
    )
    return [
        TranslationResponse.model_validate(row)
        for row in published_translations(catalogue.rows.values())
        if str(row.get("model_id")) == str(model_id)
        and (
            str(row.get("entity_id")) in targets.get(row.get("entity_type"), ())
            or (row.get("entity_type") == "dimension" and row.get("field_name") == "display_name"
                and str(row.get("entity_id")) in retained_filters)
        )
    ], sources


async def _translation_rows(
    db, current_user, project_id, model_id, persona_id, query_scope,
    *, locale=None, entity_type=None, entity_id=None, deployed_only=False, filter_dimension_ids=None,
):
    surface = await catalogue_surface(
        db, current_user, project_id, model_id, persona_id=persona_id,
        deployed_only=deployed_only, query_scope=query_scope,
    )
    if surface is not None:
        rows, _ = await _published_translations(db, model_id, surface, filter_dimension_ids=filter_dimension_ids)
        return [
            row for row in rows
            if (not locale or row.locale == locale)
            and (not entity_type or row.entity_type == entity_type)
            and (not entity_id or row.entity_id == entity_id)
        ]
    q = select(EntityTranslation).where(EntityTranslation.model_id == model_id)
    if locale:
        q = q.where(EntityTranslation.locale == locale)
    if entity_type:
        q = q.where(EntityTranslation.entity_type == entity_type)
    if entity_id:
        q = q.where(EntityTranslation.entity_id == entity_id)
    return (await db.execute(q)).scalars().all()


@router.get(
    "/projects/{project_id}/models/{model_id}/translations",
    response_model=list[TranslationResponse],
    dependencies=[require_role("viewer")],
)
async def list_translations(
    project_id: UUID,
    model_id: UUID,
    locale: str | None = None,
    entity_type: str | None = None,
    entity_id: UUID | None = None,
    current_user: CurrentUser = Depends(get_current_user),
    persona_id: UUID | None = None,
    deployed_only: Annotated[bool, Query()] = False,
    filter_dimension_ids: Annotated[list[UUID] | None, Query(alias="filter_dimension_id")] = None,
    query_scope: Annotated[dict | None, Depends(requested_query_scope)] = None,
) -> list[TranslationResponse]:
    enforce_model_scope(current_user, str(model_id), project_id=str(project_id))
    if deployed_only and not query_scope:
        raise HTTPException(status_code=422, detail="Deployed translations require a deployed query scope")
    if filter_dimension_ids and not (deployed_only and query_scope):
        raise HTTPException(status_code=422, detail="Filter fields require a deployed query scope")
    async for db in get_tenant_db(current_user.tenant_id):
        await _verify_model_in_project(db, model_id, project_id)
        rows = await _translation_rows(
            db, current_user, project_id, model_id, persona_id, query_scope,
            locale=locale, entity_type=entity_type, entity_id=entity_id,
            deployed_only=deployed_only, filter_dimension_ids=filter_dimension_ids,
        )
        return [
            TranslationResponse(
                id=r.id,
                model_id=r.model_id,
                entity_type=r.entity_type,
                entity_id=r.entity_id,
                field_name=r.field_name,
                locale=r.locale,
                translated_text=r.translated_text,
                source=r.source,
            )
            for r in rows
        ]
    raise HTTPException(status_code=500, detail="DB session exhausted")


@router.post(
    "/projects/{project_id}/models/{model_id}/translations",
    response_model=TranslationResponse,
    status_code=201,
    dependencies=[require_role("modeler")],
)
async def create_translation(
    project_id: UUID,
    model_id: UUID,
    body: TranslationCreate,
    current_user: CurrentUser = Depends(get_current_user),
) -> TranslationResponse:
    if body.locale not in SUPPORTED_LOCALES:
        raise HTTPException(status_code=400, detail=f"Unsupported locale: {body.locale}")
    if body.entity_type not in SUPPORTED_ENTITY_TYPES:
        raise HTTPException(status_code=400, detail=f"Unsupported entity type: {body.entity_type}")
    if not _validate_translation_field(body.entity_type, body.field_name):
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported field for {body.entity_type}: {body.field_name}",
        )

    async for db in get_tenant_db(current_user.tenant_id):
        await _verify_model_in_project(db, model_id, project_id)
        # Bug-7982 finding 7 then 3: auth before lock; EntityTranslation is
        # snapshot-owned (truncate-reinserted on revert).
        await acquire_model_definition_lock(db, model_id)  # Bug-7982 cross-family lock
        # Bug-5981: reject an orphan entity_id before it can ever be
        # persisted — see _validate_translation_target for why.
        if not await _validate_translation_target(db, model_id, body.entity_type, body.entity_id):
            raise HTTPException(
                status_code=400,
                detail=(
                    f"No {body.entity_type} with id {body.entity_id} exists "
                    "on this model; cannot create a translation for it."
                ),
            )
        existing = await db.execute(
            select(EntityTranslation).where(
                EntityTranslation.model_id == model_id,
                EntityTranslation.entity_type == body.entity_type,
                EntityTranslation.entity_id == body.entity_id,
                EntityTranslation.field_name == body.field_name,
                EntityTranslation.locale == body.locale,
            )
        )
        row = existing.scalar_one_or_none()
        if row:
            row.translated_text = body.translated_text
            row.source = body.source
            await db.commit()
            await db.refresh(row)
            return TranslationResponse(
                id=row.id,
                model_id=row.model_id,
                entity_type=row.entity_type,
                entity_id=row.entity_id,
                field_name=row.field_name,
                locale=row.locale,
                translated_text=row.translated_text,
                source=row.source,
            )

        t = EntityTranslation(
            model_id=model_id,
            entity_type=body.entity_type,
            entity_id=body.entity_id,
            field_name=body.field_name,
            locale=body.locale,
            translated_text=body.translated_text,
            source=body.source,
        )
        db.add(t)
        await db.commit()
        await db.refresh(t)
        return TranslationResponse(
            id=t.id,
            model_id=t.model_id,
            entity_type=t.entity_type,
            entity_id=t.entity_id,
            field_name=t.field_name,
            locale=t.locale,
            translated_text=t.translated_text,
            source=t.source,
        )
    raise HTTPException(status_code=500, detail="DB session exhausted")


async def _upsert_rows(db, model_id, items, errors):
    results = []
    for label, item in items:
        if item.locale not in SUPPORTED_LOCALES:
            errors.append(f"{label} unsupported locale: {item.locale}")
        elif item.entity_type not in SUPPORTED_ENTITY_TYPES:
            errors.append(f"{label} unsupported entity type: {item.entity_type}")
        elif not _validate_translation_field(item.entity_type, item.field_name):
            errors.append(f"{label} unsupported field for {item.entity_type}: {item.field_name}")
        elif len(item.source) > EntityTranslation.source.type.length or any(
            "\0" in value for value in (item.source, item.translated_text)
        ):
            errors.append(f"{label} invalid source or translated text")
        elif not await _validate_translation_target(db, model_id, item.entity_type, item.entity_id):
            errors.append(f"{label} no {item.entity_type} with id {item.entity_id} exists on this model")
        else:
            stmt = pg_insert(EntityTranslation).values(model_id=model_id, **item.model_dump())
            stmt = stmt.on_conflict_do_update(
                constraint="uq_entity_translation",
                set_={"translated_text": item.translated_text, "source": item.source,
                      "updated_at": func.now()},
            ).returning(EntityTranslation)
            row = (await db.execute(stmt.execution_options(populate_existing=True))).scalar_one()
            results.append(TranslationResponse.model_validate(row, from_attributes=True))
    await db.commit()
    return results


@router.post(
    "/projects/{project_id}/models/{model_id}/translations/bulk",
    response_model=TranslationBulkResponse,
    status_code=201,
    dependencies=[require_role("modeler")],
)
async def bulk_upsert_translations(
    project_id: UUID,
    model_id: UUID,
    body: TranslationBulkRequest,
    current_user: CurrentUser = Depends(get_current_user),
) -> TranslationBulkResponse:
    _check_row_limit(len(body.translations))
    async for db in get_tenant_db(current_user.tenant_id):
        await _verify_model_in_project(db, model_id, project_id)
        await acquire_model_definition_lock(db, model_id)
        errors = []
        items = ((f"[{idx}]", item) for idx, item in enumerate(body.translations))
        results = await _upsert_rows(db, model_id, items, errors)
        return TranslationBulkResponse(translations=results, skipped=len(errors), errors=errors)
    raise HTTPException(status_code=500, detail="DB session exhausted")


@router.delete(
    "/projects/{project_id}/models/{model_id}/translations/{translation_id}",
    status_code=204,
    dependencies=[require_role("modeler")],
)
async def delete_translation(
    project_id: UUID,
    model_id: UUID,
    translation_id: UUID,
    current_user: CurrentUser = Depends(get_current_user),
) -> None:
    async for db in get_tenant_db(current_user.tenant_id):
        await _verify_model_in_project(db, model_id, project_id)
        await acquire_model_definition_lock(db, model_id)  # Bug-7982 cross-family lock
        result = await db.execute(
            delete(EntityTranslation).where(
                EntityTranslation.id == translation_id,
                EntityTranslation.model_id == model_id,
            )
        )
        if result.rowcount == 0:
            raise HTTPException(status_code=404, detail="Translation not found")
        await db.commit()
        return
    raise HTTPException(status_code=500, detail="DB session exhausted")


# ---------------------------------------------------------------------------
# Export
# ---------------------------------------------------------------------------

def _export_cell(value):
    # Double literal leading quotes to distinguish them from formula guards.
    if isinstance(value, str) and value.startswith("'"):
        return "'" + value
    return _csv_safe(value)


def _import_cell(value):
    if value.startswith("'") and _export_cell(value[1:]) == value:
        return value[1:]
    return value


@router.get(
    "/projects/{project_id}/models/{model_id}/translations/export",
    dependencies=[require_role("viewer")],
)
async def export_translations(
    project_id: UUID,
    model_id: UUID,
    locale: str | None = None,
    format: str = "csv",
    current_user: CurrentUser = Depends(get_current_user),
    persona_id: UUID | None = None,
    query_scope: Annotated[dict | None, Depends(requested_query_scope)] = None,
):
    """Export translations as CSV or JSON."""
    enforce_model_scope(current_user, str(model_id), project_id=str(project_id))
    async for db in get_tenant_db(current_user.tenant_id):
        await _verify_model_in_project(db, model_id, project_id)
        rows = await _translation_rows(
            db, current_user, project_id, model_id, persona_id, query_scope, locale=locale,
        )

        if format == "json":
            data = [
                {
                    "entity_type": r.entity_type,
                    "entity_id": str(r.entity_id),
                    "field_name": r.field_name,
                    "locale": r.locale,
                    "translated_text": r.translated_text,
                    "source": r.source,
                }
                for r in rows
            ]
            body = json.dumps(data, indent=2, ensure_ascii=False)
            return StreamingResponse(
                io.BytesIO(body.encode("utf-8")),
                media_type="application/json",
                headers={
                    "Content-Disposition": f'attachment; filename="translations_{model_id}.json"'
                },
            )

        buf = io.StringIO()
        buf.write("\ufeff")  # Without this mark Excel misreads accented text.
        writer = csv.writer(buf)
        writer.writerow(
            ["entity_type", "entity_id", "field_name", "locale", "translated_text", "source"]
        )
        for r in rows:
            writer.writerow(
                [_export_cell(cell) for cell in (
                    r.entity_type, r.entity_id, r.field_name, r.locale, r.translated_text, r.source
                )]
            )
        csv_bytes = buf.getvalue().encode("utf-8")
        return StreamingResponse(
            io.BytesIO(csv_bytes),
            media_type="text/csv",
            headers={
                "Content-Disposition": f'attachment; filename="translations_{model_id}.csv"'
            },
        )
    raise HTTPException(status_code=500, detail="DB session exhausted")


# ---------------------------------------------------------------------------
# Import
# ---------------------------------------------------------------------------

class TranslationImportResponse(BaseModel):
    imported: int
    skipped: int
    errors: list[str]


def _check_row_limit(count):
    if count > _settings.TRANSLATION_IMPORT_MAX_ROWS:
        raise HTTPException(413, f"Translation limit is {_settings.TRANSLATION_IMPORT_MAX_ROWS} rows")


def _parse_upload(text, is_json):
    required = {name for name, field in TranslationCreate.model_fields.items() if field.is_required()}
    if is_json:
        rows = json.loads(text)
        if not isinstance(rows, list):
            raise HTTPException(400, "JSON must be a top-level array of translation objects")
    else:
        rows = csv.DictReader(io.StringIO(text, newline=""), strict=True)
        header = rows.fieldnames or []
        if not required.issubset(header) or len(set(header)) != len(header):
            raise HTTPException(400, f"Expected unique CSV columns including {sorted(required)}")

    items, errors = [], []
    for idx, entry in enumerate(rows):
        _check_row_limit(idx + 1)
        label = f"[{idx}]" if is_json else f"Row {rows.line_num}:"
        if not isinstance(entry, dict):
            errors.append(f"{label} item is not an object")
            continue
        missing = required - entry.keys()
        if missing:
            errors.append(f"{label} missing keys: {sorted(missing)}")
            continue
        values = {"source": "import", **entry}
        invalid = [key for key in TranslationCreate.model_fields if not isinstance(values[key], str)]
        if invalid or None in entry:
            errors.append(f"{label} expected text in {', '.join(invalid)}" if invalid else f"{label} extra cells")
            continue
        try:
            if not is_json:
                for key in ("translated_text", "source"):
                    values[key] = _import_cell(values[key])
            item = TranslationCreate.model_validate(values)
        except ValueError:
            errors.append(f"{label} invalid entity_id or text")
            continue
        items.append((label, item))
    return items, errors


@router.post(
    "/projects/{project_id}/models/{model_id}/translations/import",
    response_model=TranslationImportResponse,
    dependencies=[require_role("modeler")],
)
async def import_translations(
    project_id: UUID,
    model_id: UUID,
    file: UploadFile = File(...),
    current_user: CurrentUser = Depends(get_current_user),
) -> TranslationImportResponse:
    """Import translations from a CSV or JSON file."""
    try:
        text = (await file.read()).decode("utf-8-sig")
        items, errors = _parse_upload(text, (file.filename or "").lower().endswith(".json"))
    except (csv.Error, RecursionError, ValueError) as exc:
        raise HTTPException(400, "Invalid UTF-8 CSV or JSON file") from exc
    async for db in get_tenant_db(current_user.tenant_id):
        await _verify_model_in_project(db, model_id, project_id)
        if not items:
            return TranslationImportResponse(imported=0, skipped=len(errors), errors=errors)
        await acquire_model_definition_lock(db, model_id)
        results = await _upsert_rows(db, model_id, items, errors)
        return TranslationImportResponse(imported=len(results), skipped=len(errors), errors=errors)
    raise HTTPException(status_code=500, detail="DB session exhausted")


# ---------------------------------------------------------------------------
# Coverage
# ---------------------------------------------------------------------------

class TranslatableText(BaseModel):
    entity_type: str
    entity_id: UUID
    field_name: str
    text: str


class TranslationSourcesResponse(BaseModel):
    items: list[TranslatableText]
    # How many texts the AI provider translates in one call.
    draft_batch_size: int


@router.get(
    "/projects/{project_id}/models/{model_id}/translations/sources",
    response_model=TranslationSourcesResponse,
    dependencies=[require_role("modeler")],
)
async def translation_sources(
    project_id: UUID,
    model_id: UUID,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> TranslationSourcesResponse:
    """Every text of the working model that can be translated."""
    async for db in get_tenant_db(current_user.tenant_id):
        await _verify_model_in_project(db, model_id, project_id)
        sources = await _draft_sources(db, model_id)
        return TranslationSourcesResponse(
            items=[
                TranslatableText(entity_type=kind, entity_id=entity_id, field_name=field, text=text)
                for (kind, entity_id, field), text in sources.items()
            ],
            draft_batch_size=system_snapshot_get("optimizer.glossary_batch_size"),
        )
    raise HTTPException(status_code=500, detail="DB session exhausted")


class LocaleCoverage(BaseModel):
    locale: str
    translated: int
    total: int
    percent: float


class CoverageResponse(BaseModel):
    total_translatable: int
    locales: list[LocaleCoverage]


@router.get(
    "/projects/{project_id}/models/{model_id}/translations/coverage",
    response_model=CoverageResponse,
    dependencies=[require_role("viewer")],
)
async def translation_coverage(
    project_id: UUID,
    model_id: UUID,
    current_user: CurrentUser = Depends(get_current_user),
    persona_id: UUID | None = None,
    query_scope: Annotated[dict | None, Depends(requested_query_scope)] = None,
) -> CoverageResponse:
    """Count the reviewed translations of each locale. An AI draft does not count."""
    enforce_model_scope(current_user, str(model_id), project_id=str(project_id))
    async for db in get_tenant_db(current_user.tenant_id):
        await _verify_model_in_project(db, model_id, project_id)
        surface = await catalogue_surface(
            db, current_user, project_id, model_id, persona_id=persona_id, query_scope=query_scope,
        )
        if surface is not None:
            rows, sources = await _published_translations(db, model_id, surface)
        else:
            sources = await _draft_sources(db, model_id)
            rows = (await db.execute(
                select(EntityTranslation.locale, EntityTranslation.entity_type,
                       EntityTranslation.entity_id, EntityTranslation.field_name)
                .where(EntityTranslation.model_id == model_id, EntityTranslation.source != "llm")
            )).all()
        counts = Counter(row.locale for row in rows
                         if (row.entity_type, str(row.entity_id), row.field_name) in sources)
        return _coverage_response(len(sources), counts.items())
    raise HTTPException(status_code=500, detail="DB session exhausted")


def _coverage_response(total, counts) -> CoverageResponse:
    locales = [
        LocaleCoverage(
            locale=locale, translated=count, total=total,
            percent=round(count / total * 100, 1) if total else 0.0,
        )
        for locale, count in counts
    ]
    locales.sort(key=lambda item: item.percent, reverse=True)
    return CoverageResponse(total_translatable=total, locales=locales)


# ---------------------------------------------------------------------------
# Bootstrap (LLM-powered translation generation)
# ---------------------------------------------------------------------------

class TranslationField(BaseModel):
    entity_type: str
    entity_id: UUID
    field_name: str


class BootstrapTranslationsRequest(BaseModel):
    target_locale: str
    # Limits the draft to these texts, so a caller can work through a large
    # model in short requests. All missing texts when omitted.
    fields: list[TranslationField] | None = None


class BootstrapTranslationsResponse(BaseModel):
    proposed: int
    errors: list[str]


@router.post(
    "/projects/{project_id}/models/{model_id}/translations/bootstrap",
    response_model=BootstrapTranslationsResponse,
    dependencies=[require_role("modeler")],
)
async def bootstrap_translations(
    project_id: UUID,
    model_id: UUID,
    body: BootstrapTranslationsRequest,
    request: Request,
    current_user: CurrentUser = Depends(get_current_user),
) -> BootstrapTranslationsResponse:
    """Draft the translations that the target locale lacks with the project's LLM."""
    if body.target_locale not in SUPPORTED_LOCALES:
        raise HTTPException(status_code=400, detail=f"Unsupported locale: {body.target_locale}")
    if body.target_locale == "en":
        raise HTTPException(status_code=400, detail="Cannot bootstrap translations for the base locale")

    locale_names = {
        "ar": "Arabic", "fr": "French", "es": "Spanish",
        "de": "German", "pt": "Portuguese", "zh": "Chinese", "ja": "Japanese",
    }
    target_lang = locale_names.get(body.target_locale, body.target_locale)

    async for db in get_tenant_db(current_user.tenant_id):
        await _verify_model_in_project(db, model_id, project_id)

        existing_q = await db.execute(
            select(
                EntityTranslation.entity_type,
                EntityTranslation.entity_id,
                EntityTranslation.field_name,
            ).where(
                EntityTranslation.model_id == model_id,
                EntityTranslation.locale == body.target_locale,
            )
        )
        existing_keys = {(kind, str(eid), field) for kind, eid, field in existing_q.all()}
        sources = await _draft_sources(db, model_id)
        wanted = None if body.fields is None else {
            (field.entity_type, str(field.entity_id), field.field_name) for field in body.fields
        }
        items = [(key, text) for key, text in sources.items()
                 if key not in existing_keys and (wanted is None or key in wanted)]

        if not items:
            return BootstrapTranslationsResponse(proposed=0, errors=[])

        errors: list[str] = []
        translations: dict[int, str] = {}
        # End our read transaction and any read-only tenant sessions held by dependencies.
        await db.rollback()
        await release_task_sessions()
        try:
            import httpx

            async with httpx.AsyncClient(timeout=600.0) as client:
                resp = await client.post(
                    f"{_settings.OPTIMIZER_URL}/api/v1/optimize/translate",
                    json={
                        "model_id": str(model_id),
                        "target_language": target_lang,
                        "items": [
                            {"index": i, "text": text}
                            for i, (_, text) in enumerate(items)
                        ],
                    },
                    params={"tenant_id": current_user.tenant_id},
                    # Bug-10216: forward the credential authentication selected
                    # (cookie sessions send no Authorization header).
                    headers={"Authorization": f"Bearer {current_user.raw_token}"},
                )
            if resp.is_success:
                data = resp.json()
                if data.get("error"):
                    errors.append(data["error"])
                for entry in data.get("translations", []):
                    if not isinstance(entry, dict):
                        errors.append("Invalid translation result")
                        continue
                    index, text = entry.get("index"), entry.get("translated_text")
                    if type(index) is int and 0 <= index < len(items) and isinstance(text, str) and text and "\0" not in text:
                        translations[index] = text
                    else:
                        errors.append("Invalid translation result")
            elif resp.status_code == 400:
                # The provider configuration needs attention; the optimizer says how.
                errors.append(resp.json()["detail"])
            else:
                logger.error("Translation draft for model %s: optimizer returned %s", model_id, resp.status_code)
                errors.append("The translation service could not answer. Try again.")
        except Exception:
            logger.exception("Bootstrap translations LLM call failed")
            errors.append("The translation service could not answer. Try again.")

        if not errors and len(translations) < len(items):
            errors.append(f"Missing translations for {len(items) - len(translations)} fields")
        if not translations:
            return BootstrapTranslationsResponse(proposed=0, errors=errors)

        # Recheck the source under the write lock. A deploy, revert or manual
        # translation may have completed during the provider call.
        await acquire_model_definition_lock(db, model_id)
        await _verify_model_in_project(db, model_id, project_id)
        current = await _draft_sources(db, model_id)
        proposed = 0
        for idx, text in translations.items():
            key, original = items[idx]
            if current.get(key) != original:
                errors.append(f"[{idx}] source changed during translation")
                continue
            kind, eid, field = key
            stmt = pg_insert(EntityTranslation).values(
                model_id=model_id, entity_type=kind, entity_id=UUID(eid),
                field_name=field, locale=body.target_locale, translated_text=text, source="llm",
            ).on_conflict_do_nothing(constraint="uq_entity_translation").returning(EntityTranslation.id)
            if (await db.execute(stmt)).scalar_one_or_none() is not None:
                proposed += 1
            else:
                errors.append(f"[{idx}] translation already supplied")

        await db.commit()
        return BootstrapTranslationsResponse(proposed=proposed, errors=errors)
    raise HTTPException(status_code=500, detail="DB session exhausted")
