FROM python:3.13-slim AS builder

WORKDIR /app

RUN pip install "uv==0.9.28" --no-cache-dir

COPY services/agent-service/pyproject.toml /app/pyproject.toml
COPY services/agent-service/uv.lock /app/uv.lock
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-install-project

# Bug-10014: source edits must reuse the installed dependency layer.
COPY shared/ /app/shared/
COPY services/agent-service/config/ /app/config/
COPY shared-ui/src/utils/chartPalettes.json /app/config/chartPalettes.json
COPY services/agent-service/src/ /app/src/

# Bug-9960: shared tenant-readiness code is copied into this image, so prove the
# production venv can import its Alembic dependency and resolve the shipped head.
RUN PYTHONPATH=/app /app/.venv/bin/python -c \
    "from shared.db.tenant_readiness import required_tenant_revision; assert required_tenant_revision()"

# Source-only export: closed modules removed; native compilation is not required.


# ── runtime stage ──
FROM python:3.13-slim

# Security: the python:3.x-slim base lags Debian security updates (it still ships
# perl-base 5.40.1-6 while trixie carries 5.40.1-6+deb13u1). Nothing here installs
# perl, so a rebuild alone never picks the fix up. Apply the available upgrades in
# the runtime stage so inherited base-layer CVEs do not reach a release artifact.
RUN apt-get update && apt-get upgrade -y && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY --from=builder /app/.venv /app/.venv
COPY --from=builder /app/shared /app/shared
COPY --from=builder /app/config /app/config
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

# In-flight requests (including open answer streams) get the shutdown grace
# (shared/config/shutdown_budget.py); `exec` keeps uvicorn as PID 1.
CMD ["sh", "-c", "python -m shared.config.shutdown_budget --check; exec uvicorn src.main:app --host 0.0.0.0 --port 8000 --workers 1 --timeout-graceful-shutdown \"$(python -m shared.config.shutdown_budget 2>/dev/null || echo 30)\""]
