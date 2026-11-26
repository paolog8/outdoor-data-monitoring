-- Check the coherence of mpp_connection_event at the end of the transaction instead of
-- per row.
--
-- V40 checked every inserted row against its immediate neighbours on the slot, so it
-- validated states that only exist in the middle of a multi-row write. The Events setup
-- tab writes a cell's 'connection' before its 'disconnection' (dashboard/db.py:
-- insert_events, one transaction per submit), so adding an old cell to a slot whose
-- current cell is still connected was rejected on the 'connection' row: at that moment
-- the slot looked like two unresolved connections, although the pair that follows makes
-- it a closed interval before the current cell's connection.
--
-- The rule is unchanged - per mpp_tracking_slot_id, event_type must alternate between
-- 'connection' and 'disconnection' when the events are ordered by (timestamp, id) - but
-- it is now checked over the whole history of the affected slot at COMMIT. A submit that
-- writes a closed interval in one transaction is accepted, two unresolved connections on
-- one slot, an interval that overlaps a connected cell, and a stray consecutive
-- 'disconnection' are still rejected. Deferred validation also covers clients that batch
-- reads and writes another way (psql, SymmetricDS) and keeps the atomicity: a rejected
-- submit writes nothing.
--
-- Deletes are not covered, as before V40: delete_connection_event() only removes the
-- latest event of a slot, which cannot break the alternation, and removing a cell
-- cascades to its whole history.

DROP TRIGGER trg_check_mpp_connection_event_coherence ON mpp_connection_event;
DROP FUNCTION check_mpp_connection_event_coherence();

CREATE FUNCTION check_mpp_connection_event_coherence()
RETURNS TRIGGER
LANGUAGE plpgsql
AS $$
DECLARE
    v_slots     BIGINT[];
    v_slot_id   BIGINT;
    v_slot_code TEXT;
    v_fault     RECORD;
BEGIN
    v_slots := ARRAY[NEW.mpp_tracking_slot_id];
    IF TG_OP = 'UPDATE'
       AND OLD.mpp_tracking_slot_id IS DISTINCT FROM NEW.mpp_tracking_slot_id THEN
        v_slots := v_slots || OLD.mpp_tracking_slot_id;
    END IF;

    FOREACH v_slot_id IN ARRAY v_slots LOOP
        SELECT s.slot_code INTO v_slot_code
        FROM mpp_tracking_slot s
        WHERE s.id = v_slot_id;

        SELECT * INTO v_fault
        FROM (
            SELECT e.event_type,
                   e.timestamp,
                   c.name AS cell_name,
                   lag(e.event_type) OVER w AS previous_type,
                   lag(e.timestamp)  OVER w AS previous_timestamp,
                   lag(c.name)       OVER w AS previous_cell_name
            FROM mpp_connection_event e
            JOIN solar_cell c ON c.id = e.solar_cell_id
            WHERE e.mpp_tracking_slot_id = v_slot_id
            WINDOW w AS (ORDER BY e.timestamp, e.id)
        ) AS ordered
        WHERE previous_type = event_type
        LIMIT 1;

        IF FOUND THEN
            RAISE EXCEPTION
                'Incoherent mpp_connection_event: slot % (%) has two % events in a row, % of % at % after % of % at %; events on one slot must alternate between connection and disconnection',
                v_slot_id, v_slot_code,
                v_fault.event_type, v_fault.event_type, v_fault.cell_name, v_fault.timestamp,
                v_fault.previous_type, v_fault.previous_cell_name, v_fault.previous_timestamp
                USING ERRCODE = '23514';
        END IF;
    END LOOP;

    RETURN NULL;
END;
$$;

CREATE CONSTRAINT TRIGGER trg_check_mpp_connection_event_coherence
    AFTER INSERT OR UPDATE ON mpp_connection_event
    DEFERRABLE INITIALLY DEFERRED
    FOR EACH ROW
    EXECUTE FUNCTION check_mpp_connection_event_coherence();
