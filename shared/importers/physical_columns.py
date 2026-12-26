"""Physical snapshot rows for ecosystem model imports."""
from __future__ import annotations

from typing import Any
from uuid import uuid4


def physical_column_row(table_id: str, name: str, data_type: str) -> dict[str, Any]:
    return {
        "id": str(uuid4()),
        "model_table_id": table_id,
        "column_name": name,
        "data_type": data_type,
    }
