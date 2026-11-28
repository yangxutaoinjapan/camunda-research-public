#!/bin/sh
# The PostgreSQL side of the lab (run once as the superuser, for example from the image's docker-entrypoint-initdb.d).
# Three roles, two databases. `camunda89` owns the 8.9 secondary storage. `snapshot_rw` writes the snapshot of the 8.8
# runtime data. `snapshot_ro` is what the rebuild reads with: it can read the snapshot database and open nothing else, which
# makes "rebuilt from the snapshot alone" checkable from the server side. No passwords: this assumes a throwaway lab that is
# not reachable from outside (trust authentication).
set -eu
psql -v ON_ERROR_STOP=1 --username "${POSTGRES_USER:-postgres}" --dbname postgres <<'SQL'
CREATE ROLE camunda89 LOGIN;
CREATE ROLE snapshot_rw LOGIN;
CREATE ROLE snapshot_ro LOGIN;
CREATE DATABASE camunda89 OWNER camunda89;
CREATE DATABASE snapshot OWNER snapshot_rw;
REVOKE CONNECT ON DATABASE camunda89 FROM PUBLIC;
REVOKE CONNECT ON DATABASE snapshot FROM PUBLIC;
REVOKE CONNECT ON DATABASE postgres FROM PUBLIC;
GRANT CONNECT ON DATABASE camunda89 TO camunda89;
GRANT CONNECT ON DATABASE snapshot TO snapshot_rw, snapshot_ro;
SQL
psql -v ON_ERROR_STOP=1 --username "${POSTGRES_USER:-postgres}" --dbname snapshot <<'SQL'
REVOKE ALL ON SCHEMA public FROM PUBLIC;
GRANT ALL ON SCHEMA public TO snapshot_rw;
GRANT USAGE ON SCHEMA public TO snapshot_ro;
ALTER DEFAULT PRIVILEGES FOR ROLE snapshot_rw IN SCHEMA public GRANT SELECT ON TABLES TO snapshot_ro;
SQL
