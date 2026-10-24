-- Local development database bootstrap.
--
-- Run as a PostgreSQL superuser. The role password is supplied at run time and
-- is never written into version control:
--
--   read -rs -p "Password for role 'voisai': " DB_PASSWORD && export DB_PASSWORD
--   psql -v db_password="$DB_PASSWORD" -f scripts/create_db.sql
--
-- Then put the matching DATABASE_URL in backend/.env (which is gitignored) and
-- run `alembic upgrade head` to build the schema.

\set ON_ERROR_STOP on

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'voisai') THEN
        EXECUTE format('CREATE ROLE voisai WITH LOGIN PASSWORD %L', :'db_password');
    ELSE
        EXECUTE format('ALTER ROLE voisai WITH PASSWORD %L', :'db_password');
    END IF;
END
$$;

ALTER ROLE voisai CREATEDB;

SELECT 'CREATE DATABASE crm_outcalling_db OWNER voisai'
WHERE NOT EXISTS (SELECT 1 FROM pg_database WHERE datname = 'crm_outcalling_db')
\gexec

GRANT ALL PRIVILEGES ON DATABASE crm_outcalling_db TO voisai;
