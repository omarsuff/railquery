-- The ONLY surface the LLM role can read. Views run with their owner's rights,
-- so t2s_reader never needs (and never gets) privileges on core.*.

CREATE SCHEMA analytics;
SET search_path = analytics;

CREATE VIEW v_stations AS
SELECT station_id, code, name, city, region, latitude, longitude, num_platforms, opened_on
FROM core.stations;

CREATE VIEW v_lines AS
SELECT line_id, code, name, line_type, color FROM core.lines;

CREATE VIEW v_line_stations AS
SELECT line_id, station_id, stop_sequence, km_from_origin FROM core.line_stations;

CREATE VIEW v_trains AS
SELECT train_id, train_number, model, home_line_id, capacity_seats, max_speed_kmh, status, commissioned_on
FROM core.trains;

CREATE VIEW v_trips AS
SELECT trip_id, train_id, line_id, service_date, direction, origin_station_id, destination_station_id,
       sched_departure, sched_arrival, status, cancel_reason
FROM core.trips;

CREATE VIEW v_stop_events AS
SELECT event_id, trip_id, station_id, stop_sequence, platform, event_type, scheduled_at, actual_at, delay_min
FROM core.stop_events;

CREATE VIEW v_position_logs AS
SELECT log_id, train_id, trip_id, recorded_at, latitude, longitude, speed_kmh, heading_deg, signal_block, next_station_id
FROM core.position_logs;

CREATE VIEW v_incidents AS
SELECT incident_id, trip_id, station_id, occurred_at, category, severity, description, resolved_at
FROM core.incidents;

-- PII-free projection: no full_name, national_id or phone.
CREATE VIEW v_crew AS
SELECT crew_id, role, base_station_id, hired_on FROM core.crew_members;

CREATE VIEW v_trip_crew AS
SELECT trip_id, crew_id, duty FROM core.trip_crew;

-- Convenience view: one row per trip with its headline delays.
CREATE VIEW v_trip_delays AS
SELECT t.trip_id,
       t.service_date,
       t.train_id,
       tr.train_number,
       t.line_id,
       l.code  AS line_code,
       t.direction,
       os.name AS origin_station,
       ds.name AS destination_station,
       t.sched_departure,
       t.sched_arrival,
       t.status,
       t.cancel_reason,
       dep.delay_min AS departure_delay_min,
       arr.delay_min AS arrival_delay_min,
       mx.max_delay_min
FROM core.trips t
JOIN core.trains tr   ON tr.train_id = t.train_id
JOIN core.lines l     ON l.line_id = t.line_id
JOIN core.stations os ON os.station_id = t.origin_station_id
JOIN core.stations ds ON ds.station_id = t.destination_station_id
LEFT JOIN core.stop_events dep
       ON dep.trip_id = t.trip_id AND dep.event_type = 'DEPARTURE' AND dep.station_id = t.origin_station_id
LEFT JOIN core.stop_events arr
       ON arr.trip_id = t.trip_id AND arr.event_type = 'ARRIVAL' AND arr.station_id = t.destination_station_id
LEFT JOIN LATERAL (SELECT MAX(se.delay_min) AS max_delay_min FROM core.stop_events se WHERE se.trip_id = t.trip_id) mx ON TRUE;
