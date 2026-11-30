#!/bin/sh
# Create the local secrets directory and the database administrator password once. Prints no secret.
set -eu
dir="${HUB_SECRETS_HOST_DIR:-./data/secrets}"
umask 077
mkdir -p "$dir"
[ -f "$dir/db-admin-password" ] || { head -c 24 /dev/urandom | od -An -tx1 | tr -d ' \n' > "$dir/db-admin-password"; echo "Created $dir/db-admin-password"; }
chmod 644 "$dir/db-admin-password"; chmod 700 "$dir"  # readable by the postgres container user; the 0700 directory keeps other host users out
