# Connection events: an old cell joining a slot that has a new one

Adding an old solar cell to a tracker slot (a board/channel) whose cell is still connected
used to fail on submit with

```
Incoherent mpp_connection_event: slot 3601 already has a connection event at or before 1999-07-01 00:00:00+00
```

and nothing was written, so the old cell's connection history never reached the dashboard.
The same submit failed every time, with either date order. Migration V45 fixes it; this
document keeps the cause, the fix, what is still rejected and how to reproduce both.

## Where the check is

The only coherence check of `mpp_connection_event` is the database trigger
`trg_check_mpp_connection_event_coherence`. Nothing in the dashboard validates connection
coherence before writing: the setup tab's "Validate rows" only resolves names, dates and
metadata (`_resolve_setup_rows()` in `dashboard/pages/1_Events.py`), and `insert_events()`
only skips rows that exactly duplicate an event already on record. The trigger is therefore
the single place where "this submit is not a possible connection history" is decided, which
is also why every client (Streamlit, psql, SymmetricDS) is covered by it.

The rule has not changed since V40: per `mpp_tracking_slot_id`, `event_type` must alternate
between `'connection'` and `'disconnection'` when the slot's events are ordered by
`(timestamp, id)`. That rejects a second concurrent connection, a disconnection that closes
nothing, and a backfilled interval that lands inside an already-resolved one.

## Why it failed before V45

The submit path writes more than one row per cell, and a cell's `'connection'` always reaches
the database before its `'disconnection'`:

* `dashboard/pages/1_Events.py` appends the `connection` row and then, if the grid row has a
  disconnect date, the `disconnection` row;
* `insert_events()` sends all rows of the submit as one `execute_batch` in a single
  transaction.

V40 checked each row *as it was inserted*, against its immediate neighbours only. In the
middle of that batch the old cell's `'connection'` was on the slot while its
`'disconnection'` was not, so the slot looked like two unresolved connections - the new
cell's and the old cell's - and the row was rejected before the interval was ever completed:

* old connection after the new cell's connection: the predecessor was the new cell's
  connection, error `... has a connection event at or before <old timestamp>`;
* old connection before it: the successor was the new cell's connection, error
  `... has a connection event at or after <old timestamp>`.

So the bug report's "race condition" was a guess: no two writes had to overlap and no
concurrent request was needed, the outcome was deterministic. What raced was the check
against the *unfinished* transaction: it validated an intermediate state that the transaction
never meant to keep.

There is a real race in the same function, left as it is: `insert_events()` reads the slot's
existing events and then inserts the ones it did not find, so two submits at the same moment
can both insert the same row. Under V45 that is not harmless: if the second transaction's
`COMMIT` sees the first one's committed row, the slot shows two events of one type in a row
and the second submit fails with this same coherence error, now intermittently and only
between two concurrent submits. A unique index on
`(mpp_tracking_slot_id, solar_cell_id, event_type, timestamp)` with `ON CONFLICT DO NOTHING`
in `insert_events()` would close the window; it is not part of V45.

## The fix (V45)

`migrations/V45__check_mpp_connection_coherence_at_commit.sql` replaces the per-row
`BEFORE` trigger with a deferred constraint trigger
(`AFTER INSERT OR UPDATE ... DEFERRABLE INITIALLY DEFERRED`). It validates the whole history
of the affected slot once, at `COMMIT`, by the same alternation rule.

Consequences:

* a submit that writes a closed interval in one transaction is accepted, whatever order the
  rows arrive in, because only the finished transaction is checked;
* nothing is half-written on rejection: the failed `COMMIT` rolls the whole submit back. The
  cell and its metadata are written and committed before the events (`ensure_cell()`,
  `update_cell_metadata()`), so a rejected submit leaves those behind and the retry finds the
  cell;
* an `UPDATE` that moves an event to another slot validates both the old and the new slot;
* deletes are not validated, as before - `delete_connection_event()` only removes the latest
  event of a slot, which cannot break the alternation, and deleting a cell cascades to its
  whole history.

Not covered, also as before: nothing serialises two writers. Each transaction is validated
against what is committed when it commits, so two submits to the same slot that commit at the
same instant can both pass and leave two open connections. In practice the dashboard is the
only writer and submits one at a time; if a second writer appears (a sync job, a second
dashboard user), the trigger should take a lock on the `mpp_tracking_slot` row before it reads
the events, which serialises writers per slot.

The trigger's message names the slot, both cells and both timestamps, e.g.

```
Incoherent mpp_connection_event: slot 1 (DOC-SLOT) has two connection events in a row,
connection of DOC-OTHER at 1999-07-01 00:00:00+00 after connection of DOC-NEW at
1999-06-15 00:00:00+00; events on one slot must alternate between connection and disconnection
```

## Before deploying V45: the stored history has to alternate already

V45 validates the whole history of a slot whenever one of its events is written, so a slot
whose stored history does not alternate (possible before V40, or after a manual delete)
rejects *every* later write on it, including a perfectly coherent new interval. V40 assumed
a coherent history too, but it only looked at the neighbours of the new row. Run this on the
database before applying V45; it must return no rows:

```sql
SELECT s.slot_code, e.timestamp, e.event_type, c.name AS cell
FROM (SELECT *, lag(event_type) OVER (PARTITION BY mpp_tracking_slot_id
                                      ORDER BY timestamp, id) AS previous_type
      FROM mpp_connection_event) e
JOIN mpp_tracking_slot s ON s.id = e.mpp_tracking_slot_id
JOIN solar_cell c ON c.id = e.solar_cell_id
WHERE e.previous_type = e.event_type
ORDER BY s.slot_code, e.timestamp;
```

Each row it returns is the second event of a bad pair; fix those rows first.

## What is still rejected

The slot's timeline has to be a sequence of `connection`/`disconnection` pairs, so an old
cell can only be added with a disconnection date that ends before the connected cell's
connection. Concretely, with `DOC-NEW` connected since 1999-06-15 and never disconnected:

| submitted for `DOC-OTHER` | result |
| --- | --- |
| connection 1999-05-15, disconnection 1999-06-10 | accepted, the interval does not reach the new cell |
| connection 1999-07-01, no disconnection | rejected, a second open connection on the slot |
| connection 1999-05-15, disconnection 1999-06-20 | rejected, the interval overlaps the new cell's |

A closed interval that starts after the connected cell's connection is rejected for the same
reason: it overlaps while the new cell has no disconnection yet. Closing the new cell first
makes the slot free again.

This also constrains the *dates* a handover can be entered with. A cell leaving a slot and the next
one taking it over on the same date used to be impossible: dated by day alone, the disconnection sat
at the end of the day and the new connection at the start of it, so the new connection sorted first
and the slot read two open connections. The dashboard now resolves a date without a time to the
start of that local day, `00:00` for the disconnection and `00:01` for the connection
(`dashboard/event_time.py`), so a same-date handover is accepted and orders as old cell out, new
cell in. The outgoing cell loses that last day unless the disconnection is given a time;
`insert_events()` writes the batch disconnection-first for the benefit of databases that still have
the per-row V40 trigger.

## Reproduce it by hand

In a throwaway database with the migrations applied (never production). `mpp_tracker` is
created by `ensure_registry()` in `ingestion/registry.py`, not by a migration, so the snippet
makes its own tracker and slot; the rows go away with the `DELETE` at the end.

```sql
-- one transaction, as one setup-tab submit is one transaction
BEGIN;
INSERT INTO mpp_tracker (name, model) VALUES ('DOC-TRACKER', 'DOC');
INSERT INTO solar_cell (name) VALUES ('DOC-NEW'), ('DOC-OLD');
INSERT INTO mpp_tracking_slot (slot_code, mpp_tracker_id)
    SELECT 'DOC-SLOT', id FROM mpp_tracker WHERE name = 'DOC-TRACKER';

-- the new cell is on the channel since 1999-06-15 and never disconnected, so it is connected
INSERT INTO mpp_connection_event
    (event_type, mode_id, timestamp, solar_cell_id, mpp_tracking_slot_id)
SELECT 'connection', (SELECT id FROM mpp_connection_mode WHERE code = 'mpp_tracking'),
       '1999-06-15 00:00:00+00',
       (SELECT id FROM solar_cell WHERE name = 'DOC-NEW'),
       (SELECT id FROM mpp_tracking_slot WHERE slot_code = 'DOC-SLOT');

-- the old cell's history: a closed interval dated before the new cell, connection row first
INSERT INTO mpp_connection_event
    (event_type, mode_id, timestamp, solar_cell_id, mpp_tracking_slot_id)
SELECT 'connection', (SELECT id FROM mpp_connection_mode WHERE code = 'mpp_tracking'),
       '1999-06-01 00:00:00+00',
       (SELECT id FROM solar_cell WHERE name = 'DOC-OLD'),
       (SELECT id FROM mpp_tracking_slot WHERE slot_code = 'DOC-SLOT');
INSERT INTO mpp_connection_event
    (event_type, mode_id, timestamp, solar_cell_id, mpp_tracking_slot_id)
SELECT 'disconnection', NULL, '1999-06-10 00:00:00+00',
       (SELECT id FROM solar_cell WHERE name = 'DOC-OLD'),
       (SELECT id FROM mpp_tracking_slot WHERE slot_code = 'DOC-SLOT');
COMMIT;

SELECT e.timestamp, e.event_type, c.name
FROM mpp_connection_event e
JOIN solar_cell c ON c.id = e.solar_cell_id
JOIN mpp_tracking_slot s ON s.id = e.mpp_tracking_slot_id
WHERE s.slot_code = 'DOC-SLOT'
ORDER BY e.timestamp, e.id;
```

Observed on PostgreSQL 17 with TimescaleDB 2.25.2 and migrations V1-V45:

```
       timestamp        |  event_type   |  name
------------------------+---------------+---------
 1999-06-01 00:00:00+00 | connection    | DOC-OLD
 1999-06-10 00:00:00+00 | disconnection | DOC-OLD
 1999-06-15 00:00:00+00 | connection    | DOC-NEW
```

Each transaction has to be coherent on its own: a `'connection'` of another cell (here
`DOC-OTHER`, dated 1999-07-01, after `DOC-NEW` and without a disconnection) submitted alone is a
second open connection and fails at `COMMIT`:

```
ERROR:  Incoherent mpp_connection_event: slot 1 (DOC-SLOT) has two connection events in a row,
connection of DOC-OTHER at 1999-07-01 00:00:00+00 after connection of DOC-NEW at
1999-06-15 00:00:00+00; events on one slot must alternate between connection and disconnection
```

Clean up with, in this order (deleting a cell cascades to its connection events, but the
slot and the tracker do not cascade to each other):

```sql
DELETE FROM solar_cell WHERE name LIKE 'DOC-%';
DELETE FROM mpp_tracking_slot WHERE slot_code = 'DOC-SLOT';
DELETE FROM mpp_tracker WHERE name = 'DOC-TRACKER';
```

## Reproduce it as a test

The database tests in `ingestion/tests/test_ingest_db.py` write their rows with the same batch
and transaction shape as `insert_events()`:

* `test_connection_coherence_old_cell_joins_a_slot_with_a_connected_cell` - the reported
  case: the old cell's closed interval before the new cell's open connection is accepted and
  the slot still belongs to the new cell;
* `test_connection_coherence_second_open_connection_is_rejected` (both date orders) - the case
  that must keep failing;
* `test_connection_coherence_overlapping_interval_is_rejected` - a closed interval that runs
  into the connected cell's time window;
* `test_connection_coherence_second_disconnection_is_rejected` - the mirror case of V40;
* `test_connection_coherence_moving_an_event_checks_both_slots` - an `UPDATE` that moves an
  event to another slot validates the slot it leaves and the slot it joins.

What is tested is the SQL, with the batch and transaction shape of `insert_events()`; the
real `insert_events()` was run by hand once with Streamlit stubbed out, and nobody has
submitted the setup tab in a running dashboard.

They need a slot without connection events and clean their own `TEST-COHERENCE-` cells up
again:

```bash
scripts/dev.sh up
INGEST_TEST_DB=1 PGHOST=localhost PGPORT=5440 PGDATABASE=outdoor_dev \
    PGUSER=dev PGPASSWORD=dev pytest -q -k connection_coherence
```

Against a database with the V40 trigger instead of V45,
`test_connection_coherence_old_cell_joins_a_slot_with_a_connected_cell` fails with the
original error, which is how the fix was checked.
