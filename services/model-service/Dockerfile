FROM python:3.13-slim AS builder

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
        g++ libsasl2-dev libkrb5-dev python3-dev unixodbc-dev && \
    rm -rf /var/lib/apt/lists/*

RUN pip install "uv==0.9.28" --no-cache-dir

COPY services/model-service/pyproject.toml /app/pyproject.toml
COPY services/model-service/uv.lock /app/uv.lock
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-install-project

# calendar_type="hijri" needs hijri-converter (shared/semantic/calendar_dialects.py
# imports `from hijri_converter import Gregorian`). It is not in uv.lock because
# `shared/` is copied onto the pythonpath rather than installed as a locked package,
# so install it into the synced venv explicitly. Pinned to the 2.x line whose import
# name is `hijri_converter` (3.x renames it to `hijridate`).
RUN --mount=type=cache,target=/root/.cache/uv \
    uv pip install --python /app/.venv/bin/python "hijri-converter==2.3.1"

# tree-sitter 0.21 builds the MDX grammar through distutils; Python 3.13
# supplies that module through setuptools. Match the existing gateway lock.
RUN --mount=type=cache,target=/root/.cache/uv \
    uv pip install --python /app/.venv/bin/python "setuptools==82.0.1"

# Bug-10014: source edits must reuse the installed dependency layer.
COPY shared/ /app/shared/
COPY services/model-service/src/ /app/src/
COPY services/gateway/src/dax/grammars/tree-sitter-mdx/src/ /app/src/dax/grammars/tree-sitter-mdx/src/
RUN PYTHONPATH=/app /app/.venv/bin/python -c \
    "from shared.semantic.ts_mdx_parser import _load_parser; _load_parser()"
COPY services/model-service/entrypoint.sh /app/entrypoint.sh
RUN chmod 755 /app/entrypoint.sh

# Bug-7681: only the development Compose file passes "true". Any other image
# keeps the licence limits, whatever its environment says.
ARG TESSALLITE_DEVELOPMENT_BUILD="false"
RUN if [ "$TESSALLITE_DEVELOPMENT_BUILD" = "true" ]; then \
        sed -i 's/^_DEVELOPMENT_BUILD = False$/_DEVELOPMENT_BUILD = True/' /app/src/licensing_guard.py && \
        grep -qx '_DEVELOPMENT_BUILD = True' /app/src/licensing_guard.py; \
    fi

# Source-only export: closed modules removed; native compilation is not required.


# ── runtime stage ──
FROM python:3.13-slim

# Security: the python:3.x-slim base lags Debian security updates (it still ships
# perl-base 5.40.1-6 while trixie carries 5.40.1-6+deb13u1). Nothing here installs
# perl, so a rebuild alone never picks the fix up. Apply the available upgrades in
# the runtime stage so inherited base-layer CVEs do not reach a release artifact.
RUN apt-get update && apt-get upgrade -y && rm -rf /var/lib/apt/lists/*

COPY shared/config/install_sqlserver_odbc.sh shared/config/sqlserver_odbc.json /tmp/sqlserver-odbc/
RUN apt-get update && apt-get install -y --no-install-recommends \
        libsasl2-2 libgssapi-krb5-2 unixodbc git \
        fonts-liberation fonts-dejavu-core fonts-droid-fallback && \
    sh /tmp/sqlserver-odbc/install_sqlserver_odbc.sh && \
    rm -rf /tmp/sqlserver-odbc /var/lib/apt/lists/*

WORKDIR /app

COPY --from=builder /app/.venv /app/.venv
COPY --from=builder /app/shared /app/shared
COPY --from=builder /app/src /app/src
COPY --from=builder /app/entrypoint.sh /app/entrypoint.sh

ENV PATH="/app/.venv/bin:$PATH"
ENV VIRTUAL_ENV="/app/.venv"
ENV PYTHONPATH="/app"

RUN addgroup --system --gid 1001 appgroup && \
    adduser --system --uid 1001 --ingroup appgroup appuser
USER appuser

EXPOSE 8001

# Bug-7759: embed the source-tree commit SHA so release_bundle provenance
# checks (Bug-7483/7495) can verify image-to-source alignment.
ARG GIT_REVISION=""
LABEL org.opencontainers.image.revision=$GIT_REVISION

# uvicorn waits for in-flight requests for the shutdown grace
# (TESSALLITE_SHUTDOWN_GRACE_SECONDS, shared/config/shutdown_budget.py) and then
# runs the lifespan shutdown, which flushes the source pools. Without the flag it
# would wait forever. The fallback applies only if the module cannot be imported.
# The entrypoint runs the system and every persisted tenant migration before
# this command, so direct container refreshes cannot expose stale schemas.
# `exec` keeps uvicorn as PID 1 so it still receives SIGTERM directly.
ENTRYPOINT ["/app/entrypoint.sh"]
CMD ["sh", "-c", "python -m shared.config.shutdown_budget --check; exec uvicorn src.main:app --host 0.0.0.0 --port 8001 --workers 1 --timeout-graceful-shutdown \"$(python -m shared.config.shutdown_budget 2>/dev/null || echo 30)\""]
