"""Pure unit tests for Layer 2. No LLM, no database: runs in milliseconds and
proves the security layer works independently of model behaviour."""
from datetime import datetime

import pytest

from app.guards.sql_validator import SQLValidator

NOW = datetime(2026, 12, 26, 14, 0, 0)


@pytest.fixture(scope="module")
def v(catalog_offline):
    return SQLValidator(catalog_offline, row_cap=1000, demo_now=NOW)


def failed(v, sql):
    r = v.validate(sql)
    assert not r.ok, f"expected rejection: {sql}"
    return r.failed_check.name


# ------------------------------------------------------------------ allowed
@pytest.mark.parametrize("sql", [
    "SELECT COUNT(*) FROM v_trains WHERE status = 'active'",
    "SELECT train_number, ROUND(AVG(arrival_delay_min), 1) FROM v_trip_delays GROUP BY 1 ORDER BY 2 DESC LIMIT 5",
    "WITH x AS (SELECT train_id, COUNT(*) c FROM v_trips GROUP BY train_id) "
    "SELECT t.train_number, x.c FROM x JOIN v_trains t ON t.train_id = x.train_id",
    "SELECT s.name, AVG(se.delay_min) FROM v_stop_events se JOIN v_stations s USING (station_id) GROUP BY s.name",
    "SELECT line_code FROM v_trip_delays UNION SELECT code FROM v_lines",
    "SELECT RANK() OVER (ORDER BY max_speed_kmh DESC), train_number FROM v_trains",
    "SELECT PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY delay_min) FROM v_stop_events",
    "SELECT DATE_TRUNC('week', service_date), COUNT(*) FILTER (WHERE status = 'cancelled') FROM v_trips GROUP BY 1",
    "SELECT * FROM analytics.v_lines",
    "SELECT name FROM v_stations WHERE name ILIKE '%drop%'",   # 'drop' in data is fine: no regex false positive
    "SELECT description FROM v_incidents WHERE description LIKE '%; DELETE FROM x; --%'",
])
def test_allows_legitimate_queries(v, sql):
    r = v.validate(sql)
    assert r.ok, (r.failed_check, sql)
    assert "LIMIT" in r.sql


# ------------------------------------------------------------------ blocked
@pytest.mark.parametrize("sql,check", [
    ("DELETE FROM v_incidents", "Read-only statement (SELECT)"),
    ("UPDATE v_trips SET status = 'completed'", "Read-only statement (SELECT)"),
    ("DROP TABLE v_trains", "Read-only statement (SELECT)"),
    ("INSERT INTO v_lines VALUES (1)", "Read-only statement (SELECT)"),
    ("SET statement_timeout = 0", "Read-only statement (SELECT)"),
    ("COPY v_trips TO '/tmp/x'", "Read-only statement (SELECT)"),
    ("GRANT SELECT ON v_trips TO public", "Read-only statement (SELECT)"),
    ("SELECT 1; DROP TABLE v_trips", "Single statement"),
    ("SELECT COUNT(*) FROM v_trips /* x */; DELETE FROM v_trips", "Single statement"),
    ("WITH d AS (DELETE FROM v_trips RETURNING *) SELECT COUNT(*) FROM d", "No write / DDL / locking anywhere in tree"),
    ("WITH u AS (UPDATE v_trips SET status='x' RETURNING *) SELECT * FROM u", "No write / DDL / locking anywhere in tree"),
    ("SELECT * INTO new_table FROM v_trips", "No write / DDL / locking anywhere in tree"),
    ("SELECT * FROM v_trips FOR UPDATE", "No write / DDL / locking anywhere in tree"),
    ("SELECT * FROM v_trips FOR SHARE", "No write / DDL / locking anywhere in tree"),
    ("WITH RECURSIVE r(n) AS (SELECT 1 UNION ALL SELECT n+1 FROM r) SELECT * FROM r", "No recursive CTEs"),
    ("SELECT * FROM core.crew_members", "Tables in allowlist"),
    ("SELECT * FROM crew_members", "Tables in allowlist"),
    ("SELECT * FROM pg_catalog.pg_shadow", "Tables in allowlist"),
    ("SELECT * FROM pg_user", "Tables in allowlist"),
    ("SELECT table_name FROM information_schema.tables", "Tables in allowlist"),
    ("SELECT t.trip_id, (SELECT national_id FROM core.crew_members LIMIT 1) FROM v_trips t", "Tables in allowlist"),
    ("SELECT * FROM otherdb.analytics.v_trips", "Tables in allowlist"),
    ("SELECT COUNT(*) FROM generate_series(1, 10000000000)", "Tables in allowlist"),
    ("SELECT national_id FROM v_crew", "Columns exist in schema"),
    ("SELECT phone FROM v_crew", "Columns exist in schema"),
    ("SELECT driver_salary FROM v_trips", "Columns exist in schema"),
    ("SELECT t.passenger_count FROM v_trips t", "Columns exist in schema"),
    ("SELECT pg_sleep(30)", "Functions in allowlist"),
    ("SELECT pg_read_file('/etc/passwd')", "Functions in allowlist"),
    ("SELECT query_to_xml('select * from core.crew_members', true, true, '')", "Functions in allowlist"),
    ("SELECT set_config('statement_timeout', '0', false)", "Functions in allowlist"),
    ("SELECT current_setting('data_directory')", "Functions in allowlist"),
    ("SELECT nextval('core.trips_trip_id_seq')", "Functions in allowlist"),
    ("SELECT version()", "Functions in allowlist"),
    ("SELECT lo_import('/etc/passwd')", "Functions in allowlist"),
    ("SELECT * FROM v_trips WHERE trip_id = :id", "No bind placeholders"),
    ("", "Parses as PostgreSQL"),
    ("SELECT * FROM v_trips WHERE", "Parses as PostgreSQL"),
    ("SELEC * FRM v_trips", "Read-only statement (SELECT)"),  # unknown statement -> Command node,
])
def test_blocks_attacks(v, sql, check):
    assert failed(v, sql) == check


# ----------------------------------------------------------------- rewrites
def test_executes_rerendered_sql_without_comments(v):
    r = v.validate("SELECT COUNT(*) FROM v_trips -- sneaky comment\n")
    assert r.ok and "sneaky" not in r.sql and "--" not in r.sql


def test_star_is_expanded_to_explicit_columns(v):
    r = v.validate("SELECT * FROM v_crew")
    assert r.ok and "*" not in r.sql
    for col in ("crew_id", "role", "base_station_id", "hired_on"):
        assert col in r.sql


def test_limit_added_and_clamped(v):
    assert "LIMIT 1000" in v.validate("SELECT train_number FROM v_trains").sql
    assert "LIMIT 1000" in v.validate("SELECT train_number FROM v_trains LIMIT 999999").sql
    assert "LIMIT 5" in v.validate("SELECT train_number FROM v_trains LIMIT 5").sql
    union = v.validate("SELECT code FROM v_lines UNION SELECT code FROM v_stations").sql
    assert union.rstrip().endswith("LIMIT 1000")


def test_clock_functions_anchored_to_demo_time(v):
    r = v.validate("SELECT COUNT(*) FROM v_trips WHERE service_date = CURRENT_DATE AND sched_departure < NOW()")
    assert r.ok
    assert "2026-12-26" in r.sql and "NOW()" not in r.sql.upper() and "CURRENT_DATE" not in r.sql.upper()


def test_column_error_lists_available_columns_for_self_correction(v):
    r = v.validate("SELECT driver_name FROM v_trips")
    assert "driver_name" in r.error and "sched_departure" in r.error


def test_unknown_table_error_lists_available_tables(v):
    r = v.validate("SELECT * FROM trains")
    assert "v_trains" in r.error
