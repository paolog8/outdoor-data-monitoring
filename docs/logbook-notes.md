# Logbook notes

The `logbook_note` table is a logbook for events that concern the whole system rather than a
single measurement: power failures, maintenance, network outages. The schema was drafted in
`docs/drafts/logbook-notes-table.md`; migration `V44` creates both tables.

## Tables

`logbook_note_type` is the lookup of standardized short descriptions. It is seeded with
`Power failure`, `Maintenance` and `Other`; add more with a plain `INSERT`:

```sql
INSERT INTO logbook_note_type (short_description) VALUES ('Network outage');
```

`logbook_note` holds one row per event:

- `start_timestamp`, `end_timestamp` — `TIMESTAMPTZ`, stored in UTC. `end_timestamp` is
  `NULL` while the event is still ongoing; a check requires the end to be at or after the
  start.
- `note_type_id` — the short description, from `logbook_note_type`.
- `description` — free text for the details; may be empty.
- `last_update_time` — refreshed by a trigger on every update, like the other metadata
  tables.

Notes may overlap in time. They are not an append-only event log: correct a wrong entry with
an `UPDATE`, and fill in `end_timestamp` when an ongoing event finishes.

## Writing entries

The dashboard has no logbook page yet, so entries are written in SQL or pgAdmin. Times are
written with their offset or as UTC; both are stored as `TIMESTAMPTZ`.

A finished event:

```sql
INSERT INTO logbook_note (start_timestamp, end_timestamp, note_type_id, description)
SELECT '2026-11-26 08:15+01', '2026-11-26 09:40+01', id,
       'Power failure on the outdoor pc; the UPS kept the measurement running.'
FROM   logbook_note_type
WHERE  short_description = 'Power failure';
```

An ongoing event, finished later:

```sql
INSERT INTO logbook_note (start_timestamp, note_type_id, description)
SELECT '2026-11-26 14:00+01', id, 'Cleaning the tracker and the reference cells.'
FROM   logbook_note_type
WHERE  short_description = 'Maintenance';

UPDATE logbook_note SET end_timestamp = '2026-11-26 15:30+01' WHERE id = <id>;
```

To read the logbook:

```sql
SELECT n.start_timestamp, n.end_timestamp, t.short_description, n.description
FROM   logbook_note n
JOIN   logbook_note_type t ON t.id = n.note_type_id
ORDER BY n.start_timestamp DESC;
```

## Deployment

Flyway applies `V44` with the other migrations on `docker compose up`. The hub repository
keeps a copy of each edge migration offset by +3, so the port needs a
`V47__create_logbook_notes_tables.sql` under `db/outdoor_migrations/` after this migration is
merged. The steps for the outdoor pc are tracked separately.
