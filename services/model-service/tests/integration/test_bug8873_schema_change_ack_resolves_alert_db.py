"""Bug-8873: the Builder's Schema Changes acknowledge resolves the linked alert.

Schema-drift remediation raises a ModelAlert tied to the event
(``related_object_type="schema_change_event"``). The tenant-admin drift route
resolved that alert on acknowledge; the Builder's model-scoped route only set
the event's timestamp, so the model-health alert stayed open after the modeller
had acknowledged the change. Both routes now share one acknowledgement.

Real PostgreSQL: the alert lookup is a query, so a mocked session that returns
an alert whatever is asked cannot show that the RIGHT alert is closed.
"""
from __future__ import annotations

import uuid

import pytest
from sqlalchemy import select

from tests.integration.test_versioning_consistency_db import (
    _DB_URL,
    _isolated_schema,
    _seed_model,
)

pytestmark = [pytest.mark.integration]


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
async def test_builder_acknowledge_resolves_only_the_linked_open_alert(tenant_schema_pool):
    from shared.db.models import ModelAlert, SchemaChangeEvent
    from src.api.schema_changes import _acknowledge_schema_change

    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        async with factory() as s:
            model_id = await _seed_model(s)
            event = SchemaChangeEvent(
                id=uuid.uuid4(), model_id=model_id, table_name="orders",
                change_type="column_removed", is_breaking=True,
                detail={"column_name": "region"},
            )
            other = SchemaChangeEvent(
                id=uuid.uuid4(), model_id=model_id, table_name="orders",
                change_type="column_removed", is_breaking=True,
                detail={"column_name": "amount"},
            )
            s.add_all([event, other])
            await s.flush()
            linked = ModelAlert(
                id=uuid.uuid4(), model_id=model_id, severity="error",
                category="schema_drift", title="Column removed: region",
                related_object_type="schema_change_event", related_object_id=event.id,
            )
            unrelated = ModelAlert(
                id=uuid.uuid4(), model_id=model_id, severity="error",
                category="schema_drift", title="Column removed: amount",
                related_object_type="schema_change_event", related_object_id=other.id,
            )
            s.add_all([linked, unrelated])
            await s.commit()
            event_id, linked_id, unrelated_id = event.id, linked.id, unrelated.id

        async with factory() as s:
            await _acknowledge_schema_change(s, model_id, event_id)

        async with factory() as s:
            rows = {
                row.id: row.resolved_at
                for row in (await s.execute(select(ModelAlert))).scalars()
            }
            acked = (await s.get(SchemaChangeEvent, event_id)).acknowledged_at
        assert acked is not None
        assert rows[linked_id] is not None, "the acknowledged event's alert stays open"
        assert rows[unrelated_id] is None, "another event's alert must not be resolved"
