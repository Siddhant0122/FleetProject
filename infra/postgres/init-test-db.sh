#!/bin/sh
# Creates the database the test suite uses.
#
# A separate database rather than a separate schema: the integration fixtures run
# `alembic downgrade base`, then `upgrade head`, and TRUNCATE every table.
# Pointing that at the development database would destroy the seeded demo data
# the first time anyone ran the tests.
set -e

psql --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" <<SQL
SELECT 'CREATE DATABASE ${POSTGRES_DB}_test'
WHERE NOT EXISTS (SELECT FROM pg_database WHERE datname = '${POSTGRES_DB}_test')\gexec
SQL

echo "test database ${POSTGRES_DB}_test is ready"
