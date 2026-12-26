---
title: "Monitoring Stack (Prometheus & Grafana)"
audience: system-admin
area: system-admin
updated: 2026-12-17
---

## What this covers

How to deploy, configure, and extend the optional Prometheus + Grafana monitoring stack that provides real-time observability into every Tessallite service. This page explains the architecture, what data is collected, how the dashboard is organised, and how to add your own metrics and panels. It also explains the separate host collector for raw runtime logs.

---

## Which installations include it

The monitoring stack is part of the Tessallite source workspace: it runs beside the development stack built from `tessallite/infra/` and joins that stack's `tessallite_net` network. **The Community release bundle does not include it.** A Community installation has no `monitoring/` directory, and its services sit on the bundle's own Compose network (named after the installation's Compose project), which this stack does not join, so Prometheus from this stack cannot reach a Community installation's services.

To check a Community installation, run `./healthcheck.sh` in the bundle directory after install and on a schedule, and read a service's log with `docker logs`. The bundle's `README.md` ("Day-2 operations") describes both.

---

## Overview

The Tessallite source workspace includes an optional monitoring stack that runs as a completely separate Docker Compose project. It is not required to run the platform and can be started or stopped independently without affecting any Tessallite service.

The stack consists of three containers:

| Container | Image | Purpose |
|---|---|---|
| **prometheus** | `prom/prometheus:v2.51.0` | Scrapes `/metrics` from every service every 15 seconds, stores time-series data for up to 15 days |
| **grafana** | `grafana/grafana:10.4.0` | Visualises metrics through a pre-built dashboard with 23 panels including section headings and three raw-log panels |
| **nginx-exporter** | `nginx/nginx-prometheus-exporter:1.1` | Translates the frontend's nginx `stub_status` into Prometheus-format metrics |

All three containers live in the `monitoring/` directory at the workspace root, separate from the main `tessallite/infra/` Docker Compose stack.

---

## How it connects to Tessallite

Both stacks share a Docker network called `tessallite_net`. This allows Prometheus (running in the monitoring stack) to reach every Tessallite service by container name, even though they are managed by different Docker Compose projects.

The main stack and the monitoring deploy script can each create the shared network.

---

## Deploying the monitoring stack

### Prerequisites

Install Docker with Compose v2, Node.js and Python 3. Generate the local Tessallite certificates before starting monitoring. The launchers locate `tessallite-local-ca.crt` using the certificate settings in `tessallite/.env` so Prometheus can verify a gateway that uses HTTPS. Either stack can start first. Both must be running to verify the dashboard.

### Steps

1. Set `TESSALLITE_METRICS_TOKEN` in `tessallite/.env` before deploying the product. Use a strong, single-line ASCII token without whitespace. Keep both environment files and the generated token file private.
2. If the product is already installed, recreate its services whenever you change the metrics settings. Close Excel first to avoid disconnecting the add-in. From the workspace root run `bash deploy/fast-rebuild-deploy/fast-deploy.sh --force-recreate` in Bash or `deploy\fast-rebuild-deploy\fast-deploy.bat --force-recreate` in Windows Command Prompt.
3. From the workspace root run `cd monitoring`. If `monitoring/.env` does not exist, run `cp .env.example .env` in Bash or `copy .env.example .env` in Windows Command Prompt.
4. In `monitoring/.env`, set `PROMETHEUS_BEARER_TOKEN` to the same token. Set a separate, strong `GRAFANA_ADMIN_PASSWORD` for the Grafana administrator. Prometheus uses only the bearer token for backend scrapes.
5. Run `bash deploy.sh` on Linux, macOS or Git Bash, or `deploy.bat` in Windows Command Prompt. Repeat after changing the monitoring token or `GATEWAY_XMLA_TLS_ENABLED`, because the launcher reads from `tessallite/.env` whether the gateway uses HTTPS. The launcher writes `monitoring/bearer_token` before starting monitoring. If this fails, check that the path is writable and is neither a directory nor a symbolic link.
6. After a scrape interval (15 seconds), open `http://127.0.0.1:9090/targets`. Check that all six backend targets and the frontend exporter show UP. HTTP 401 means the backend rejected the scrape. Check both tokens and repeat the deployment steps after correcting them.
7. Sign in as `admin` at `http://127.0.0.1:3001` with the Grafana password. Check Service Status and Service Uptime. Backend tiles show scrape availability. The frontend also requires the exporter to reach nginx.

### Isolated local monitoring only

Metrics access is denied by default. Only on an isolated private local network may you leave both tokens empty and set `TESSALLITE_METRICS_ALLOW_ANONYMOUS=true` in `tessallite/.env`. Apply changes as above. Anyone with access to the ports can then see model names and usage. A configured product token always takes precedence.

### Teardown

```bash
bash teardown.sh              # stop and remove data
bash teardown.sh --keep-data  # stop but preserve Prometheus and Grafana volumes
```

---

## What data is collected

### Scraped services

Prometheus scrapes metrics from all seven Tessallite services:

| Service | Port | Metrics source |
|---|---|---|
| model-service | 8001 | `prometheus-client` Python library via FastAPI middleware |
| query-router | 8000 | `prometheus-client` Python library via FastAPI middleware |
| optimizer | 8002 | `prometheus-client` Python library via FastAPI middleware |
| scheduler | 8003 | `prometheus-client` Python library via FastAPI middleware |
| agent-service | 8004 | `prometheus-client` Python library via FastAPI middleware |
| gateway | 8080 | `prometheus-client` Python library via FastAPI middleware |
| frontend | nginx-exporter (9113) | nginx `stub_status` translated by the exporter sidecar |

### Platform metrics

Backend services expose these metrics through their authenticated metrics endpoints.

| Metric | Type | Labels | Description |
|---|---|---|---|
| `tessallite_webhook_dead_letters_total` | Counter | none | Committed entries into both webhook queues. Agent retries and successful resolution do not change this cumulative count. |
| `tessallite_http_requests_total` | Counter | service, method, path, status | Total HTTP requests handled |
| `tessallite_http_request_duration_seconds` | Histogram | service, method, path | Request latency in seconds |
| `tessallite_gateway_jdbc_connect_duration_seconds` | Histogram | — | JDBC connection setup (TLS, sign-in, model check) up to the point the client can send queries |
| `tessallite_gateway_jdbc_query_duration_seconds` | Histogram | — | JDBC query time after sign-in, from the first message of a query to its completion, including any catalogue refresh |

### Query routing metrics

The query-router emits these after every query execution:

| Metric | Type | Labels | Description |
|---|---|---|---|
| `tessallite_query_router_queries_total` | Counter | routed_to | Queries routed to source, aggregate, or pocket |

### Model-level usage metrics

The query-router tracks per-model analytics:

| Metric | Type | Labels | Description |
|---|---|---|---|
| `tessallite_model_queries_total` | Counter | tenant, project, model_name, protocol, route_type | Query volume per model |
| `tessallite_model_query_errors_total` | Counter | tenant, project, model_name, error_type | Failed queries per model |
| `tessallite_model_query_duration_seconds` | Histogram | tenant, project, model_name | Query execution time per model |
| `tessallite_model_bytes_processed_total` | Counter | tenant, project, model_name | Bytes scanned per model |
| `tessallite_model_rows_returned_total` | Counter | tenant, project, model_name | Rows returned per model |

### Aggregate refresh metrics

The scheduler emits these on every refresh run (full or incremental):

| Metric | Type | Labels | Description |
|---|---|---|---|
| `tessallite_refresh_runs_total` | Counter | status | Completed vs failed refreshes |
| `tessallite_refresh_run_duration_seconds` | Histogram | mode | Refresh duration (full or incremental) |

### Frontend (nginx) metrics

The frontend allows `/stub_status` from loopback and the local Compose bridge. Other deployments default to loopback only. To select the exporter address or monitoring subnet, set `NGINX_MONITORING_CIDR` on the frontend to that address or CIDR range.

The nginx-exporter translates nginx's `stub_status` into standard metrics:

| Metric | Type | Description |
|---|---|---|
| `nginx_connections_active` | Gauge | Current active client connections |
| `nginx_connections_accepted` | Counter | Total accepted connections |
| `nginx_connections_handled` | Counter | Total handled connections |
| `nginx_http_requests_total` | Counter | Total HTTP requests served |

### Raw runtime logs

The optional host collector reads Docker output for the selected Compose project
and sends bounded, redacted batches through the existing system-admin API. It
covers stdout and stderr for the eight configured services:

`model-service`, `query-router`, `gateway`, `scheduler`, `optimizer`,
`agent-service`, `frontend` (nginx), and `postgres`.

This is a Docker Compose host process. It includes container startup and
subprocess output, does not collect browser developer-console messages, and does
not claim a Kubernetes collector. It uses the existing system-admin login and
does not add an application Docker-socket mount or a new credential scheme. See
the raw runtime log collector runbook in the source workspace at `deploy/system-logs/README.md`
for protected environment, Linux systemd and Windows Scheduled Task setup.
The standard Helm chart keeps `systemLogs.enabled=false` because it does not
provide a Kubernetes collector; Docker Compose keeps the host collector enabled.

Raw records are stored in `tess_system.system_logs` and are visible only to
system administrators. The UI provides server-side message/logger/instance
search, service/severity/time filters, stable **Load older** paging, live
five-second polling that pauses while browsing older rows (Resume returns to the latest page), row details and a confirmed expired-record
purge.

The raw-log metrics have bounded labels and expose accepted events by service
and level, write failures, truncated reads, collector heartbeat age, enablement,
latest error timestamp and purged rows. The scheduler independently measures
relation bytes and estimated rows every 60 seconds and after each hourly purge;
the storage panel and alert use that scheduler target. A stale or missing
measurement is shown as no current value. No message, user identity or event
UUID is a metric label.

---

## Dashboard sections

The Grafana dashboard is organised into three collapsible sections with four filter variables at the top: **Service**, **Tenant**, **Project**, and **Model**. Selecting a tenant narrows the project dropdown, and selecting a project narrows the model dropdown. Three raw runtime-log panels sit alongside those sections.

### Service Health

| Panel | What it shows |
|---|---|
| Service Status | Live UP/DOWN tiles for all seven services |
| Service Uptime | Availability over time (1 = up, 0 = down) |
| Scrape Duration | How long Prometheus takes to collect from each target |
| Request Rate per Service | HTTP requests per second |
| Error Rate per Service | 5xx errors per second |
| Service Latency p95 | 95th percentile response time per service |
| Service Latency p50 | Median response time per service |

### Query Routing and Aggregates

| Panel | What it shows |
|---|---|
| Query Routing Distribution | Rate of queries routed to source, aggregate, or pocket |
| Refresh Run Duration p95 | 95th percentile refresh time (full vs incremental) |
| Refresh Run Completions | Rate of completed vs failed refreshes |

### Model Health and Usage

| Panel | What it shows |
|---|---|
| Queries per Model | Query throughput broken down by model |
| Model Query Latency p95 | 95th percentile query execution time per model |
| Protocol Distribution | SQL vs DAX query volume (pie chart) |
| Route Distribution by Model | Source/aggregate/pocket split (pie chart) |
| Model Query Errors | Failed query rate per model by error type |
| Data Scanned per Model | Bytes processed rate per model |
| Rows Returned per Model | Result volume rate per model |

### Raw runtime logs

| Panel | What it shows |
|---|---|
| Runtime logs by service and level | Accepted raw-log event rate grouped by bounded service and severity labels |
| Runtime log storage | Current PostgreSQL relation size for `tess_system.system_logs` from the scheduler observer; no value when stale or missing |
| Seconds since log collector reported | Age of the collector heartbeat |

---

## Raw runtime log retention

`SYSTEM_LOG_RETENTION_DAYS` is the application `.env` setting. It defaults to
30 days; `0` disables expiry. The scheduler runs the shared purge hourly in
5,000-row batches for up to 15 minutes per run. **System Admin → System logs →
Purge expired** uses the same cutoff, removes only rows older than it, shows the
cutoff and asks for confirmation. A manual purge can stop early if time runs out
or records are locked. The result shows how many deletions were committed.
If incomplete, retry later or wait for scheduled cleanup. Deleting rows lets
PostgreSQL reuse space; it
does not promise an immediate reduction in database file size.

Only `tess_system.system_logs` is covered. `tess_system.system_audit_events`,
tenant `audit_events` and tenant `query_logs` have separate meanings and are
not removed by this operation.

The raw-log alert rules cover a recent error, storage above 512 MiB for ten
minutes, a stale or missing scheduler storage measurement (even when collection is disabled), a missing collector
heartbeat and truncated or failed collection. They are Prometheus rules only;
this repository has no Alertmanager route or contact point, so a firing rule
does not prove external notification delivery.

---

## Adding custom metrics

Shared HTTP metrics are defined in `tessallite/shared/metrics.py` using the Python `prometheus-client` library. To add a new metric:

1. **Define the metric** in `shared/metrics.py`:

   ```python
   MY_COUNTER = Counter(
       "tessallite_my_counter_total",
       "Description of what this counts",
       ["label_a", "label_b"],
   )
   ```

2. **Instrument your code** in the relevant service:

   ```python
   from shared.metrics import MY_COUNTER

   MY_COUNTER.labels(label_a="value", label_b="value").inc()
   ```

3. **Rebuild the development stack** from the repository root to include the new code:

   ```bash
   bash deploy/fast-rebuild-deploy/fast-deploy.sh
   ```

The new metric will appear automatically on the service's `/metrics` endpoint. Prometheus will begin scraping it on the next 15-second cycle. No Prometheus configuration changes are needed.

---

## Adding a Grafana panel

1. Open Grafana at http://127.0.0.1:3001 and sign in.
2. Navigate to the **Tessallite Platform Overview** dashboard.
3. Click **Edit** (pencil icon) and then **Add panel**.
4. Write a PromQL query referencing your metric, for example:

   ```
   sum by (label_a) (rate(tessallite_my_counter_total[5m]))
   ```

5. Save the dashboard.

To make the panel permanent (survives container restarts), export the dashboard JSON and save it to `monitoring/grafana/tessallite-dashboard.json`. Grafana's file provisioner reloads it every 30 seconds.

---

## Adding a new scrape target

If you add a new service to the Tessallite stack:

1. Add a `PrometheusMiddleware` and `/metrics` endpoint to the service (see any existing service's `main.py` for the pattern).
2. Add a scrape job to `monitoring/prometheus.yml`:

   ```yaml
   - job_name: my-new-service
     bearer_token_file: /etc/prometheus/bearer_token
     static_configs:
       - targets: ["my-new-service:8000"]
   ```

3. Find the Prometheus container with `docker ps`, then reload its configuration with `docker kill --signal HUP CONTAINER`.

---

## Data retention

Prometheus retains time-series data for **15 days** by default (configured via `--storage.tsdb.retention.time=15d` in `docker-compose.yml`). To change this, edit the Prometheus command arguments and restart.

---

## Frequently asked questions

**Do I need the monitoring stack to run Tessallite?**
No. The monitoring stack is entirely optional. Tessallite operates normally without it. The services always expose `/metrics` endpoints regardless of whether anything scrapes them.

**Will stopping the monitoring stack affect Tessallite?**
No. The monitoring containers are independent. Stopping them has zero impact on the platform.

**Where is monitoring data stored?**
Prometheus data is in the `monitoring_prometheus_data` Docker volume. Grafana configuration and any manual dashboard changes are in `monitoring_grafana_data`. Both are preserved across container restarts. Use `teardown.sh --keep-data` to stop without deleting them.

**Can I use this in production?**
Yes. The setup is production-ready for small to medium deployments. For high-availability production environments, consider external Prometheus (e.g., Grafana Cloud, Datadog, or a managed Prometheus service) and point it at the same `/metrics` endpoints.

---

## Related

- [Architecture Overview](architecture-overview.md)
- [Service Reference](service-reference.md)
- [Deploy Locally](deploy-local.md)
- [System Configuration](system-configuration.md)

---

<- [Upgrade](upgrade.md) | [Home](../index.md) | [JDBC Connection Guide →](../integrations/jdbc-connection-guide.md)
