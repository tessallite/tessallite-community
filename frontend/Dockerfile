# Stage 0: Build excel-plugin from source
FROM node:22-alpine AS plugin-builder

WORKDIR /plugin
COPY excel-plugin/package.json excel-plugin/package-lock.json ./
RUN --mount=type=cache,target=/root/.npm \
    npm ci

# excel-plugin/tsconfig.json resolves @tessallite/shared-ui to ../shared-ui
# and shared-ui's imports to the plugin's own node_modules.
COPY shared-ui/ /shared-ui/
COPY excel-plugin/ ./

ARG VITE_TESSALLITE_VERSION=""
ENV VITE_TESSALLITE_VERSION=$VITE_TESSALLITE_VERSION
# Bug-11476: the repository-root VERSION file is outside this build context,
# so the version must arrive as a build arg. Fail here with a clear message
# instead of a file-not-found inside vite.config.ts.
RUN test -n "$VITE_TESSALLITE_VERSION" || { \
      echo "ERROR: build arg VITE_TESSALLITE_VERSION is required (the repository-root VERSION value). Build with deploy/fast-rebuild-deploy/fast-deploy.sh or pass --build-arg VITE_TESSALLITE_VERSION=<VERSION>." >&2; \
      exit 1; }

# Build the plugin (tsc + vite -> dist/)
ARG VITE_GATEWAY_URL=""
ARG GATEWAY_XMLA_PUBLIC_URL=""
ENV VITE_GATEWAY_XMLA_PUBLIC_URL=$GATEWAY_XMLA_PUBLIC_URL
RUN npm run build

# Generate the add-in manifest from the template.
# Bug-10152: the base URL is the PUBLIC address Office loads the add-in from, and
# comes from configuration (PLUGIN_PUBLIC_URL in tessallite/.env, passed through
# infra/docker-compose.yml). It was hardcoded to http://localhost:3000, so the
# manifest this image publishes at /excel-plugin/manifest.xml could not load:
# Office requires HTTPS, and another machine cannot reach "localhost". The
# default is the local TLS listener, matching excel-plugin/manifest.xml.
ARG PLUGIN_PUBLIC_URL=https://localhost:3443
ENV PLUGIN_BASE_URL="${PLUGIN_PUBLIC_URL}"
RUN PLUGIN_OUTPUT_DIR=dist sh scripts/generate-manifest.sh
# Publish the template beside the manifest: the Endpoints panel renders a
# manifest for a custom server address from this same source.
RUN cp manifest.xml.template dist/manifest.xml.template && \
    mkdir deploy-templates && \
    PLUGIN_OUTPUT_DIR=deploy-templates sh scripts/generate-manifest.sh '${PLUGIN_BASE_URL}'

# Stage 1: build React app
FROM node:22-alpine AS builder

WORKDIR /app/frontend
COPY frontend/package.json frontend/package-lock.json ./
RUN --mount=type=cache,target=/root/.npm \
    npm ci

COPY frontend/ .
# shared-ui is a source-only package with no node_modules; tsconfig.json
# resolves its imports from the frontend's own node_modules.
COPY shared-ui/ /app/shared-ui/

# public/help is a symlink locally pointing at ../../help. Docker copies the
# symlink itself, not the target, so we replace it with a real copy from the
# repo-root help/ tree before building.
RUN rm -rf public/help
COPY help/ public/help/

# Bug-10057: public/excel-plugin is a generated tree, not source. Clear it and
# lay down the freshly built dist BEFORE vite runs, so the bundle can never
# carry a stale snapshot and no orphaned old asset survives into the image.
RUN rm -rf public/excel-plugin
COPY --from=plugin-builder /plugin/dist/ public/excel-plugin/

# Build-time API URL overrides. Leave empty by default so the SPA uses
# same-origin relative paths (routed by the nginx proxy in stage 2).
# Set these only when you need to bypass the proxy (e.g. for a dev build
# pointed at a remote backend).
ARG VITE_API_BASE_URL=
ARG VITE_SCHEDULER_URL=
ARG VITE_OPTIMIZER_URL=
ARG VITE_QUERY_ROUTER_URL=
ARG VITE_ENABLE_DEMO_LOGIN=
ARG VITE_DEMO_TENANT_SLUG=
ARG VITE_DEMO_EMAIL=
ARG VITE_DEMO_PASSWORD=
# Gateway connection strings shown in the Endpoints panel.
# Must be set at build time via --build-arg so Vite bakes them into the bundle.
# Without these, EndpointsPanel falls back to window.location.hostname, which is
# the frontend domain (cloud.tessallite.io), not the gateway domain (sql.cloud.tessallite.io).
ARG VITE_GATEWAY_URL=
ARG VITE_GATEWAY_JDBC_HOST=
ARG VITE_GATEWAY_JDBC_PORT=
# Published Edge address the Endpoints panel gives REST and MCP clients.
# GCP passes the app domain; the local Compose build passes FRONTEND_URL.
# Left empty, the panel shows a placeholder and asks for the address.
ARG VITE_MODEL_SERVICE_URL=
ARG VITE_LICENSE_UPGRADE_URL=
ARG VITE_LOOKER_DEFAULT_CONNECTION=
# Bug-10601: the Endpoints panel's downloadable Excel manifest uses the same
# public add-in address as the published manifest (PLUGIN_PUBLIC_URL, stage 0).
ARG PLUGIN_PUBLIC_URL=https://localhost:3443
ENV VITE_PLUGIN_PUBLIC_URL=$PLUGIN_PUBLIC_URL
ENV VITE_API_BASE_URL=$VITE_API_BASE_URL
ENV VITE_SCHEDULER_URL=$VITE_SCHEDULER_URL
ENV VITE_OPTIMIZER_URL=$VITE_OPTIMIZER_URL
ENV VITE_QUERY_ROUTER_URL=$VITE_QUERY_ROUTER_URL
ENV VITE_ENABLE_DEMO_LOGIN=$VITE_ENABLE_DEMO_LOGIN
ENV VITE_DEMO_TENANT_SLUG=$VITE_DEMO_TENANT_SLUG
ENV VITE_DEMO_EMAIL=$VITE_DEMO_EMAIL
ENV VITE_DEMO_PASSWORD=$VITE_DEMO_PASSWORD
ENV VITE_GATEWAY_URL=$VITE_GATEWAY_URL
ENV VITE_GATEWAY_JDBC_HOST=$VITE_GATEWAY_JDBC_HOST
ENV VITE_GATEWAY_JDBC_PORT=$VITE_GATEWAY_JDBC_PORT
ENV VITE_MODEL_SERVICE_URL=$VITE_MODEL_SERVICE_URL
ENV VITE_LICENSE_UPGRADE_URL=$VITE_LICENSE_UPGRADE_URL
ENV VITE_LOOKER_DEFAULT_CONNECTION=$VITE_LOOKER_DEFAULT_CONNECTION

# Bug-9558 (DR-02): login "about" line (version / deployment type / commit
# hash). VITE_BUILD_COMMIT_HASH defaults to the same GIT_REVISION every
# caller already passes for the image's OCI revision label (Bug-7759), so no
# deploy script needs to change to get a real commit hash baked in.
# VITE_TESSALLITE_VERSION is supplied by the root VERSION release producer.
# VITE_DEPLOYMENT_TYPE has no
# universal default — it is set explicitly per build (e.g. the community
# release build in product-control-center/release_bundle.py) and otherwise
# stays empty, which Login.tsx already omits gracefully.
ARG GIT_REVISION=""
ARG VITE_TESSALLITE_VERSION=""
ARG VITE_DEPLOYMENT_TYPE=""
ARG VITE_BUILD_COMMIT_HASH=""
ENV VITE_DEPLOYMENT_TYPE=$VITE_DEPLOYMENT_TYPE
ENV GIT_REVISION=$GIT_REVISION
ENV VITE_TESSALLITE_VERSION=$VITE_TESSALLITE_VERSION
ENV VITE_BUILD_COMMIT_HASH=$VITE_BUILD_COMMIT_HASH

# Bug-11476: the repository-root VERSION file is outside this build context,
# so the version must arrive as a build arg. Fail here with a clear message
# instead of a file-not-found inside vite.config.ts.
RUN test -n "$VITE_TESSALLITE_VERSION" || { \
      echo "ERROR: build arg VITE_TESSALLITE_VERSION is required (the repository-root VERSION value). Build with deploy/fast-rebuild-deploy/fast-deploy.sh or pass --build-arg VITE_TESSALLITE_VERSION=<VERSION>." >&2; \
      exit 1; }
RUN VITE_TESSALLITE_VERSION="${VITE_TESSALLITE_VERSION}" \
    VITE_BUILD_COMMIT_HASH="${VITE_BUILD_COMMIT_HASH:-$GIT_REVISION}" \
    npm run build

# Stage 2: serve with nginx (same-origin API proxy)
FROM nginx:1.31.3-alpine

# Bug-9365 / F-030-01: njs fan-out so SPA /health actually probes gateway,
# query-router, and model-service. Nested auth_request cannot AND three backends.
# The base image carries an older brotli-libs with a critical flaw (CVE-2026-111497).
RUN apk add --no-cache ca-certificates openssl nginx-module-njs "brotli-libs>=1.2.1-r0" && \
    sed -i '1i load_module modules/ngx_http_js_module.so;' /etc/nginx/nginx.conf && \
    mkdir -p /etc/nginx/certs /etc/nginx/njs

# Bug-9584/9589: /var/run/tessallite-edition is the writable-directory target
# nginx.conf.template's "location = /edition.json" aliases to. Created empty
# here (Compose writes into it via `docker exec`; Helm replaces it entirely
# with a ConfigMap volume mount) so a fresh container that never gets an
# edition.json 404s cleanly rather than 403ing on a missing directory.
RUN mkdir -p /var/run/tessallite-edition

# Self-heal TLS: nginx.conf.template requires a cert unconditionally. This
# entrypoint hook (run before nginx by the base image) generates a self-signed
# default when none is mounted, so a fresh community compose / Helm install does
# not crashloop. A bind-mounted or Secret-mounted cert overrides it.
COPY --chmod=755 frontend/docker-entrypoint.d/15-monitoring.envsh /docker-entrypoint.d/15-monitoring.envsh
COPY --chmod=755 frontend/docker-entrypoint.d/16-resolver.envsh /docker-entrypoint.d/16-resolver.envsh
COPY frontend/docker-entrypoint.d/05-ensure-cert.sh /docker-entrypoint.d/05-ensure-cert.sh
COPY frontend/docker-entrypoint.d/06-public-endpoints.sh /docker-entrypoint.d/06-public-endpoints.sh
COPY --from=plugin-builder /plugin/deploy-templates /etc/tessallite/addin
RUN chmod +x /docker-entrypoint.d/05-ensure-cert.sh /docker-entrypoint.d/06-public-endpoints.sh

# excel-plugin arrives inside this dist: the builder stage puts the freshly
# built plugin in public/excel-plugin before vite runs. It is deliberately NOT
# overlaid again here — a second copy onto an already-populated directory
# merges rather than replaces, which is how stale assets used to survive.
COPY --from=builder /app/frontend/dist /usr/share/nginx/html
COPY frontend/njs/health_and.js /etc/nginx/njs/health_and.js
COPY frontend/njs/00-njs-health.conf /etc/nginx/conf.d/00-njs-health.conf

# The official nginx image processes files under /etc/nginx/templates/
# through envsubst at container start-up. Restrict substitution to our
# upstream URL vars so nginx's own $host / $remote_addr etc. are left
# alone.
COPY frontend/nginx.conf.template /etc/nginx/templates/default.conf.template
ENV NGINX_ENVSUBST_TEMPLATE_SUFFIX=.template
ENV NGINX_ENVSUBST_OUTPUT_DIR=/etc/nginx/conf.d
ENV NGINX_ENVSUBST_FILTER='^(NGINX_MONITORING_CIDR|LISTEN_PORT|RESOLVER|DISABLE_HTTPS_REDIRECT|TRUST_PROXY_HEADERS|MODEL_SERVICE_URL|MODEL_SERVICE_HOST|QUERY_ROUTER_URL|QUERY_ROUTER_HOST|OPTIMIZER_URL|OPTIMIZER_HOST|SCHEDULER_URL|SCHEDULER_HOST|GATEWAY_URL|GATEWAY_HOST|AGENT_SERVICE_URL|AGENT_SERVICE_HOST)$'

# Sensible defaults for compose (overridden in Cloud Run / on-prem).
# Cloud Run injects $PORT — the runtime env sets LISTEN_PORT=$PORT there.
ENV NGINX_MONITORING_CIDR=127.0.0.1
ENV LISTEN_PORT=3000
ENV DISABLE_HTTPS_REDIRECT=
ENV TRUST_PROXY_HEADERS=
ENV MODEL_SERVICE_URL=http://model-service:8001
ENV MODEL_SERVICE_HOST=model-service
ENV QUERY_ROUTER_URL=http://query-router:8000
ENV QUERY_ROUTER_HOST=query-router
ENV OPTIMIZER_URL=http://optimizer:8000
ENV OPTIMIZER_HOST=optimizer
ENV SCHEDULER_URL=http://scheduler:8000
ENV SCHEDULER_HOST=scheduler
ENV GATEWAY_URL=http://gateway:8080
ENV GATEWAY_HOST=gateway
ENV AGENT_SERVICE_URL=http://agent-service:8000
ENV AGENT_SERVICE_HOST=agent-service

RUN chown -R nginx:nginx /usr/share/nginx/html /var/cache/nginx /var/log/nginx /etc/nginx/conf.d /etc/nginx/certs /etc/nginx/njs /var/run/tessallite-edition && \
    chmod -R 755 /usr/share/nginx/html /var/run/tessallite-edition && \
    touch /var/run/nginx.pid && chown nginx:nginx /var/run/nginx.pid
# Cloud Run selects this entrypoint in its manifest. Keep the private relay
# template outside the local nginx entrypoint's automatic substitution path.
COPY frontend/cloud-run/ /etc/nginx/cloud-run/
RUN chmod 755 /etc/nginx/cloud-run/docker-entrypoint-frontend.sh && \
    mkdir -p /etc/nginx/xmla-relay && chown nginx:nginx /etc/nginx/xmla-relay
USER nginx

EXPOSE 3000 3443

# Bug-7759: embed the source-tree commit SHA so release_bundle provenance
# checks (Bug-7483/7495) can verify image-to-source alignment.
ARG GIT_REVISION=""
LABEL org.opencontainers.image.revision=$GIT_REVISION

CMD ["nginx", "-g", "daemon off;"]
