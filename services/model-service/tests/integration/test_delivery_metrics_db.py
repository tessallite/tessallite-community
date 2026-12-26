"""Delivery metrics follow committed changes in the tenant ledger."""
import pytest
from prometheus_client import REGISTRY

from shared.db.models import NotificationDelivery, WebhookDelivery, WebhookEndpoint
from tests.integration.test_versioning_consistency_db import _DB_URL, _isolated_schema


def _counts():
    return (
        REGISTRY.get_sample_value("tessallite_webhook_dead_letters_total"),
        REGISTRY.get_sample_value("tessallite_alert_failures_total"),
    )


@pytest.mark.integration
@pytest.mark.skipif(not _DB_URL, reason="requires PostgreSQL")
@pytest.mark.asyncio
async def test_delivery_counters_follow_committed_outcomes(tenant_schema_pool):
    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema), factory() as db:
        dead, failed = _counts()
        endpoint = WebhookEndpoint(name="receiver", url="https://example.invalid")
        db.add(endpoint)
        await db.flush()

        def webhook(status):
            return WebhookDelivery(endpoint_id=endpoint.id, event_type="refresh", status=status)

        def notification(status):
            return NotificationDelivery(channel_type="email", event_type="refresh", status=status)

        retry = webhook("pending")
        db.add_all([retry, webhook("dlq"), notification("sent")])
        async with db.begin_nested():
            db.add(notification("failed"))
        assert _counts() == (dead, failed)
        await db.commit()
        assert _counts() == (dead + 1, failed + 1)

        retry.status = "dlq"
        await db.commit()
        retry.error_message = "updated details"
        await db.commit()
        db.add_all([webhook("dlq"), notification("failed")])
        await db.flush()
        await db.rollback()
        assert _counts() == (dead + 2, failed + 1)
