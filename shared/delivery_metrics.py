"""Count delivery failures at the transaction that records them.

Ordinary webhook and alert deliveries go through these mapped rows and publish
on SQLAlchemy commit. Agent webhook queue entries share ``WEBHOOK_DEAD_LETTERS``
and publish from the agent dispatcher's persistence and reconciliation boundary.
Only two counts live on the transaction, never tenant or destination data.
Rollback discards them. Each process exports its own totals until restart.
"""
from prometheus_client import Counter
from sqlalchemy import event, inspect
from sqlalchemy.orm import Session, object_session

from shared.db.models import NotificationDelivery, WebhookDelivery


WEBHOOK_DEAD_LETTERS = Counter(
    "tessallite_webhook_dead_letters_total", "Webhook deliveries entering the dead-letter queue",
)
ALERT_FAILURES = Counter(
    "tessallite_alert_failures_total", "Alert deliveries recorded as failed",
)


@event.listens_for(WebhookDelivery, "after_insert")
@event.listens_for(WebhookDelivery, "after_update")
@event.listens_for(NotificationDelivery, "after_insert")
def _record_failure(mapper, connection, delivery):
    status = inspect(delivery).attrs.status.history.added
    if isinstance(delivery, WebhookDelivery):
        if "dlq" not in status:
            return
        counter = WEBHOOK_DEAD_LETTERS
    else:
        if "failed" not in status:
            return
        counter = ALERT_FAILURES

    session = object_session(delivery)
    transaction = session.get_nested_transaction() or session.get_transaction()
    _accumulate(transaction, counter, 1)


def _accumulate(transaction, counter, count):
    if not hasattr(transaction, "_delivery_failures"):
        transaction._delivery_failures = {}
    counts = transaction._delivery_failures
    counts[counter] = counts.get(counter, 0) + count


@event.listens_for(Session, "after_commit")
def _publish_failures(session):
    transaction = session.get_nested_transaction() or session.get_transaction()
    for counter, count in getattr(transaction, "_delivery_failures", {}).items():
        if transaction.nested:
            _accumulate(transaction.parent, counter, count)
        else:
            counter.inc(count)
