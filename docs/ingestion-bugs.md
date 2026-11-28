# Ingestion bugs: `data_20260803` and `data_20260813`

Two failures were captured from the production `ingestion_log` on 2026-11-20:

- `data_20260803` fails with `name 'csv' is not defined`.
- `data_20260813` is stuck in `started`.

This note records what was reproduced, what caused each one, and what to look at next. The
first bug has a code fix that is already on `main`; the second one can only be confirmed on
the outdoor pc, because it needs the production `ingestion_log` and the container history.

## Where ingestion failures are visible

The System Overview dashboard reads the replicated `ingestion_log` in two tables:
**Ingestion Runs (edge)** lists the 20 most recent rows with their status and error message,
and **Failed Ingestion Runs (edge)** lists every `failed` row, newest first, with no row limit.
The second table keeps a failure visible after enough successful folders have pushed it out of
the recent list, however many there are. Both panels come from
`grafana/dashboards/system-overview.json` in this repository.

## `data_20260803`: `name 'csv' is not defined`

### Reproduction

The export is in the project folder under `data/mppt_temp_irr/data_20260803/data/`. From the
repository root, run the parser of the code as it was before the fix against its PT-104 file:

```bash
git show 7615be3^:ingestion/irradiance.py > /tmp/irradiance_old.py   # version without the import
PYTHONPATH=ingestion python3 - <<'EOF'
import importlib.util
spec = importlib.util.spec_from_file_location("irradiance_old", "/tmp/irradiance_old.py")
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)                                        # needs psycopg2-binary
mod.parse_irradiance_file(
    "data/mppt_temp_irr/data_20260803/data/PT-104_channel_01.txt")
EOF
```

Result: `NameError: name 'csv' is not defined`. The same file with the current code parses
21,635 rows (first row 2026-07-23T18:22:32 local -> 2026-07-23T16:22:32Z), and
`PT-104_channel_03.txt` another 21,635.

### Cause

`544ae38 Split ingestion script by measurement type` (2026-05-06) moved the irradiance parser
out of the old single `ingest.py` into `ingestion/irradiance.py` and left the `import csv` line
behind. `parse_irradiance_file()` therefore raised `NameError` on its first line of data, for
every `PT-104_channel_<NN>.txt` file it read.

Folder ingestion calls the parsers in the order MPP, temperature, irradiance
(`ingest.process_folder()`). Each file is committed in its own transaction, so an export that
failed this way still has its MPP and temperature rows in the database; the irradiance rows are
missing. The ingestion then records the folder as `failed` with the error message and leaves it
pending, so the next hourly run repeats MPP and temperature (upserts, no new rows) and fails
again at the first PT-104 file.

The bug was present on `main` from 2026-05-06 until `7615be3 Add csv import to irradiance.py
for file parsing` (2026-08-13). Any export ingested by an image built in that window failed
this way; whether older exports were affected depends on which image was running, and the
`ingestion_log` answers that:

```sql
SELECT folder_name, count(*), min(started_at), max(started_at)
FROM ingestion_log
WHERE status = 'failed' AND error_message = 'name ''csv'' is not defined'
GROUP BY folder_name ORDER BY min(started_at);
```

On the pc (2026-11-25) that returns two folders only — `data_20260803` with 229 failed rows and
`data_20260813` with 5 — so no export older than the August ones was affected, and the hourly
retry kept the folders pending the whole time.

### Why the tests did not catch it

The parser tests were added later (`cc474d3 Convert local export timestamps to UTC, support
early export folders, add tests and CI job`), after the fix. They cover `parse_irradiance_file()`
with a fixture, and the daily-export database test ingests a `PT-104_channel_01.txt`, so the
same mistake would fail now. `test_data_20260803_export_files_are_all_parsed` in
`ingestion/tests/test_parsers.py` parses every file type of that export under its real file
names; with the import removed from `irradiance.py` it fails with the production error.

### Confirmed on the production pc (2026-11-25)

The image running there (built 2026-08-13, rebuilt 2026-11-20 08:10Z) contains the fix: `docker
compose exec ingestion grep -n '^import csv' /app/irradiance.py` prints `1:import csv`. Both
August folders were read again on 2026-11-20 and completed — `data_20260803` with 21,635 rows
and `data_20260813` with 20,218 rows — together with every later folder
(`data_20260825` … `data_20261116`). The hourly log only reports `No pending folders found`, and
the last `failed` row with this error is from 2026-08-13. Nothing was left to rebuild.

The commands that answered it (from the deployment folder), kept for the next time:

```bash
docker compose exec ingestion grep -n '^import csv' /app/irradiance.py   # must print a line
docker compose build ingestion && docker compose up -d ingestion         # only if it does not
docker compose run --rm ingestion python3 /app/ingest.py                 # DRY_RUN=true to preview
```

Then check the folder's rows:

```sql
SELECT * FROM ingestion_log WHERE folder_name = 'data_20260803' ORDER BY started_at;
SELECT count(*) FROM irradiance_measurement
WHERE timestamp >= '2026-07-23 16:22:32+00' AND timestamp <= '2026-08-03 09:03:29+00';
```

## `data_20260813` stuck in `started`

### What a `started` row means

`ingestion_log` has one row per attempt: `started` when the run enters a folder, then
`completed` or `failed` with `completed_at` and the row count or error. The `started` row is
written and committed before any file is read; the outcome is written in a second transaction.
Nothing completes a row if the process dies in between — a container stop or restart, an
out-of-memory kill, a `kill -9`, or the host going down. A `started` row is not treated as
"completed", so it does not stop the folder from being read again (a later run writes a new
row and, if it succeeds, a `completed` one), and the next run closes the row as `failed`
(see the last section of this part).

The row therefore means: "a run began this folder and was killed before it could record an
outcome", not "the folder is being ingested now".

### Causes checked

- Not a lock: the database lock that serialises runs (`db.acquire_run_lock()`) was added on
  2026-11-20, long after this row; in August a manual run and the cron run could overlap.
- Not the `csv` bug itself: that one ends as `failed` with the error message in its own row; a
  `started` row is only left behind when the exception handler never runs.
- The timeline fits a deploy restart: `data_20260813` was written on 2026-08-13 15:47 and the
  folder was created at 16:30 (so the cron run at 16:35 picked it up); the `import csv` fix was
  committed at 18:04 the same day and a rebuild of the `ingestion` container at that point stops
  the running process. `restart: unless-stopped` then starts a new container, which begins a new
  run; the interrupted one leaves its `started` row.
- The same window explains why the folder is one of the last failed ones: a run that started at
  16:35 had the folders from the months of failures to work through (they stay pending), and a
  long run is more likely to be interrupted.

These were inferences from the code and the file times until 2026-11-25, when the production
database confirmed them (see "Outcome" below).

### What to look at next (production pc)

1. All rows of the folder, not only the latest one:

   ```sql
   SELECT id, status, started_at, completed_at, rows_inserted, error_message
   FROM ingestion_log WHERE folder_name = 'data_20260813' ORDER BY started_at;
   ```

   If a later `completed` row exists, the `started` row is a leftover of an interrupted run and
   the data is in the database; nothing else to do. If only `failed` rows follow, the folder
   still has no data. If no row follows, it was never retried since.

2. When the container was (re)started, and whether the logs show the folder:

   ```bash
   docker inspect -f '{{.State.StartedAt}}' "$(docker compose ps -q ingestion)"
   # cron writes the hourly runs of the container here; the run at container start is in
   # `docker compose logs ingestion` instead
   docker compose exec ingestion grep -n data_20260813 /var/log/ingest.log
   ```

   A `StartedAt` shortly after 2026-08-13 18:04 supports the deploy-restart explanation.

3. Whether the data is there, using the export's own timestamps as the window
   (2026-08-03T11:05:45 to 2026-08-13T15:47:28 local = 09:05:45Z to 13:47:28Z):

   ```sql
   SELECT count(*), min(timestamp), max(timestamp) FROM mpp_measurement
   WHERE timestamp >= '2026-08-03 09:05:45+00' AND timestamp <= '2026-08-13 13:47:28+00';
   SELECT count(*) FROM temperature_measurement
   WHERE timestamp >= '2026-08-03 09:05:45+00' AND timestamp <= '2026-08-13 13:47:28+00';
   SELECT count(*) FROM irradiance_measurement
   WHERE timestamp >= '2026-08-03 09:05:45+00' AND timestamp <= '2026-08-13 13:47:28+00';
   ```

   Compare the irradiance count with the PT-104 files: about 20,000 rows per file and export,
   plus the sun tracker file once the sun tracker support is deployed.

4. If rows are missing, run the ingestion again (a folder that is not `completed` is read
   automatically; a failed/started row does not have to be deleted):

   ```bash
   docker compose run --rm ingestion python3 /app/ingest.py
   ```

5. To find every folder with an abandoned `started` row:

   ```sql
   SELECT l.folder_name, l.status, l.started_at, l.completed_at
   FROM ingestion_log l
   WHERE l.status = 'started'
     AND NOT EXISTS (SELECT 1 FROM ingestion_log c
                     WHERE c.folder_name = l.folder_name AND c.status = 'completed')
   ORDER BY l.started_at;
   ```

   A row in this list whose folder is not in the database at all is lost data, not just a
   cosmetic log entry.

### Outcome (2026-11-25)

The folder has eight `ingestion_log` rows. Five are `failed` with `name 'csv' is not defined`
(2026-08-13 14:37Z, 15:37Z, 16:12Z, 16:28Z, 16:37Z), two are `started` and never closed
(16:08Z and 16:25Z), and the last one is `completed` on 2026-11-20 09:13Z with 20,218 rows.
Query 5 finds no folder in that state, so the row is a leftover of a killed run and not
unfinished data.

The export window holds 20,218 rows for each of `PT-104_channel_01`, `PT-104_channel_03` and
`MBox_sun_tracker`, plus 274,573 temperature and 4,365,292 MPP rows, so the whole export is in
the database and the irradiance rows of both channels are there.

The two `started` rows still read `started`: the next run closes them as `failed` with
`interrupted: the run ended without recording an outcome` once the release that contains
`close_interrupted_runs()` (2026-11-24) runs on the pc. Until then they are cosmetic.

### Abandoned `started` rows are closed by the next run

Since 2026-11-24 the start of a run marks every `started` row as `failed` with
`error_message = 'interrupted: the run ended without recording an outcome'`
(`ingestion_log.close_interrupted_runs()`). No timeout is needed: only the run that holds the
lock (`db.acquire_run_lock()`) writes `started` rows, so when a run has the lock every
leftover `started` row belongs to a process that is gone. A dry run writes nothing and only
logs that it would do this.

The row still means "this folder has no outcome from that attempt", so the folder is read
again; what changes is that a folder can no longer look like it is being ingested right now.
Query 5 above therefore only finds rows of a run that is still going, plus rows written
before this change.
