"""Scoped ORM reads for service tests with in-memory rows."""


def scoped_scalar(db, *, default=None, project_id=None):
    """Apply parent filters to entity lookups backed by a fixture's get-by-id rows."""
    from shared.db.models import Model, ModelColumn, ModelTable

    async def scalar(stmt):
        columns = getattr(stmt, "column_descriptions", ())
        if not columns or columns[0].get("entity") is None or columns[0]["expr"] is not columns[0]["entity"]:
            return default
        entity = columns[0]["entity"]
        params = stmt.compile().params
        if "id_1" not in params:
            return default
        row = await db.get(entity, params["id_1"])
        for key, value in params.items():
            if key == "id_1" or row is None:
                continue
            parent = row
            if entity is ModelColumn and key == "project_id_1":
                if project_id is not None:
                    if project_id != value:
                        return None
                    continue
                parent = await db.get(Model, params["model_id_1"])
            if entity is ModelColumn and key == "model_id_1":
                parent = await db.get(ModelTable, row.model_table_id)
            if getattr(parent, key.rsplit("_", 1)[0], None) != value:
                return None
        return row

    return scalar
