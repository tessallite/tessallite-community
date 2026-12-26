---
title: "Webhooks"
audience: tenant-admin
area: Admin
updated: 2026-12-13
---

# Webhooks

## What this covers

Tessallite can push notifications to external systems when significant events occur — a model is deployed, a user is created, or a setting changes. This page explains the webhook system: which events are available, how to create and manage endpoints, how to verify payload signatures, and how to handle delivery failures.

For access grants, administrator repairs, and revocations, Tessallite queues the
event only after the binding change commits. If the binding commit fails, no
access event is queued.

---

## When to use webhooks

Webhooks are the right tool when an external system needs to react to something that happened inside Tessallite:

- **CI/CD pipelines** that trigger downstream processing when a model is published.
- **Audit systems** that ingest structured events from all platforms.
- **Notification channels** (Slack, Teams, PagerDuty) that alert on destructive actions.
- **Data catalogs** that sync model metadata when it changes.

Webhooks are not the right tool for polling or querying state. Use the REST API for that.

---

## Event types

| Event | Fired when |
|---|---|
| `model.published` | A model is deployed to a version. |
| `model.undeployed` | A model's deploy pointer is cleared. |
| `model.reverted` | A model is reverted to an earlier version. |
| `model.deleted` | A model is permanently deleted. |
| `user.created` | A new user account is created (local, JIT, or SSO). |
| `user.deleted` | A user account is deleted. |
| `settings.changed` | A tenant, project, or model setting is saved. |
| `schema_drift.detected` | The scheduler detects that a source's schema has drifted from the model. |
| `refresh.completed` | An aggregate refresh (scheduled or manual) finishes successfully. |
| `refresh.failed` | An aggregate refresh ends in error. |
| `refresh.sla_breach` | An aggregate's freshness exceeds its configured SLA threshold. |
| `refresh.sla_recovered` | An aggregate that had breached its SLA returns to freshness. |

The `refresh.*` family is the most useful for orchestration: subscribe to `refresh.completed` to trigger a downstream job only after data is fresh, and to `refresh.failed` / `refresh.sla_breach` to alert when it is not. The authoritative list of event names lives in `shared/webhooks/event_types.py`; a subscription can name specific events or use the wildcard `*` to receive all of them.

There is also a `test.ping` event. It is **not** a real platform event — it is sent only when you click **Send test** on an endpoint, so you can confirm connectivity and signature verification without waiting for something to happen.

Each event carries an event type, an event-specific payload and a Unix timestamp in seconds.

---

An orchestrator can request one completion notification for a whole model rebuild batch. It reports how many aggregates were rebuilt, failed, or skipped because another refresh was already running. The destination must be a registered webhook endpoint with a valid signing secret. This optional notification uses the same signed delivery and retry rules as other webhooks.

## Creating an endpoint

1. Navigate to *Admin > Webhooks*.
2. Click **New Endpoint**.
3. Fill in:
   - **Name** — a descriptive label (e.g., "Slack model alerts").
   - **URL** — the HTTPS endpoint that will receive POST requests.
   - **Event filters** — tick the event types this endpoint should receive, or select all.
4. Click **Save**.

Tessallite generates an HMAC-SHA256 signing secret for the endpoint. The secret is shown once on creation and can be rotated later. Copy it before selecting Done. Closing the dialog requires that explicit action. Confirm deletion before removing an endpoint or discarding a failed delivery.

---

## Payload format and signature verification

Each delivery is a `POST` request with a JSON body:

```json
{
  "event_type": "model.published",
  "payload": {
    "model_id": "550e8400-e29b-41d4-a716-446655440000",
    "model_name": "Sales Model",
    "version_id": "63c84500-3a2c-4b59-b819-57fe4dcacdae",
    "actor": "admin@example.com"
  },
  "emitted_at": 1716000000
}
```

The request includes an `X-Tessallite-Signature` header:

```
t=1746105000,v1=5d41402abc4b2a76b9719d911017c592...
```

To verify:

1. Extract the `t` (timestamp) and `v1` (signature) values from the header.
2. Compute `HMAC-SHA256(signing_secret, t + "." + raw_request_body)`.
3. Compare the hex digest to `v1`. If they match, the payload is authentic and untampered.

When Tessallite queues an event, it measures the complete serialized JSON body, including `event_type`, `payload` and `emitted_at`. If the body exceeds 65,536 bytes (64 KiB), Tessallite records the delivery in the dead-letter queue (DLQ) without sending or truncating it.

---

## Delivery and retry

Tessallite makes the first delivery attempt as soon as the event is recorded, without holding up the action that caused it. If that attempt has a retryable failure, the delivery stays **pending** and is retried in the background, up to three more times:

| Attempt | Earliest time after the previous failure |
|---|---|
| 1st | immediate |
| 2nd | 10 seconds |
| 3rd | 60 seconds |
| 4th (final) | 300 seconds |

A delivery is considered successful when the endpoint returns an HTTP 2xx status code. HTTP 4xx responses other than 408 and 429 go straight to the DLQ. Timeouts, 408, 429 and server errors can be retried.

After all retries are exhausted, the delivery moves to the **dead-letter queue** (DLQ).

### When retries are sent

The times in the table are minimum delays after each failure. They do not guarantee delivery at those times.

The scheduler checks pending deliveries at startup and daily at 01:10 UTC by default. A retry becomes eligible after the minimum delay and waits for a sweep that processes it. With daily sweeps, a retry can take about a day and three failed retries can take about three days.

If your receivers must get a missed event quickly, a system administrator can run the sweep more often with the `scheduler.webhook_drain_hour` and `scheduler.webhook_drain_minute` settings in **System Admin → Configuration**. Each holds one cron field. Hour `*` with minute `*` runs the sweep every minute, so even a 10-second delay can extend to the next minute; hour `*` with a fixed minute runs it once an hour. The change takes effect when the scheduler service restarts.

Three things follow for the people who receive your webhooks:

- Build receivers to accept an event that arrives late. An event that could not be delivered at once may arrive a day later.
- Do not treat webhooks as a complete record. An event is saved for delivery just after the change it reports, so a stop or a database failure at that moment can lose the event while the change stays. When every change must be accounted for, read the REST API or the audit log.
- Do not use a webhook as the only signal for something urgent unless the retry sweep is scheduled to match.

Tessallite never sends an unsigned payload. A missing or placeholder signing
secret is a terminal refusal and is written directly to the DLQ without an
HTTP request. If the saved secret or the saved destination address cannot be decrypted,
the payload is still withheld, but the delivery remains **pending** and follows
the same bounded backoff schedule. If that retry budget is exhausted, restore
the credential and use **Retry** from the DLQ. A **Test delivery** is a
one-shot request: a decryption error records a failed test result and does not
schedule an automatic retry.

---

## Managing endpoints

The *Admin > Webhooks* page provides:

- **Endpoint list** — name, URL (domain only, path masked), subscribed event types, active/inactive toggle, and last delivery status.
- **Active toggle** — disable an endpoint without deleting it. Disabled endpoints stop receiving deliveries immediately.
- **Edit** — change the name, URL, or event filters. The URL field starts empty, with the current address (domain only) shown below it: the full address is never shown again after you save it, because it often carries a token. Leave the field empty to keep the current address. **Changing the URL replaces the signing secret.** A secret is a key cut for one particular door: if the endpoint now points somewhere else, whoever runs the old address must not still be holding a working key. Tessallite therefore cuts a new one whenever you save a different URL — and shows it to you straight away, in the same one-time dialog you saw when you created the endpoint. Copy it before you close that dialog and give it to the new receiver: until the new receiver has it, it cannot verify the signature and will reject every delivery. If you close the dialog without copying the value, press **Rotate secret** to cut another one. Changing only the name or the event filters never touches the secret, and no dialog appears. Deliveries that were already waiting in the queue when you saved are not redirected: each one remembers the address it was queued for, so it still goes to the old receiver. The new address applies to events raised from now on.
- **Delete** — permanently remove the endpoint and all its delivery history, including events still waiting for a retry or in the dead-letter queue. The audit log records how many undelivered events were discarded.
- **Test delivery** — send a synthetic `test.ping` event to verify connectivity and signature handling. A chip next to the button reports the outcome: success with the response code, or failure with the server's reason (or the request error if the endpoint could not be reached at all). Clicking Test again clears the previous outcome the moment the new request starts, so a stale result is never left showing during a fresh test.
- **Rotate secret** — generate a new signing secret. **Requires confirmation**, since every event raised after the rotation is signed with the new secret and the old one cannot be recovered: the confirmation dialog names this consequence before you commit. Deliveries already queued when you rotate keep the secret they were queued with, so a receiver still holding the old secret accepts those and rejects everything newer. The new secret is shown once so you can copy it to your receiving system. A delivery in the dead-letter queue that you **Retry** is re-signed with the current secret.

Saving a different endpoint URL invalidates its previous test outcome. A result
from a test still running against the old URL is not shown for the new receiver.
Use **Test delivery** again to verify the new URL after configuring its secret.

### Delivery history

Click an endpoint row to open its delivery history drawer. Each entry shows:

- Timestamp, event type, HTTP status code, and delivery status (`delivered`, `failed`, `pending`, `dlq`).
- For failed deliveries, the error message (timeout, connection refused, non-2xx status).

### Dead-letter queue

The **Dead Letter Queue** tab shows deliveries that exhausted their retries or failed permanently. A failed **Test delivery** carried no event, so it is listed only in the delivery history.

**Do not retry oversized entries.** Manual retry rebuilds the body without checking its size again and can send the oversized event.

- **Retry** (within the limit only) — Try once immediately using the active endpoint’s current URL and signing secret. A retryable failure starts a fresh retry schedule.
- **Delete** — permanently discard the failed delivery.

---

## Best practices

- **Always verify signatures.** Without verification, any system that discovers your endpoint URL can send fake events.
- **Respond quickly.** Return a 2xx within 5 seconds. Do heavy processing asynchronously after acknowledging receipt.
- **Use event filters.** Subscribe only to the events you need. A catch-all endpoint that ignores most events wastes delivery capacity.
- **Monitor the DLQ.** Check the error on each entry before deciding whether to retry.
- **Rotate secrets on team changes.** When someone who knew the signing secret leaves the team, rotate it.

---

## API reference

| Method | Endpoint | Purpose |
|---|---|---|
| GET | `/api/v1/admin/webhooks` | List all endpoints |
| POST | `/api/v1/admin/webhooks` | Create an endpoint |
| PUT | `/api/v1/admin/webhooks/{id}` | Update an endpoint |
| DELETE | `/api/v1/admin/webhooks/{id}` | Delete an endpoint |
| POST | `/api/v1/admin/webhooks/{id}/test` | Send a test event |
| POST | `/api/v1/admin/webhooks/{id}/rotate-secret` | Regenerate signing secret |
| GET | `/api/v1/admin/webhooks/{id}/deliveries` | Delivery history (paginated) |
| GET | `/api/v1/admin/webhooks/dlq` | Dead-letter queue entries |
| POST | `/api/v1/admin/webhooks/dlq/{id}/retry` | Retry a DLQ entry |
| DELETE | `/api/v1/admin/webhooks/dlq/{id}` | Delete a DLQ entry |

All endpoints require `tenant_admin` role.

---

## Related

- [Audit Log](audit-log.md)
- [Workspace Settings](workspace-settings.md)

---

← [SSO Group Mappings](group-mappings.md) | [Home](../index.md) | [Security Audit Trail →](security-audit-trail.md)
