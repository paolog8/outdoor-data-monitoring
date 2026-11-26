# Connection coherence when an old cell joins a slot that has a new one

Adding an old solar cell to a tracker slot (a board/channel) that already has a new cell
connected fails with

```
Incoherent mpp_connection_event: slot <id> already has a connection event at or after <timestamp>
```

and nothing is written: the old cell's connection history never reaches the dashboard. The
same submit fails every time, so it is not a passing glitch.

## Why the check rejects it

`mpp_connection_event` is an append-only event log; the current state of a slot is the latest
event on it. Migration V40 (`trg_check_mpp_connection_event_coherence`) requires the
`event_type` on one slot to alternate between `'connection'` and `'disconnection'` when the
events are ordered by `timestamp`. It enforces that by comparing a new row only with its
immediate neighbours on the slot, one event before and one after it.

A connected cell has no `'disconnection'` yet, so the new cell's `'connection'` is an
unresolved event on the slot. The old cell's `'connection'` therefore has a same-typed
neighbour whichever date it carries:

* old connection **after** the new cell's connection: the predecessor is the new cell's
  connection, and the trigger reports `... at or before <old timestamp>`;
* old connection **before** the new cell's connection: the successor is the new cell's
  connection, and the trigger reports `... at or after <old timestamp>`.

Both cells are only ever connected at different times, but the trigger sees a slot with two
`'connection'` events and no `'disconnection'` in between. No two writes need to overlap and no
concurrent request is needed for this: the outcome is deterministic. The "race condition" in
the bug report is a guess so far; what the reproduction shows is the alternation rule above,
not timing.

The Events setup tab dates a connection at 00:00 UTC of the picked day and a disconnection at
23:59:59 UTC (`to_timestamptz()` in `dashboard/db.py`), so both orderings are one day apart at
most and easy to hit. `insert_events()` only skips rows that exactly duplicate an existing
event; it does not reorder or suppress this one.

## Reproduce it by hand

In a throwaway database with the migrations applied (never production):

```sql
BEGIN;
INSERT INTO solar_cell (name) VALUES ('DOC-NEW'), ('DOC-OLD');
INSERT INTO mpp_tracking_slot (slot_code, mpp_tracker_id)
    SELECT 'DOC-SLOT', id FROM mpp_tracker LIMIT 1;

-- the new cell is on the channel since 1999-06-15 (00:00 UTC, as the setup tab dates it)
INSERT INTO mpp_connection_event
    (event_type, mode_id, timestamp, solar_cell_id, mpp_tracking_slot_id)
SELECT 'connection', (SELECT id FROM mpp_connection_mode WHERE code = 'mpp_tracking'),
       '1999-06-15 00:00:00+00',
       (SELECT id FROM solar_cell WHERE name = 'DOC-NEW'),
       (SELECT id FROM mpp_tracking_slot WHERE slot_code = 'DOC-SLOT');

-- the old cell's history starts on the same channel
INSERT INTO mpp_connection_event
    (event_type, mode_id, timestamp, solar_cell_id, mpp_tracking_slot_id)
SELECT 'connection', (SELECT id FROM mpp_connection_mode WHERE code = 'mpp_tracking'),
       '1999-07-01 00:00:00+00',
       (SELECT id FROM solar_cell WHERE name = 'DOC-OLD'),
       (SELECT id FROM mpp_tracking_slot WHERE slot_code = 'DOC-SLOT');
ROLLBACK;
```

Observed (PostgreSQL 17 with TimescaleDB 2.25.2, migrations V1–V44):

```
ERROR:  Incoherent mpp_connection_event: slot 3601 already has a connection event at or before 1999-07-01 00:00:00+00
CONTEXT:  PL/pgSQL function check_mpp_connection_event_coherence() line 15 at RAISE
```

With the old cell's date before the new cell's (`1999-06-01` instead of `1999-07-01`) the same
insert fails from the successor side:

```
ERROR:  Incoherent mpp_connection_event: slot 3602 already has a connection event at or after 1999-06-01 00:00:00+00
CONTEXT:  PL/pgSQL function check_mpp_connection_event_coherence() line 30 at RAISE
```

The slot ids in the message are the ones of that throwaway database. `ROLLBACK` leaves no
rows behind.

## Reproduce it as a test

`test_adding_an_old_cell_to_a_slot_with_a_new_cell_fails_the_coherence_check` in
`ingestion/tests/test_ingest_db.py` runs both date orders against a database with the
migrations applied. It picks a registry slot without connection events, so it does not depend
on the slot history of the database it runs against, and registers its cells as `TEST-…`, which
the test cleanup removes again.

```bash
scripts/dev.sh up
INGEST_TEST_DB=1 PGHOST=localhost PGPORT=5440 PGDATABASE=outdoor_dev \
    PGUSER=dev PGPASSWORD=dev pytest -q -k coherence
```

The test asserts the error on purpose: it pins the current behaviour, and the task that fixes
the connection handling has to invert it rather than keep it.

## What to look at next

The reproduction says what the trigger does, not yet why the dashboard path was called a race.
The next step is to read the submit path of the Events setup tab and the trigger together and
decide which of the two is wrong for this case: a slot may hold several cells whose connection
intervals do not overlap, and the trigger cannot tell that situation from a real
double-connection. Any fix has to keep rejecting the latter.
