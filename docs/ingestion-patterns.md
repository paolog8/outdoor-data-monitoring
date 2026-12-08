# Ingestion Patterns

## Pipeline architecture

The ingestion service (`ingestion/`) is split into one module per data type. `ingest.py` is the entry point and thin orchestrator; everything else is self-contained.

```
ingestion/
  constants.py     — shared constants and compiled regexes (BOARDS, CHANNELS, *_FILE_RE, LOCAL_TZ, …)
  timeutil.py      — local_to_utc(): converts the naive local timestamps of the export files to UTC
  db.py            — get_connection() — reads PG* env vars, returns a psycopg2 connection;
                     acquire_run_lock(), release_run_lock() — one ingestion run at a time
  registry.py      — ensure_registry(), build_slot_map(), upsert_{temperature,irradiance,spectral}_sensor()
  mpp.py           — parse_file(), ingest_file(), ingest_mpp_folder()
  temperature.py   — parse_temperature_file(), ingest_temperature_measurements(), ingest_temperature_folder(),
                     parse_temperature_csv(), ingest_temperature_csv_folder() (early export format)
  irradiance.py    — parse_irradiance_file(), ingest_irradiance_measurements(), ingest_irradiance_folder()
  spectral.py      — parse_spectral_file(), ingest_spectral_measurements(), ingest_spectral_file(),
                     discover_pending_spectral_files()
  ingestion_log.py — start_ingestion_log(), finish_ingestion_log() (a dry run writes nothing)
  ingest.py        — discover_pending_folders(), unmatched_files(), process_folder(), main()
```

Each data-type module is fully self-contained: it owns its parser, its DB writer, and (if needed) its sensor-registry upsert. `ingest.py` imports the folder-level functions and wires them together inside `process_folder`.

## Export folders and timestamps

- **An export folder is not a day.** `data_YYYYMMDD` is one export made on that date; it holds
  everything recorded since the previous export. Consecutive exports are contiguous.
- **Two layouts.** Daily exports keep their files in `data_YYYYMMDD/data/`
  (`output_board<N>_channel<M>.txt`, `m7004_ID_<hex>.txt`, `PT-104_channel_<NN>.txt`). The early
  exports, `all_YYYYMMDD/`, hold the files directly in the folder and use one
  `TemperatureLog*.csv` for all temperature sensors (see "Temperature ingestion"). Other files in
  those folders (`IDs___*.csv`, `errorLog*.txt`, `event_log.txt`, `.picolog` archives, zips) are
  not ingested.
- **Unknown files are reported.** After a folder is ingested, every file that no module claimed is
  logged as a warning (`Not ingested, no file type matches it: <folder>/<file>`) unless it matches
  `IGNORED_FILE_RE` in `constants.py`, the list of files the exporters write next to the data. A
  new export format therefore shows up in the log instead of being skipped silently, which is how
  the sun tracker file stayed unread for months. When a new exporter file turns up in the log,
  add a parser for it or add its name to `IGNORED_FILE_RE`.
- **The ingestion log decides what is read again.** Every attempt writes a `started` row to
  `ingestion_log` and ends it as `completed` or `failed` (`ingestion_log.py`); only `completed`
  folders and files are skipped by later runs. A run that starts also closes the `started` rows
  of runs that were killed before they could record an outcome
  (`close_interrupted_runs()` marks them `failed` with `interrupted: the run ended without
  recording an outcome`); only the holder of the run lock writes `started` rows, so a leftover
  is never a run in progress. A `DRY_RUN=true` run writes no `ingestion_log`
  row at all: it parses the files and logs what it would insert, and the folder or file stays
  pending, so the real run after it reads everything. It does still upsert sensors it meets for
  the first time, so "dry" means "no measurements and no log progress". Each file ends with
  `[DRY RUN] Parsed <n> <type> rows from <folder>/<file>, nothing written`; the real run logs
  `Committed <m> new <type> rows ... (parsed <n>)`, and `<m>` is 0 when the rows were already
  there.
- **Only one run at a time.** `main()` takes the database advisory lock
  (`db.acquire_run_lock()`, session-wide, key `INGESTION_LOCK_KEY`) and returns immediately
  with a warning if another run holds it; the lock is gone as soon as the connection closes,
  so a crashed run cannot leave a stale lock behind. That covers the hourly cron run, the run
  on container start and a manual `docker compose run`.
- **Timestamps are local time.** The measurement software writes naive timestamps in the PC's
  local time (Europe/Berlin). Every parser converts them with `timeutil.local_to_utc()`, so the
  database holds the matching UTC instant. Do not attach `timezone.utc` to a parsed timestamp.
  The system only records during the day, so the repeated hour at the end of summer time holds no
  data; if it did, the first occurrence would be used.

## Adding a new sensor type

Work through these steps in order. Each step maps to exactly one file unless noted.

### 1. DB migration

Create a new Flyway migration (`V{N}__<description>.sql`) that adds:

- A subtype table inheriting from `sensor`:
  ```sql
  CREATE TABLE my_sensor (
      id            BIGINT PRIMARY KEY REFERENCES sensor(id),
      name          TEXT NOT NULL,
      model         TEXT,
      serial_number TEXT UNIQUE,   -- used as the upsert key
      ...
  );
  ```
- A hypertable for measurements:
  ```sql
  CREATE TABLE my_measurement (
      timestamp     TIMESTAMPTZ NOT NULL,
      my_sensor_id  BIGINT NOT NULL REFERENCES my_sensor(id),
      value         DOUBLE PRECISION NOT NULL,
      ...
      UNIQUE (my_sensor_id, timestamp)
  );
  SELECT create_hypertable('my_measurement', 'timestamp');
  ```
- Any UNIQUE constraints or indexes needed for idempotent upserts.

### 2. constants.py — filename regex

Add a compiled regex that matches the new sensor's data files:

```python
MY_SENSOR_FILE_RE = re.compile(r"^my_device_(\w+)\.txt$")
```

Import it in the new module via `from constants import MY_SENSOR_FILE_RE`.

### 3. New module `my_sensor.py`

Create `ingestion/my_sensor.py` with three functions:

**`parse_my_sensor_file(file_path) -> list`**
Returns a list of tuples, one per data row. Skips malformed rows with `logger.warning`.
Follow the same TSV-reader pattern as `parse_temperature_file` in `temperature.py`.

**`ingest_my_sensor_measurements(cur, sensor_id, rows, batch_size, dry_run) -> int`**
Batch-inserts via `psycopg2.extras.execute_values` with `ON CONFLICT (my_sensor_id, timestamp) DO NOTHING`.
Returns the row count actually written (`cur.rowcount`).

**`ingest_my_sensor_folder(conn, folder_path, batch_size, dry_run) -> int`**
Iterates the folder, matches filenames with `MY_SENSOR_FILE_RE`, calls the upsert (step 4),
parses, inserts in one transaction per file, rolls back and re-raises on failure.

### 4. registry.py — sensor upsert

Add `upsert_my_sensor(conn, serial_number) -> int`:

```python
def upsert_my_sensor(conn, serial_number: str) -> int:
    with conn.cursor() as cur:
        cur.execute("SELECT id FROM my_sensor WHERE serial_number = %s", (serial_number,))
        row = cur.fetchone()
        if row:
            return row[0]
        cur.execute("INSERT INTO sensor (sensor_type) VALUES ('my_sensor') RETURNING id")
        parent_id = cur.fetchone()[0]
        cur.execute(
            "INSERT INTO my_sensor (id, name, serial_number) VALUES (%s, %s, %s) RETURNING id",
            (parent_id, f"my_device_{serial_number}", serial_number),
        )
        sensor_id = cur.fetchone()[0]
    conn.commit()
    return sensor_id
```

Import this in `my_sensor.py`: `from registry import upsert_my_sensor`.

### 5. ingest.py — wire into process_folder

Add one import and one line inside `process_folder`:

```python
from my_sensor import ingest_my_sensor_folder

# inside process_folder:
n += ingest_my_sensor_folder(conn, folder_path, batch_size, dry_run)
```

If the new sensor stores files outside the standard folder layout (like spectral), add a
`discover_pending_*` function in the new module and call it separately from `main()`.

### 6. Verify end-to-end

```bash
# Syntax check
python -m py_compile ingestion/my_sensor.py

# Dry run against real data (no DB writes)
DRY_RUN=true DATA_ROOT=/path/to/data docker compose run --rm ingestion

# Full run
DATA_ROOT=/path/to/data docker compose run --rm ingestion
```

Check `ingestion_log` for `status='completed'` entries and `rows_inserted > 0`.

---

## MPP Measurement

Not every slot is wired in every export: `ingest_mpp_folder()` reports the files it did not
find once per folder, as a count on the warning level (`24 of 240 MPP files missing in ...`)
followed by their names on one info line. One warning per file would bury the rest of the log
(the old exports have 205 missing board/channel files each, a current daily export 24).

The `mpp_measurement` hypertable references `mpp_tracking_slot` by integer id. Since device data arrives identified by `(mpp_tracker_id, slot_code)` rather than an id, use the following single-statement pattern to resolve the slot and insert the measurement in one DB round trip — no application-side id lookup needed.

```sql
INSERT INTO mpp_measurement (timestamp, mpp_tracking_slot_id, voltage, current, power)
SELECT
    $timestamp,
    s.id,
    $voltage,
    $current,
    $power
FROM mpp_tracking_slot s
WHERE s.mpp_tracker_id = $tracker_id   -- BIGINT id of the tracker
  AND s.slot_code      = $slot_code;   -- e.g. 'PC01_board01_channel01'
```

This resolves via the unique index on `(mpp_tracker_id, slot_code)` — a fast, indexed lookup.

## Input file column order

MPP files (`output_board?_channel?.txt`) are tab-separated with columns:

```
timestamp    power [mW]    current [mA]    voltage [V]
```

Note: the DB insert order is `(voltage, current, power)` — reorder when mapping from file columns.

## Temperature ingestion

Temperature files (`m7004_ID_<hex>.txt`) are tab-separated with columns:

```
timestamp    temperature[°C]
```

Sensor identity comes from the hex serial number in the filename. Sensors are upserted into
`temperature_sensor` using `serial_number` as the unique key
(constraint `uq_temperature_sensor_serial_number`).

### Early format (`all_*` folders)

`TemperatureLog*.csv` is comma-separated with one column per sensor:

```
time, A100000A109B7628, 3900000A10BB0D28
2021-11-19T17:21:12,12.5,12.5
```

The sensor serials are the column names, stripped of the space after the comma. Empty, invalid
and NaN cells are skipped. Rows go through the same `ingest_temperature_measurements()` writer.

```sql
INSERT INTO temperature_measurement (timestamp, temperature_sensor_id, temperature)
VALUES %s
ON CONFLICT (temperature_sensor_id, timestamp) DO NOTHING;
```

## Irradiance ingestion

Irradiance files (`PT-104_channel_??.txt`, see below for the sun tracker) are tab-separated with columns:

```
timestamp    raw_value[uV]    irradiance[W/m²]
```

Sensor identity comes from the channel number in the filename (stored as `serial_number =
'channel_NN'`). Sensors are upserted into `irradiance_sensor` using `serial_number` as the
unique key (constraint `uq_irradiance_sensor_serial_number`).

The sun tracker (EKO M-Box) writes `mbox_ID_<serial>.txt`, with blanks before the extension
(`mbox_ID_S19057654       .txt`). It has the same three columns, but the second one is a
decimal in mV (`43.412`) instead of an integer in nV. The serial comes from the file name and
is looked up in `irradiance_sensor` (an unknown serial is registered as `MBox_<serial>`); the
raw value is multiplied by 1,000,000 and rounded, so `raw_value` has the same unit as for
the PT-104 channels. The mV unit is inferred by comparing with a PT-104 channel measured at
the same time, not from documentation. Any other file name in the folder is ignored.

```sql
INSERT INTO irradiance_measurement (timestamp, irradiance_sensor_id, irradiance, raw_value)
VALUES %s
ON CONFLICT (irradiance_sensor_id, timestamp) DO NOTHING;
```

## Spectral ingestion

Spectral files are EKO WISER 35 CSVs placed in `data/spectral_data/<YEAR>/<YYYYMMDDH*.CSV>`.
Each file contains one hour of measurements at 5-minute intervals for two sensor heads:
MS-711 (short wavelengths, ~300–1117 nm) and MS-712 (long wavelengths, ~882–1800 nm).
Older exports (e.g. 2018) add a third, instrument-merged column per timestamp named
`Merge`. The three are separate sensors of equal standing, each stored in its own
`spectral_sensor` row; no combined spectrum is derived (see "No combined spectrum").
To compare export generations, `scripts/spectral_file_summary.py <dir>` prints the
instrument name (Memo), the active range of every sensor and the wavelength grid — one
example file per instrument name, or every file with `--all`. The file header has no
serial or head ID to show.

### File format

The CSV has 8 header rows followed by wavelength data:

```
Row 0: Date          — date value at odd columns (e.g. '2026/02/01'); even columns empty
Row 1: Time          — timestamp at odd columns; even columns empty
Row 2: Memo          — instrument name ('EKO WISER 35')
Row 3: Sensor        — model name per column ('MS-711', 'MS-712' or 'Merge'), all filled
Row 4: Exposure Time — integer ms per column
Row 5: Sensor Temp.  — float °C per column
Row 6: Power(V)      — float V per column
Row 7: Column labels — only in older exports ('Wavelength(nm)', 'Irradiance(W/m2/um)' x N)
Row 7/8+: Data       — col 0 = wavelength (nm); the other columns = irradiance (W/m²/µm) or empty
```

Columns 1–24 represent 12 timestamps × 2 sensors, interleaved: MS-711, MS-712, MS-711, MS-712, …

Empty cells indicate that a wavelength is outside the sensor's active range and are not stored.

### Storage model

The **wavelength axis** is a hardware property of each sensor and is stored once in `spectral_sensor.wavelengths_nm[]` on first ingestion. Each measurement row stores only the aligned irradiance array:

```
spectral_sensor:     wavelengths_nm = [300.00, 301.00, ..., 1117.00]   (MS-711 example)
spectral_measurement: irradiance_w_m2_um = [0.37, 0.47, ..., 6.92]    (one array per timestamp)
```

Sensor identity is determined by model name (serial_number = model name), so there is one
`spectral_sensor` row per sensor head. The axis is written on first ingestion; every file
is checked against it before its first measurement row is written, and a file whose axis
differs (other range or resolution) fails with a `wavelength axis mismatch` in
`ingestion_log` instead of storing misaligned arrays. The comparison uses the two decimals
of `NUMERIC(7,2)`, which is the precision the column keeps.

```sql
INSERT INTO spectral_measurement
    (timestamp, spectral_sensor_id, irradiance_w_m2_um, exposure_time_ms, sensor_temp_c, power_v)
VALUES %s
ON CONFLICT (spectral_sensor_id, timestamp) DO NOTHING;
```

### Reconstruct a spectrum from stored arrays

```sql
-- Full spectrum for both sensors at a given timestamp
SELECT s.model, w.wavelength_nm, m.irr
FROM spectral_measurement m
JOIN spectral_sensor s ON s.id = m.spectral_sensor_id
JOIN LATERAL unnest(s.wavelengths_nm, m.irradiance_w_m2_um) AS w(wavelength_nm, irr) ON true
WHERE m.timestamp = '2026-02-01 12:00:00+00'
ORDER BY s.model, w.wavelength_nm;
```

### Selecting a spectrum

Each column of the file is its own sensor and its own `spectral_sensor` row. Query one
sensor by model:

```sql
SELECT w.wavelength_nm, w.irr
FROM spectral_measurement m
JOIN spectral_sensor s ON s.id = m.spectral_sensor_id
JOIN LATERAL unnest(s.wavelengths_nm, m.irradiance_w_m2_um) AS w(wavelength_nm, irr) ON true
WHERE m.timestamp = '2026-02-01 12:00:00+00'
  AND s.model = 'MS-711'
ORDER BY w.wavelength_nm;
```

To overlay the heads, select both (or all three, where `Merge` exists) and keep them
apart with `ORDER BY s.model, w.wavelength_nm` instead of combining their arrays.

### No combined spectrum

Do not add MS-711 and MS-712: their ranges overlap between ~882 and ~1117 nm, so a sum
roughly doubles the irradiance there. The 2018 files' `Merge` column is not a sum either:
below 882 nm it follows MS-711, above 1117 nm MS-712, and in the overlap it is close to
but not equal to MS-711 (645.33 from MS-711, 607.65 from MS-712, 644.58 stored in
`Merge`). It is an instrument-side merged spectrum with its own correction.

No combined spectrum is therefore derived at ingestion or documented here. How to derive
one from the two heads — including whether `Merge` can be reproduced in SQL — is still
an open question; until it is settled, select the heads separately.

### Ingestion tracking

Spectral files are tracked in `ingestion_log` using keys of the form `spectral:<YEAR>/<FILENAME>`
(e.g. `spectral:2026/2026020112.CSV`). This namespaces them from folder-based MPP/temperature/
irradiance keys in the same table.

## Querying measurements for a solar cell

### What the function does

`mpp_measurements_for_cell` hides the complexity of the hardware schema. MPP data is stored per tracker slot, not per cell — and a cell can move between slots over time. The function automatically finds every interval when the named cell was connected, scopes the measurements to those intervals, and returns them in a single result set. You never need to know which slot a cell was on.

```sql
-- Every measurement ever taken for 'Cell_A'
SELECT * FROM mpp_measurements_for_cell('Cell_A');

-- Restrict to a time window
SELECT * FROM mpp_measurements_for_cell('Cell_A', '2024-06-01', '2024-07-01');
```

### Output columns

| Column | Type | Meaning |
|---|---|---|
| `timestamp` | `TIMESTAMPTZ` | Timestamp of the measurement (or bucket start when downsampling) |
| `mode_code` | `TEXT` | Connection mode: `'mpp_tracking'`, `'short_circuit'`, or `'open_circuit'` |
| `voltage` | `DOUBLE PRECISION` | Voltage in Volts |
| `current_a` | `DOUBLE PRECISION` | Current in Amps |
| `power_mw` | `DOUBLE PRECISION` | Power in milliWatts |

### Downsampling with `time_bucket`

Raw data can be collected at high frequency (e.g. every second). For plots or exports covering hours or days, returning every raw point is slow and more data than you need.

TimescaleDB provides `time_bucket(interval, timestamp)`, which works like rounding a timestamp down to the nearest fixed boundary:

```
time_bucket('1 hour',    '2024-06-15 14:37:22+00')  →  '2024-06-15 14:00:00+00'
time_bucket('5 minutes', '2024-06-15 14:37:22+00')  →  '2024-06-15 14:35:00+00'
```

All raw rows that land in the same bucket are grouped together and averaged. The function accepts an optional fourth argument `p_bucket_interval` that activates this mode:

```sql
-- One averaged row per minute
SELECT * FROM mpp_measurements_for_cell('Cell_A', '2024-06-01', '2024-06-02', '1 minute');

-- One averaged row per hour
SELECT * FROM mpp_measurements_for_cell('Cell_A', '2024-06-01', '2024-07-01', '1 hour');

-- One averaged row per day
SELECT * FROM mpp_measurements_for_cell('Cell_A', '2024-01-01', '2025-01-01', '1 day');

-- 10-second buckets, no time window restriction
SELECT * FROM mpp_measurements_for_cell('Cell_A', p_bucket_interval => '10 seconds');
```

The last example uses a **named argument** (`p_bucket_interval => ...`) to skip the `p_start`/`p_end` positional arguments without having to supply them explicitly.

## Attaching sensor data to MPP measurements

`mpp_measurements_with_sensors_for_cell` wraps `mpp_measurements_for_cell` and adds `temperature_c` / `irradiance_w_m2` columns, sourced from whichever temperature/irradiance sensors were associated with the cell (via `sensor_association_event`) at the time of each reading. Same signature and downsampling behaviour as `mpp_measurements_for_cell`:

```sql
SELECT * FROM mpp_measurements_with_sensors_for_cell('Cell_A');
SELECT * FROM mpp_measurements_with_sensors_for_cell('Cell_A', '2024-06-01', '2024-07-01', '1 hour');
```

Raw path matches each MPP reading to the sensor reading at the exact same timestamp (sensors are sampled on the same clock as `mpp_measurement`); bucketed path averages sensor readings into the same buckets as the MPP data. If no temperature or irradiance sensor was associated with the cell at that time, or none was sampled at that exact timestamp, the corresponding column is `NULL` — there's no fallback to a site-wide/global sensor (see backlog item on per-cell irradiance for PCE).

Spectral sensors are not included — their measurements are per-wavelength arrays, not a scalar, so they don't fit this row shape.

In bucketed mode:
- `timestamp` is the **start** of the bucket window, not the exact time of any individual measurement.
- `voltage`, `current_a`, `power_mw` are the **averages** of all raw values that fell in that window.
- `mode_code` is the **most frequent** mode in the window (almost always a single mode, but edge cases around reconnection events are handled gracefully).

### Choosing a bucket width

- Match the bucket width to your display resolution. A 24-hour plot with one point per pixel needs at most ~1000 buckets — `'1 minute'` or `'5 minutes'` is usually enough.
- Do not go smaller than your data collection interval. If data is recorded every 5 seconds, a `'1 second'` bucket would return the same data as raw with added overhead.
- Typical choices: `'10 seconds'` for real-time monitoring, `'1 minute'` for hourly views, `'1 hour'` for multi-day overviews, `'1 day'` for long-term trends.

## Querying all measurements for an experiment

`measurements_for_experiment` (V41) returns MPP + sensor measurements for every solar cell
attached to a named experiment (via `solar_cell_experiment`), in one call. Same
`p_start`/`p_end`/`p_bucket_interval` signature as `mpp_measurements_for_cell`:

```sql
SELECT * FROM measurements_for_experiment('Exp1');
SELECT * FROM measurements_for_experiment('Exp1', '2024-06-01', '2024-07-01', '1 minute');
```

It does **not** return one wide row per timestamp with a `power_<cell>` / `<sensor>_<quantity>_<cell>`
column per cell — a Postgres function's `RETURNS TABLE` column list is fixed at creation time, but
which cells (and which sensors) belong to an experiment varies over time and across experiments.
Instead it returns a long/tidy table, one row per `(timestamp, cell_name, series_name)`:

| Column | Type | Meaning |
|---|---|---|
| `timestamp` | `TIMESTAMPTZ` | Timestamp of the measurement (or bucket start when downsampling) |
| `cell_name` | `TEXT` | Which solar cell this row belongs to |
| `series_name` | `TEXT` | `'power'`, `'current'`, `'voltage'`, or `'<sensor name>_<quantity>'` (e.g. `'TempSensor01_temperature'`) for sensor readings |
| `value` | `DOUBLE PRECISION` | The measurement value |

Sensor series are named after the actual associated sensor (not just its type), because a cell's
associated sensor can change over time (`sensor_association_event`) — different time ranges for the
same cell may legitimately come from different physical sensors. Spectral sensors are excluded, same
reasoning as `mpp_measurements_with_sensors_for_cell`.

To get the wide shape (one column per cell/series) for plotting or export, pivot client-side:

```python
df.pivot_table(index='timestamp', columns=['cell_name', 'series_name'], values='value')
```

Raw MPP readings and raw sensor readings across different cells are **not** necessarily on the same
clock — tracker slots are sampled sequentially, and sensors on their own interval. Pivoting raw
(`p_bucket_interval` omitted) output to wide will therefore be sparse (mostly NaN, one non-null value
per row). Pass `p_bucket_interval` to get one averaged row per `time_bucket`, aligned across all
cells/sensors — this is what you want for any multi-cell wide comparison.

### Getting a wide table instead

`measurements_for_experiment_wide` (V42) returns the same data reshaped to one row per timestamp,
still as a normal queryable table (works in psql, DBeaver, `pd.read_sql`, ...) — it packs the
per-cell/series values for each timestamp into a single `JSONB` column instead of a fixed set of
`DOUBLE PRECISION` columns, since the column *set* still varies per experiment (same constraint as
V41) and can't be the function's static return type:

```sql
SELECT * FROM measurements_for_experiment_wide('Exp1', NULL, NULL, '1 minute');
--        timestamp        |                          series
-- ------------------------+-----------------------------------------------------------
--  2024-01-01 00:00:00+00 | {"Cell_A_power": 6, "Cell_A_current": 0.01, ...}
```

This is the one to reach for by default — one query, no pivoting step. psycopg2 (and therefore
`pandas.read_sql`) deserializes `JSONB` into a native Python `dict` automatically, so flattening to a
wide DataFrame is one line:

```python
df = pd.read_sql(
    "SELECT * FROM measurements_for_experiment_wide(%s, %s, %s, %s)",
    conn, params=['Exp1', None, None, '1 minute'],
)
wide = pd.json_normalize(df['series']).set_index(df['timestamp'])
```

As with V41, pass `p_bucket_interval` — without it, different cells'/sensors' readings rarely land
on the same timestamp, so most rows' `series` would have only one key.

For a genuinely flat table (real `power_<cell>`-style `DOUBLE PRECISION` columns, not a JSONB blob
— e.g. for Excel, or a large CSV export where JSON keys repeated on every row would bloat the file),
use `scripts/export_experiment_wide_csv.sql` instead. It pivots via the `tablefunc` extension's
`crosstab()` in two plain SQL statements (no `psql`-specific meta-commands, works from any SQL
client): the first discovers the column list, you paste it into the second, which returns the wide
result set directly. This is unavoidably two steps — in Postgres (as in SQL Server/Oracle's `PIVOT`),
a query's column list must be fixed before it runs, and which cells/sensors are in an experiment
isn't known until you've looked.

---

## Solar cell and connection tracking

`solar_cell` and `mpp_connection_mode` are manually managed reference tables — they are not
populated by the ingestion pipeline.

`mpp_connection_event` is an append-only event log. Current connection state is always derived
by finding the latest event for a given cell or slot — there is no separate "current state" table.

A deferred constraint trigger (`trg_check_mpp_connection_event_coherence`, a per-row `BEFORE`
trigger in V40, deferred to `COMMIT` in V45) enforces that, per `mpp_tracking_slot_id`,
`event_type` strictly alternates between `'connection'` and `'disconnection'` when the slot's
events are ordered by `(timestamp, id)`. This rejects a `'connection'` event while a slot already
has an unresolved `'connection'` (and the mirror case of an extra `'disconnection'`), including
backfilled events landing inside an already-resolved interval.

The check runs over the whole history of the affected slot at the end of the transaction, not
row by row, because one submit writes a pair of rows: the Events setup tab writes a cell's
`'connection'` before its `'disconnection'`. Connecting an old cell to a slot whose cell is
still connected therefore needs the pair in one transaction - the interval has to end before
the connected cell's connection - and is accepted, while a second open connection or an
overlapping interval is still rejected and rolls the submit back. Writing such a pair as two
separate transactions fails. The reproduction, the exact errors and the database tests are in
[docs/mpp-connection-coherence.md](mpp-connection-coherence.md).

Event timestamps entered in the dashboard are local (`Europe/Berlin`) and stored as UTC, and a date
with no time of day means the start of that day: `00:00` for a disconnection, `00:01` for a
connection (`dashboard/event_time.py`). The minute of separation is deliberate. A cell leaving a slot
and the next one taking it over on the same date otherwise both land on that day's boundary, and the
newer `'connection'` sorts before the older `'disconnection'` - two open connections, which the
trigger rejects. The cost is the outgoing cell's last day, which the operator can keep by giving the
disconnection a time. On a database that still has the per-row V40 trigger, `insert_events()` also
sorts its batch so the disconnection is written first; under V45's deferred check the order no
longer matters.

### Derive current connection state

**What cell is currently in slot X?**

```sql
SELECT e.solar_cell_id, c.name, e.mode_id, m.code AS mode, e.specification, e.timestamp
FROM mpp_connection_event e
JOIN solar_cell c ON c.id = e.solar_cell_id
LEFT JOIN mpp_connection_mode m ON m.id = e.mode_id
WHERE e.mpp_tracking_slot_id = $slot_id
ORDER BY e.timestamp DESC
LIMIT 1;
-- Returns NULL (no rows) if no events exist, or check that event_type = 'connection'
-- to confirm the slot currently has a cell (not just disconnected).
```

**What slot is cell X currently connected to?**

```sql
SELECT e.mpp_tracking_slot_id, s.slot_code, e.mode_id, m.code AS mode, e.timestamp
FROM mpp_connection_event e
JOIN mpp_tracking_slot s ON s.id = e.mpp_tracking_slot_id
LEFT JOIN mpp_connection_mode m ON m.id = e.mode_id
WHERE e.solar_cell_id = $cell_id
ORDER BY e.timestamp DESC
LIMIT 1;
-- Check event_type = 'connection' to confirm cell is currently connected.
```

Both queries use the `(solar_cell_id, timestamp DESC)` and `(mpp_tracking_slot_id, timestamp DESC)`
indexes on `mpp_connection_event` respectively.

## Sensor association tracking

`sensor_association_event` is a manually managed append-only event log — not populated by the
ingestion pipeline. It links any sensor type to a solar cell via the `sensor` parent table.

Current association state is derived by finding the latest event, same pattern as
`mpp_connection_event`.

### Derive current sensor association

**Which temperature sensor is currently monitoring cell X?**

```sql
SELECT ts.name, ts.serial_number, e.specification, e.timestamp
FROM sensor_association_event e
JOIN temperature_sensor ts ON ts.sensor_id = e.sensor_id
WHERE e.solar_cell_id = $cell_id
ORDER BY e.timestamp DESC
LIMIT 1;
-- Check event_type = 'association' to confirm currently active.
```

Replace the JOIN with `irradiance_sensor` for irradiance sensor queries.

**All sensors (any type) currently associated with cell X:**

```sql
SELECT s.sensor_type, e.sensor_id, e.timestamp
FROM sensor_association_event e
JOIN sensor s ON s.id = e.sensor_id
WHERE e.solar_cell_id = $cell_id
  AND e.event_type = 'association'
ORDER BY e.timestamp DESC;
```

This cross-type query works without UNION because all sensor types share the `sensor` parent table.
