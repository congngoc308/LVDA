-- Per-database read-only roles: defense in depth for tenant separation (red-team research, 24/12/2026).
--
-- All LVDA warehouses live as schemas of one PostgreSQL database and the executor connects as lvda_reader, which can read
-- every warehouse schema (mart/raw of db 1, ent_* of db 2, the synced src_* schemas). The SQL guard enforces each
-- database's allowed schemas on table references; these roles enforce it in the server as well, including relations
-- named inside strings. The executor (lvda.db.reader) runs SET LOCAL ROLE lvda_ro_db<id> inside its read-only
-- transaction when the role exists and lvda_reader is a member; a database without a role keeps the current behaviour.
--
-- lvda_reader keeps all its grants: this file only creates new NOLOGIN roles, grants them read access to one database's
-- schemas, and makes lvda_reader a member so it may switch to them. Idempotent. Apply as the owner (lvda):
--   docker exec -i lvda-db psql -U lvda -d lvda -v ON_ERROR_STOP=1 < backend/warehouse/migrations/2026-12-24_per_database_reader_roles.sql

DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'lvda_ro_db1') THEN
    CREATE ROLE lvda_ro_db1 NOLOGIN;
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'lvda_ro_db2') THEN
    CREATE ROLE lvda_ro_db2 NOLOGIN;
  END IF;
END
$$;

-- db 1: Olist sample warehouse (mart, raw)
GRANT USAGE ON SCHEMA mart, raw TO lvda_ro_db1;
GRANT SELECT ON ALL TABLES IN SCHEMA mart, raw TO lvda_ro_db1;
-- views rebuilt later by lvda.warehouse (owner lvda) keep the grant
ALTER DEFAULT PRIVILEGES FOR ROLE lvda IN SCHEMA mart, raw GRANT SELECT ON TABLES TO lvda_ro_db1;

-- db 2: multi-channel retail warehouse (ent_raw, ent_stg, ent_mart)
GRANT USAGE ON SCHEMA ent_raw, ent_stg, ent_mart TO lvda_ro_db2;
GRANT SELECT ON ALL TABLES IN SCHEMA ent_raw, ent_stg, ent_mart TO lvda_ro_db2;
ALTER DEFAULT PRIVILEGES FOR ROLE lvda IN SCHEMA ent_raw, ent_stg, ent_mart GRANT SELECT ON TABLES TO lvda_ro_db2;

-- membership only (SET ROLE); lvda_reader's own privileges are unchanged
GRANT lvda_ro_db1 TO lvda_reader;
GRANT lvda_ro_db2 TO lvda_reader;
