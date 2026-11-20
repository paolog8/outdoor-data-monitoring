# Backfilling the sun tracker irradiance data

The M-Box export `mbox_ID_S19057654       .txt` (spaces before `.txt`) sits in every daily
export folder from `data_20250807` on. Until the ingestion learned this name
(`MBOX_FILE_RE` in `ingestion/constants.py`), sensor 24 (`MBox_sun_tracker`) got no rows.
Folders that were already ingested are marked `completed` in `ingestion_log`, so the new
code does not look at them again. This is the procedure to refill them on a database that
has the new code deployed.

Unit: the second column is taken to be mV and is stored as nV integers
(`round(value * 1_000_000)`), like the PT-104 channels.

On the outdoor PC (checked 2026-11-20) the checkout was on `main`, so the fix has to be
merged there before step 2, and the 33 folders are a subset of the 73 completed `data_*`
folders. See `docs/production-data-layout.md`.

## Steps

1. Take a `full` backup first (`docs/backup-restore.md`).
2. Deploy the ingestion image that contains `MBOX_FILE_RE`.
3. List the folders that hold the file and are marked `completed`. Folder names are the
   `data_YYYYMMDD` folders on the data mount:

   ```bash
   ls -d <data mount>/data_*/mbox_ID_S19057654* | xargs -n1 dirname | xargs -n1 basename | sort
   ```

   ```sql
   SELECT folder_name, completed_at, rows_inserted
   FROM ingestion_log
   WHERE status = 'completed' AND folder_name LIKE 'data\_%'
   ORDER BY folder_name;
   ```

4. Delete the `completed` rows of exactly those folders (expected: 33, `data_20250807` to
   `data_20261116`, plus any newer ones that were ingested before the deploy; the `failed`
   and `started` rows of the same folders stay):

   ```sql
   DELETE FROM ingestion_log
   WHERE status = 'completed'
     AND folder_name IN ('data_20250807', ... );   -- the list from step 3
   ```

5. Run the ingestion once, without the cron container, so that no second run starts
   halfway. (Images from 2026-11-20 on hold a database lock for the whole run and a second
   run exits at once, see `docs/ingestion-patterns.md`; older images have no lock.)

   ```bash
   docker stop outdoor-data-monitoring-ingestion-1
   docker compose run -d --no-deps --name backfill-mbox --entrypoint python3 ingestion /app/ingest.py
   docker logs -f backfill-mbox         # when it has exited:
   docker rm backfill-mbox && docker compose up -d --no-build ingestion
   ```

   `--entrypoint python3` is needed: the image entrypoint ignores the command and starts
   cron. With the ingestion from 2026-11-20 on, `DRY_RUN=true` is safe for a preview: it
   writes no `ingestion_log` row, so the folders stay pending. It still parses every file,
   so it costs a second full pass.

   The whole folder is read again, not only the M-Box file. This is safe (every insert is
   `ON CONFLICT ... DO NOTHING`) but takes about 3 minutes per folder (about 1.5 hours for
   the 33 folders on the outdoor PC).

   If the PC cannot pull the `python` base image (Docker Hub was unreachable on
   2026-11-20), build the image on another machine and ship it:
   `docker build -t outdoor-data-monitoring-ingestion:latest ingestion`, then
   `docker save ... | gzip | ssh outdoor-wsl 'gunzip | docker load'`.

## Check

```sql
SELECT count(*), min(timestamp), max(timestamp)
FROM irradiance_measurement WHERE irradiance_sensor_id = 24;
```

Expect about 749,000 rows (the row count of the files). On a development copy,
`data_20260908` alone gave 24,070 rows.
