# Logbook notes table — schema draft

Drafted 2026-11-26.

A logbook for system-wide events that are metadata for the whole database rather than
measurements of one cell: a power failure, maintenance work, a network outage, anything an
operator wants to remember when reading the data later. Each entry has a start and an end
timestamp, a short standardized description chosen from a lookup table and a free-text long
description.

## Tables

### `logbook_note_type` (lookup)

| Column | Type | Notes |
|---|---|---|
| `id` | `SERIAL` | primary key |
| `short_description` | `TEXT NOT NULL` | unique; the standardized short text shown for an entry |
| `last_update_time` | `TIMESTAMPTZ NOT NULL DEFAULT now()` | same convention as the other metadata tables (V43) |

The lookup value is itself the short description, so there is no separate `code` column: no
application logic branches on the value, and a human-readable value is what an entry should
show. If a stable machine key is ever needed, a `code` column can be added later.

Initial rows:

- `Power failure`
- `Maintenance`
- `Other`

New kinds are added with a plain `INSERT`, without a schema migration, like
`solar_cell_group_type` and `mpp_connection_mode`.

### `logbook_note`

| Column | Type | Notes |
|---|---|---|
| `id` | `BIGSERIAL` | primary key |
| `start_timestamp` | `TIMESTAMPTZ NOT NULL` | when the event began |
| `end_timestamp` | `TIMESTAMPTZ` | when it ended; `NULL` while it is still ongoing |
| `note_type_id` | `INTEGER NOT NULL` | references `logbook_note_type(id)` |
| `description` | `TEXT NOT NULL DEFAULT ''` | free text, the long description |
| `last_update_time` | `TIMESTAMPTZ NOT NULL DEFAULT now()` | same convention as the other metadata tables (V43) |

Constraints and indexes:

- `CHECK (end_timestamp IS NULL OR end_timestamp >= start_timestamp)`; equal timestamps are
  allowed for an instantaneous note.
- Index on `start_timestamp` for the usual "show the logbook in time order" and
  "what overlaps this measurement window" queries.
- Index on `note_type_id` for the foreign-key join and for filtering by kind.
- No uniqueness constraints: two power failures in one day are two entries. Overlaps are
  allowed on purpose (maintenance can happen during a power failure), so no exclusion
  constraint on the time range either.
- No link to `solar_cell`, `sensor` or `experiment`: the notes describe the system, not a
  single object. If a link is needed later it can be added as a nullable reference.

## Decisions and rationale

- **`TIMESTAMPTZ`, stored in UTC.** All timestamps in this database are timezone-aware since
  V34/V35; users enter local time in the dashboard and the application converts it, as the
  ingestion does with `local_to_utc()`.
- **`end_timestamp` nullable.** A power failure is recorded when it starts and its end is
  filled in afterwards, so requiring both values would mean either inventing an end or
  editing the entry later. An ongoing entry has `end_timestamp IS NULL`. If the logbook
  should only accept finished events, change the column to `NOT NULL`; nothing else depends
  on the nullability.
- **The lookup is required** (`note_type_id NOT NULL`). The standardized short description is
  the point of the table; a free-text-only entry can use the `Other` row and put the detail
  in `description`.
- **`description` may be empty.** The short description alone is often enough (a one-minute
  power failure); the check only keeps the column itself `NULL`-free.
- **Mutable rows with `last_update_time`.** A note can be corrected or its end filled in,
  which is different from the append-only event logs of connections and sensor associations.
  The V43 trigger records the change.
- **No dashboard page in this change.** Entries can be written in SQL or pgAdmin for now; a
  Streamlit tab would be a separate task. Grafana can read the table once it is on the hub.

## Open points

- Wording and the complete set of initial short descriptions (`Power failure`, `Maintenance`,
  `Other`) are a first guess; more kinds can be added with an `INSERT`.
- The hub repository keeps a copy of every edge migration with version numbers offset by +3,
  so this migration needs a `V47` copy under `db/outdoor_migrations/` there when it is ported
  (see the README).
