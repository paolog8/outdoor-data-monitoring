-- Logbook for system-wide events: power failures, maintenance, network outages
-- and anything else worth remembering when the measurements are read later.
--
-- A note is a time range plus a short standardized description from a lookup
-- table and a free-text long description. The notes describe the system as a
-- whole, not one cell or sensor, so they carry no references to the registry
-- tables.
--
-- end_timestamp is nullable: an ongoing event is recorded when it starts and
-- its end is filled in later. Notes may overlap (maintenance during a power
-- failure), so there is no exclusion constraint on the time range.


-- ---------------------------------------------------------------------------
-- Lookup: logbook_note_type
-- ---------------------------------------------------------------------------
-- The lookup value is the short description itself; no application logic
-- branches on it, so there is no separate machine key. New kinds are added
-- with a plain INSERT, without a schema migration.

CREATE TABLE logbook_note_type (
    id                SERIAL      PRIMARY KEY,
    short_description TEXT        NOT NULL,
    last_update_time  TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE UNIQUE INDEX uq_logbook_note_type_short_description
    ON logbook_note_type (short_description);

INSERT INTO logbook_note_type (short_description) VALUES
    ('Power failure'),
    ('Maintenance'),
    ('Other');


-- ---------------------------------------------------------------------------
-- logbook_note
-- ---------------------------------------------------------------------------

CREATE TABLE logbook_note (
    id               BIGSERIAL   PRIMARY KEY,
    start_timestamp  TIMESTAMPTZ NOT NULL,
    end_timestamp    TIMESTAMPTZ,
    note_type_id     INTEGER     NOT NULL REFERENCES logbook_note_type(id),
    description      TEXT        NOT NULL DEFAULT '',
    last_update_time TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT ck_logbook_note_end_after_start
        CHECK (end_timestamp IS NULL OR end_timestamp >= start_timestamp)
);

-- The logbook is read in time order and by overlap with a measurement window.
CREATE INDEX idx_logbook_note_start_timestamp
    ON logbook_note (start_timestamp);
-- Foreign-key join to the lookup and filtering by kind.
CREATE INDEX idx_logbook_note_note_type
    ON logbook_note (note_type_id);

-- V43 added the shared last_update_time trigger to every metadata table.
CREATE TRIGGER trg_logbook_note_type_set_last_update_time
    BEFORE UPDATE ON logbook_note_type
    FOR EACH ROW
    EXECUTE FUNCTION set_last_update_time();

CREATE TRIGGER trg_logbook_note_set_last_update_time
    BEFORE UPDATE ON logbook_note
    FOR EACH ROW
    EXECUTE FUNCTION set_last_update_time();
