#!/bin/sh
set -eu

# Generate a self-signed TLS certificate for PostgreSQL so UniFi Protect 7.3+
# can connect over TLS (hostssl) on TCP 5432, while restricting the postgres
# admin role to localhost only.
if command -v openssl >/dev/null 2>&1; then
  openssl req -new -x509 -days 3650 -nodes \
    -subj "/CN=keystone-postgres" \
    -out "$PGDATA/server.crt" \
    -keyout "$PGDATA/server.key"
  chmod 600 "$PGDATA/server.key"
  chown postgres:postgres "$PGDATA/server.crt" "$PGDATA/server.key"

  cat >> "$PGDATA/postgresql.conf" <<'EOF'
ssl = on
ssl_cert_file = 'server.crt'
ssl_key_file = 'server.key'
EOF

  cat > "$PGDATA/pg_hba.conf" <<'EOF'
local   all             all                                     trust
host    all             postgres        127.0.0.1/32            scram-sha-256
host    all             postgres        ::1/128                 scram-sha-256
hostssl unifi-protect   unifi-protect   0.0.0.0/0               scram-sha-256
hostssl unifi-protect   unifi-protect   ::/0                    scram-sha-256
EOF
fi
