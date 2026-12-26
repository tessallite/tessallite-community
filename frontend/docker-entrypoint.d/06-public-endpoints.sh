#!/bin/sh
# Community uses a generic prebuilt image. Publish its explicit runtime
# addresses and render the Office files from the build's versioned templates.
set -eu
[ -n "${PUBLIC_BASE_URL:-}" ] || exit 0

web_root=/usr/share/nginx/html
edge=${PUBLIC_BASE_URL%/}
authority=${edge#*://}
host=${authority%%:*}
addin=${PLUGIN_PUBLIC_URL:-https://$host:$ADDIN_HOST_PORT}
addin=${addin%/}
case "$addin" in
  https://*) ;;
  *) echo "PLUGIN_PUBLIC_URL must be an HTTPS origin" >&2; exit 1 ;;
esac
case "$addin" in
  *[!a-zA-Z0-9.:/-]*) echo "PLUGIN_PUBLIC_URL must use a machine name" >&2; exit 1 ;;
esac
# Base64 keeps configuration values out of JavaScript syntax. Fragments in
# the output are string data, including when supplied by the Compose operator.
encode() { printf '%s' "$1" | base64 | tr -d '\n'; }
printf 'globalThis.tessallitePublicEndpoints = {edge: atob("%s"), xmla: atob("%s"), jdbcHost: atob("%s"), jdbcPort: atob("%s"), addin: atob("%s")};\n' \
  "$(encode "$edge")" "$(encode "${GATEWAY_XMLA_PUBLIC_URL:-}")" \
  "$(encode "${VITE_GATEWAY_JDBC_HOST:-$host}")" "$(encode "$JDBC_HOST_PORT")" "$(encode "$addin")" \
  > "$web_root/public-endpoints.js"

# The templates came from generate-manifest.sh with the release version
# already substituted, so Office and the custom download use one version map.
export PLUGIN_BASE_URL="$addin"
for artifact in manifest.xml functions.json; do
  envsubst '$PLUGIN_BASE_URL' < "/etc/tessallite/addin/$artifact" > "$web_root/excel-plugin/$artifact"
done
