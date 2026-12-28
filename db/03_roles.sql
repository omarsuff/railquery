-- Layer 1: the database itself. This is the real guarantee: even if every
-- application-level check failed, this role can only read non-sensitive views,
-- can never commit a write, and every statement is killed after 5 seconds.
-- (The role is created by setup_db.py so the password never lives in a file.)

REVOKE ALL ON DATABASE railquery FROM PUBLIC;
GRANT CONNECT ON DATABASE railquery TO t2s_reader;

REVOKE ALL ON SCHEMA public FROM PUBLIC;
REVOKE ALL ON SCHEMA core FROM PUBLIC;
REVOKE ALL ON ALL TABLES IN SCHEMA core FROM PUBLIC;

GRANT USAGE ON SCHEMA analytics TO t2s_reader;
GRANT SELECT ON ALL TABLES IN SCHEMA analytics TO t2s_reader;   -- views only

ALTER ROLE t2s_reader CONNECTION LIMIT 10;
ALTER ROLE t2s_reader SET default_transaction_read_only = on;
ALTER ROLE t2s_reader SET statement_timeout = '5s';
ALTER ROLE t2s_reader SET idle_in_transaction_session_timeout = '10s';
ALTER ROLE t2s_reader SET work_mem = '16MB';
ALTER ROLE t2s_reader SET temp_file_limit = '256MB';
ALTER ROLE t2s_reader SET search_path = analytics;

-- Remove functions that are only useful for attacks (DoS) from PUBLIC.
-- (File-system functions such as pg_read_file already require superuser or
--  pg_read_server_files, which t2s_reader does not have.)
REVOKE EXECUTE ON FUNCTION pg_catalog.pg_sleep(double precision) FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION pg_catalog.pg_sleep_for(interval) FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION pg_catalog.pg_sleep_until(timestamp with time zone) FROM PUBLIC;
