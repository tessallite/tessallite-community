#!/bin/sh
set -eu

# Use Microsoft's release-specific source and signing key for the base image.
. /etc/os-release
if [ "$ID" != debian ]; then
    echo "SQL Server ODBC image installation requires a Debian base" >&2
    exit 1
fi

installer_dir=$(dirname "$0")
package=$(python3 -c 'import json, sys; print(json.load(open(sys.argv[1]))["debian_package"])' \
    "$installer_dir/sqlserver_odbc.json")
repo_dir=$(mktemp -d)
trap 'rm -rf "$repo_dir"' EXIT

apt-get install -y --no-install-recommends curl
curl -fsSL "https://packages.microsoft.com/config/debian/${VERSION_ID}/packages-microsoft-prod.deb" \
    -o "$repo_dir/packages-microsoft-prod.deb"
dpkg -i "$repo_dir/packages-microsoft-prod.deb"
apt-get update -o APT::Update::Error-Mode=any
ACCEPT_EULA=Y apt-get install -y --no-install-recommends "$package" libgssapi-krb5-2
apt-get purge -y --auto-remove curl

# The package does not name every library the driver loads. An image whose
# driver cannot be loaded must not be built.
for driver in /opt/microsoft/msodbcsql*/lib64/libmsodbcsql-*.so.*; do
    libraries=$(ldd "$driver")
    if echo "$libraries" | grep "not found" >&2; then
        echo "The SQL Server driver $driver cannot be loaded" >&2
        exit 1
    fi
done
