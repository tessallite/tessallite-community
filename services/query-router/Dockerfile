FROM python:3.13-slim AS builder

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
        g++ libsasl2-dev python3-dev unixodbc-dev && \
    rm -rf /var/lib/apt/lists/*

RUN pip install --no-cache-dir "uv==0.9.28"

COPY services/query-router/pyproject.toml /app/pyproject.toml
COPY services/query-router/uv.lock /app/uv.lock
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-install-project

COPY services/query-router/src/ /app/src/

COPY shared/ /app/shared/
# Source-only export: closed modules removed; native compilation is not required.


# Bug-9960: prove the production venv can resolve the shipped Alembic head.
RUN PYTHONPATH=/app /app/.venv/bin/python -c \
    "from shared.db.tenant_readiness import required_tenant_revision; assert required_tenant_revision()"

# ── runtime stage ──
FROM python:3.13-slim

# Security: the python:3.x-slim base lags Debian security updates (it still ships
# perl-base 5.40.1-6 while trixie carries 5.40.1-6+deb13u1). Nothing here installs
# perl, so a rebuild alone never picks the fix up. Apply the available upgrades in
# the runtime stage so inherited base-layer CVEs do not reach a release artifact.
RUN apt-get update && apt-get upgrade -y && rm -rf /var/lib/apt/lists/*

COPY shared/config/install_sqlserver_odbc.sh shared/config/sqlserver_odbc.json /tmp/sqlserver-odbc/
RUN apt-get update && apt-get install -y --no-install-recommends \
        libsasl2-2 unixodbc && \
    sh /tmp/sqlserver-odbc/install_sqlserver_odbc.sh && \
    rm -rf /tmp/sqlserver-odbc /var/lib/apt/lists/*

WORKDIR /app

COPY --from=builder /app/.venv /app/.venv
COPY --from=builder /app/shared /app/shared
COPY --from=builder /app/src /app/src

ENV PATH="/app/.venv/bin:$PATH"
ENV VIRTUAL_ENV="/app/.venv"
ENV PYTHONPATH="/app"

RUN addgroup --system --gid 1001 appgroup && \
    adduser --system --uid 1001 --ingroup appgroup appuser
USER appuser

EXPOSE 8000

# Bug-7759: embed the source-tree commit SHA so release_bundle provenance
# checks (Bug-7483/7495) can verify image-to-source alignment.
ARG GIT_REVISION=""
LABEL org.opencontainers.image.revision=$GIT_REVISION

# uvicorn waits for in-flight requests for the shutdown grace
# (TESSALLITE_SHUTDOWN_GRACE_SECONDS, shared/config/shutdown_budget.py) and then
# runs the lifespan shutdown, which flushes the source pools. Without the flag it
# would wait forever. The fallback applies only if the module cannot be imported.
# `exec` keeps uvicorn as PID 1 so it still receives SIGTERM directly.
CMD ["sh", "-c", "python -m shared.config.shutdown_budget --check; exec uvicorn src.main:app --host 0.0.0.0 --port 8000 --workers 1 --timeout-graceful-shutdown \"$(python -m shared.config.shutdown_budget 2>/dev/null || echo 30)\""]
