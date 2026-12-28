-- RailQuery core schema. Raw tables, including sensitive data.
-- The LLM-facing role (t2s_reader) has NO access to this schema.

DROP SCHEMA IF EXISTS analytics CASCADE;
DROP SCHEMA IF EXISTS core CASCADE;
CREATE SCHEMA core;
SET search_path = core;

CREATE TABLE stations (
    station_id     SERIAL PRIMARY KEY,
    code           VARCHAR(5)   NOT NULL UNIQUE,
    name           TEXT         NOT NULL UNIQUE,
    city           TEXT         NOT NULL,
    region         TEXT         NOT NULL,
    latitude       NUMERIC(8,5) NOT NULL,
    longitude      NUMERIC(8,5) NOT NULL,
    num_platforms  SMALLINT     NOT NULL CHECK (num_platforms > 0),
    opened_on      DATE         NOT NULL
);

CREATE TABLE lines (
    line_id    SERIAL PRIMARY KEY,
    code       VARCHAR(5) NOT NULL UNIQUE,
    name       TEXT       NOT NULL,
    line_type  TEXT       NOT NULL CHECK (line_type IN ('intercity','regional','freight')),
    color      TEXT       NOT NULL
);

CREATE TABLE line_stations (
    line_id         INT      NOT NULL REFERENCES lines,
    station_id      INT      NOT NULL REFERENCES stations,
    stop_sequence   SMALLINT NOT NULL,
    km_from_origin  NUMERIC(7,2) NOT NULL,
    PRIMARY KEY (line_id, stop_sequence),
    UNIQUE (line_id, station_id)
);

CREATE TABLE trains (
    train_id         SERIAL PRIMARY KEY,
    train_number     VARCHAR(10) NOT NULL UNIQUE,
    model            TEXT        NOT NULL,
    home_line_id     INT         NOT NULL REFERENCES lines(line_id),
    capacity_seats   INT         NOT NULL,
    max_speed_kmh    INT         NOT NULL,
    status           TEXT        NOT NULL CHECK (status IN ('active','maintenance','retired')),
    commissioned_on  DATE        NOT NULL
);

CREATE TABLE trips (
    trip_id          SERIAL PRIMARY KEY,
    train_id         INT       NOT NULL REFERENCES trains,
    line_id          INT       NOT NULL REFERENCES lines,
    service_date     DATE      NOT NULL,
    direction        TEXT      NOT NULL CHECK (direction IN ('outbound','inbound')),
    origin_station_id      INT NOT NULL REFERENCES stations(station_id),
    destination_station_id INT NOT NULL REFERENCES stations(station_id),
    sched_departure  TIMESTAMP NOT NULL,
    sched_arrival    TIMESTAMP NOT NULL,
    status           TEXT      NOT NULL CHECK (status IN ('scheduled','running','completed','cancelled')),
    cancel_reason    TEXT      CHECK (cancel_reason IN ('weather','technical','signal_failure','track_works','crew_shortage'))
);
CREATE INDEX ON trips (service_date);
CREATE INDEX ON trips (train_id, service_date);
CREATE INDEX ON trips (line_id, service_date);

-- The core train log: every arrival/departure/pass at a station.
CREATE TABLE stop_events (
    event_id      BIGSERIAL PRIMARY KEY,
    trip_id       INT       NOT NULL REFERENCES trips,
    station_id    INT       NOT NULL REFERENCES stations,
    stop_sequence SMALLINT  NOT NULL,
    platform      SMALLINT,
    event_type    TEXT      NOT NULL CHECK (event_type IN ('ARRIVAL','DEPARTURE','PASS')),
    scheduled_at  TIMESTAMP NOT NULL,
    actual_at     TIMESTAMP,
    delay_min     NUMERIC(6,1) GENERATED ALWAYS AS
                  (ROUND((EXTRACT(EPOCH FROM (actual_at - scheduled_at)) / 60.0)::numeric, 1)) STORED
);
CREATE INDEX ON stop_events (trip_id);
CREATE INDEX ON stop_events (station_id, scheduled_at);

-- Navigation telemetry: periodic GPS/speed samples from each running train.
CREATE TABLE position_logs (
    log_id           BIGSERIAL PRIMARY KEY,
    train_id         INT       NOT NULL REFERENCES trains,
    trip_id          INT       NOT NULL REFERENCES trips,
    recorded_at      TIMESTAMP NOT NULL,
    latitude         NUMERIC(8,5) NOT NULL,
    longitude        NUMERIC(8,5) NOT NULL,
    speed_kmh        NUMERIC(5,1) NOT NULL,
    heading_deg      SMALLINT  NOT NULL,
    signal_block     TEXT      NOT NULL,
    next_station_id  INT       REFERENCES stations(station_id)
);
CREATE INDEX ON position_logs (trip_id, recorded_at);
CREATE INDEX ON position_logs (train_id, recorded_at);

CREATE TABLE incidents (
    incident_id  SERIAL PRIMARY KEY,
    trip_id      INT       REFERENCES trips,
    station_id   INT       REFERENCES stations,
    occurred_at  TIMESTAMP NOT NULL,
    category     TEXT      NOT NULL CHECK (category IN ('signal_failure','weather','technical','track_works','passenger')),
    severity     SMALLINT  NOT NULL CHECK (severity BETWEEN 1 AND 5),
    description  TEXT      NOT NULL,
    resolved_at  TIMESTAMP
);
CREATE INDEX ON incidents (occurred_at);

-- Sensitive: personal data. Only a PII-free projection is exposed.
CREATE TABLE crew_members (
    crew_id          SERIAL PRIMARY KEY,
    full_name        TEXT NOT NULL,
    national_id      CHAR(14) NOT NULL UNIQUE,
    phone            TEXT NOT NULL,
    role             TEXT NOT NULL CHECK (role IN ('driver','conductor')),
    base_station_id  INT NOT NULL REFERENCES stations(station_id),
    hired_on         DATE NOT NULL
);

CREATE TABLE trip_crew (
    trip_id  INT  NOT NULL REFERENCES trips,
    crew_id  INT  NOT NULL REFERENCES crew_members,
    duty     TEXT NOT NULL CHECK (duty IN ('driver','conductor')),
    PRIMARY KEY (trip_id, crew_id)
);
