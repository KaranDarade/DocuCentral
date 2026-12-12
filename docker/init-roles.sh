#!/usr/bin/env bash
set -euo pipefail

psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" <<-EOSQL
    CREATE EXTENSION IF NOT EXISTS vector;

    DO \$\$
    BEGIN
        IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'docucentral_migrator') THEN
            CREATE ROLE docucentral_migrator LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS PASSWORD '${MIGRATOR_DB_PASSWORD:-dev_migrator_pw}';
        END IF;
        IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'docucentral_app') THEN
            CREATE ROLE docucentral_app LOGIN NOINHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS PASSWORD '${APP_DB_PASSWORD:-dev_app_pw}';
        END IF;
        IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'docucentral_worker') THEN
            CREATE ROLE docucentral_worker LOGIN NOINHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS PASSWORD '${WORKER_DB_PASSWORD:-dev_worker_pw}';
        END IF;
        IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'docucentral_queue_definer') THEN
            CREATE ROLE docucentral_queue_definer NOLOGIN NOINHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION BYPASSRLS;
        END IF;
    END \$\$;

    ALTER SCHEMA public OWNER TO docucentral_migrator;
    GRANT USAGE, CREATE ON SCHEMA public TO docucentral_migrator;
    GRANT docucentral_queue_definer TO docucentral_migrator WITH INHERIT FALSE;
    GRANT docucentral_app, docucentral_worker TO docucentral_migrator WITH ADMIN OPTION;
EOSQL
