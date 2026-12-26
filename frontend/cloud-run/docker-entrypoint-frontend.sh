#!/bin/sh
set -e

export LISTEN_PORT="${LISTEN_PORT:-8080}"
export MODEL_SERVICE_URL="${MODEL_SERVICE_URL:-http://localhost:8001}"
export QUERY_ROUTER_URL="${QUERY_ROUTER_URL:-http://localhost:8002}"
export OPTIMIZER_URL="${OPTIMIZER_URL:-http://localhost:8003}"
export SCHEDULER_URL="${SCHEDULER_URL:-http://localhost:8004}"
export GATEWAY_URL="${GATEWAY_URL:-http://localhost:8080}"
export AGENT_SERVICE_URL="${AGENT_SERVICE_URL:-http://localhost:8005}"

if [ -n "${GATEWAY_XMLA_PROXY_TOKEN:-}" ]; then
    case "$GATEWAY_URL" in
        https://*) ;;
        *) echo "The authenticated XMLA relay requires an HTTPS gateway URL." >&2; exit 1 ;;
    esac
    case "$GATEWAY_XMLA_PROXY_TOKEN" in
        *[!0-9a-f]*) echo "Invalid XMLA relay credential format." >&2; exit 1 ;;
    esac
    if [ "${#GATEWAY_XMLA_PROXY_TOKEN}" -ne 64 ]; then
        echo "Invalid XMLA relay credential length." >&2
        exit 1
    fi
    mkdir -p /etc/nginx/xmla-relay
    (umask 077
     envsubst '$GATEWAY_XMLA_PROXY_TOKEN' \
        < /etc/nginx/cloud-run/nginx-xmla-relay.conf.template \
        > /etc/nginx/xmla-relay/frontend.conf)
    unset GATEWAY_XMLA_PROXY_TOKEN
fi

# Extract hostnames from URLs for Host header proxying
export MODEL_SERVICE_HOST=$(echo "$MODEL_SERVICE_URL" | sed 's|https\?://||' | sed 's|/.*||')
export QUERY_ROUTER_HOST=$(echo "$QUERY_ROUTER_URL" | sed 's|https\?://||' | sed 's|/.*||')
export OPTIMIZER_HOST=$(echo "$OPTIMIZER_URL" | sed 's|https\?://||' | sed 's|/.*||')
export SCHEDULER_HOST=$(echo "$SCHEDULER_URL" | sed 's|https\?://||' | sed 's|/.*||')
export GATEWAY_HOST=$(echo "$GATEWAY_URL" | sed 's|https\?://||' | sed 's|/.*||')
export AGENT_SERVICE_HOST=$(echo "$AGENT_SERVICE_URL" | sed 's|https\?://||' | sed 's|/.*||')

# HTTPS redirect controls — Cloud Run terminates TLS, so trust proxy headers
export DISABLE_HTTPS_REDIRECT="${DISABLE_HTTPS_REDIRECT:-}"
export TRUST_PROXY_HEADERS="${TRUST_PROXY_HEADERS:-true}"

# Detect resolver from system resolv.conf (Cloud Run uses internal resolver)
RESOLVER=$(grep -m1 '^nameserver' /etc/resolv.conf | awk '{print $2}')
export RESOLVER="${RESOLVER:-8.8.8.8}"

envsubst '$NGINX_MONITORING_CIDR $LISTEN_PORT $DISABLE_HTTPS_REDIRECT $TRUST_PROXY_HEADERS $MODEL_SERVICE_URL $QUERY_ROUTER_URL $OPTIMIZER_URL $SCHEDULER_URL $GATEWAY_URL $AGENT_SERVICE_URL $MODEL_SERVICE_HOST $QUERY_ROUTER_HOST $OPTIMIZER_HOST $SCHEDULER_HOST $GATEWAY_HOST $AGENT_SERVICE_HOST $RESOLVER' \
  < /etc/nginx/templates/default.conf.template \
  > /etc/nginx/conf.d/default.conf

# Cloud Run terminates TLS — remove the local SSL listener and cert paths
# that only apply to the compose/dev deployment where cert volumes are mounted.
sed -i '/listen 3443 ssl/d; /ssl_certificate/d; /ssl_certificate_key/d' /etc/nginx/conf.d/default.conf

exec nginx -g 'daemon off;'
