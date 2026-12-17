-- Raw messages are immutable once accepted. The same event key with
-- different content is evidence to reconcile, never a silent overwrite.
CREATE TABLE IF NOT EXISTS parts (
    serial TEXT PRIMARY KEY,
    work_order TEXT NOT NULL,
    UNIQUE(serial, work_order)
);
CREATE TABLE IF NOT EXISTS events (
    event_id TEXT PRIMARY KEY,
    station TEXT NOT NULL CHECK(station IN ('GLUE','FIT')),
    ts INTEGER NOT NULL,
    kind TEXT NOT NULL CHECK(kind IN ('cycle','alarm_on','alarm_off')),
    serial TEXT,
    work_order TEXT,
    duration_s INTEGER,
    reading REAL,
    good INTEGER CHECK(good IN (0,1)),
    code TEXT,
    raw TEXT NOT NULL,
    FOREIGN KEY(serial,work_order) REFERENCES parts(serial,work_order),
    CHECK (
      (kind='cycle' AND serial IS NOT NULL AND work_order IS NOT NULL
       AND duration_s IS NOT NULL AND reading IS NOT NULL AND good IS NOT NULL AND code IS NULL)
      OR
      (kind<>'cycle' AND code IS NOT NULL AND serial IS NULL AND work_order IS NULL
       AND duration_s IS NULL AND reading IS NULL AND good IS NULL)
    )
);
CREATE INDEX IF NOT EXISTS cycle_by_part ON events(serial,ts,event_id) WHERE kind='cycle';
CREATE INDEX IF NOT EXISTS alarm_edges ON events(station,code,ts,event_id)
    WHERE kind IN ('alarm_on','alarm_off');
CREATE INDEX IF NOT EXISTS event_time ON events(kind,ts);

CREATE TABLE IF NOT EXISTS quarantine (
    reason TEXT NOT NULL,
    raw TEXT NOT NULL,
    occurrences INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY (reason,raw)
);
CREATE TABLE IF NOT EXISTS batches (
    id INTEGER PRIMARY KEY,
    source TEXT NOT NULL,
    accepted INTEGER NOT NULL,
    duplicate INTEGER NOT NULL,
    rejected INTEGER NOT NULL
);
-- One current row per glass. Rebuild only the affected serials on late arrival.
CREATE TABLE IF NOT EXISTS products (
    serial TEXT PRIMARY KEY REFERENCES parts(serial),
    status TEXT NOT NULL,
    attempts INTEGER NOT NULL,
    first_pass INTEGER NOT NULL CHECK(first_pass IN (0,1)),
    last_ts INTEGER NOT NULL,
    revision INTEGER NOT NULL,
    FOREIGN KEY(serial,revision) REFERENCES outbox(serial,revision)
);
CREATE VIEW IF NOT EXISTS genealogy AS
    SELECT serial,work_order,status,attempts,first_pass,last_ts,revision
      FROM products JOIN parts USING(serial);

CREATE TRIGGER IF NOT EXISTS immutable_update BEFORE UPDATE ON events
BEGIN SELECT RAISE(ABORT,'events are append-only'); END;
CREATE TRIGGER IF NOT EXISTS immutable_delete BEFORE DELETE ON events
BEGIN SELECT RAISE(ABORT,'events are append-only'); END;
