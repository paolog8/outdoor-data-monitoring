# Outdoor PV Data Monitoring

Edge system running on the outdoor **measurement PC** at PVcomB. It ingests MPP-tracker,
temperature, irradiance, and spectral data exports into a local PostgreSQL + TimescaleDB
database, provides a Streamlit app for registering cells and recording
connection/teardown events, and replicates everything to the central hub server
(SymmetricDS), where scientists analyze it in Grafana.

```
data exports ──► ingestion (daily cron) ──► Postgres/TimescaleDB ──► SymmetricDS ──► hub
                                                   ▲
                            Streamlit dashboard ───┘  (registry + connection events)
```

## Where the repository lives

The repository is hosted on the institute's GitLab,
`git@codebase.helmholtz.cloud:outdoor-performance-group/outdoor-setups/outdoor-data-monitoring.git`
(the remote `origin`). The former GitHub repository `paolog8/outdoor-data-monitoring` is kept
as the remote `github` only until it is archived; it is a read-only mirror and receives no
work. CI runs from `.gitlab-ci.yml`; `.github/workflows/validate.yml` stays for the mirror.

## Services (`docker-compose.yml`)

| Service | Purpose |
|---|---|
| `postgres` | TimescaleDB 2.25.2 on pg17, database `outdoor_monitoring`, port 5432 |
| `flyway` | Applies `migrations/` on startup (see `migrations/` for the current version) |
| `ingestion` | Cron container: runs `ingest.py` hourly (at minute 35) and once at startup |
| `dashboard` | Streamlit app on port 8501 (registry + events UI) |
| `symmetricds` | Edge replication node, pushes to the hub (port 31415) |
| `grafana` | Local Grafana 13.0.2, port 3000 |

Secrets come from `.env` (not committed); copy `.env.example` to `.env` and fill it in.
Required: `POSTGRES_DB/USER/PASSWORD`, `SYM_PASSWORD`, `SYM_SERVER_ADDRESS/PORT`.
Optional: `GRAFANA_PASSWORD` (Grafana admin password; **defaults to `admin` if unset**),
`GRAFANA_BASE_URL`, `DRY_RUN`.

Image versions are pinned (no `latest`), so a pull cannot change them unexpectedly. To
upgrade, change the tag in `docker-compose.yml` and test before deploying.

A local-development `docker-compose.override.yml` (gitignored) can disable the
replication services via profiles and inject proxy build args. **Never deploy it to the
measurement PC** — it would silently disable SymmetricDS.

## Data flow & ingestion

Measurement software periodically exports folders into `data/`:

- `data/mppt_temp_irr/data_YYYYMMDD/data/` — `output_board<N>_channel<M>.txt` (MPP),
  temperature, and irradiance files
- `data/spectral_data/` — spectral CSV files

Each `data_YYYYMMDD` folder is one export: the date is the day it was made, and it holds
everything recorded since the previous export. Timestamps in the files are local time
(Europe/Berlin); ingestion stores them as UTC. Early exports live in `all_YYYYMMDD/` with a
flat layout and are ingested as well.

The `ingestion` container scans for folders/files not yet marked `completed` in
`ingestion_log` and ingests them idempotently (UNIQUE constraints + upserts), so
re-runs are safe. Failures are recorded with `status='failed'` and an error message:

```sql
SELECT * FROM ingestion_log WHERE status = 'failed' ORDER BY started_at DESC;
```

To re-ingest a folder, delete (or update) its `ingestion_log` row and let the next cron
run pick it up, or run immediately:

```bash
docker compose run --rm ingestion python3 /app/ingest.py       # DRY_RUN=true to preview
```

A `DRY_RUN=true` run parses everything and logs what it would insert, but writes no
measurements and no `ingestion_log` row: the folders stay pending for the real run.

Only one ingestion run works at a time: a run started while another one holds the database
lock exits immediately with a warning in the log.

See `docs/ingestion-patterns.md` for file formats and how to add a new sensor type, and
`docs/sun-tracker-backfill.md` for refilling the sun tracker data from folders already ingested.

## Dashboard (Streamlit, port 8501)

- **Overview** — system counts, tracker slot occupancy snapshot
- **Events** — connect cells to tracker slots (board/channel grid), associate sensors,
  teardown; supports batch entry and historical dates. A **Corrections** tab allows
  deleting the most recent event of a slot (with confirmation) to fix data-entry
  mistakes — older events are immutable by design.
- **Registry** — CRUD for scientists, cells (incl. type/structure/initial PCE and the
  `published` sharing flag), groups, experiments, sensors; batch cell registration and CSV
  import

Set `GRAFANA_BASE_URL` in `.env` (e.g. `https://<hub-host>`) to get "Open in Grafana"
deep-links from the cell edit form to the hub's Single Cell Deep-Dive dashboard.

All visualization/plotting happens in Grafana on the hub, not here.

## Database & migrations

Migrations are Flyway-versioned SQL in `migrations/`, applied automatically on
`docker compose up`. Table design is described in `docs/`.

**When adding a migration:** the hub repo keeps a copy under `db/outdoor_migrations/`
with version numbers offset by **+3** (it inserted its own early migrations). Append the
new file there with the offset number; never renumber existing files.

## Development and tests

The measurement PC is production: develop and test somewhere else.

```bash
scripts/sync-data.sh        # copy the export folders from the PC to ./data (read-only on the PC)
scripts/dev.sh up           # local stack: own database (localhost:5440), migrations, dashboard (:8502)
scripts/dev.sh seed data_20240222 data_20251126   # choose exports to ingest into the dev database
scripts/dev.sh ingest       # run ingestion over ./dev-data
scripts/dev.sh psql         # open psql in the dev database
pip install -r requirements-dev.txt && pytest       # parser tests, module import check, database tests with INGEST_TEST_DB=1
scripts/compare_with_production.py data_20240222    # compare dev results with production (read-only)
scripts/spectral_file_summary.py data/spectral_data # instrument name, heads and grid of the spectral files
```

The dev stack (`docker-compose.dev.yml`) uses the production images, applies only the
top-level `migrations/V*.sql` files, and never starts SymmetricDS. CI runs the same tests
against a fresh TimescaleDB with the migrations applied.

Branches: work on feature branches, merge into `develop` after tests pass; `main` is what runs
on the PC, updated only by merging `develop`. `wip/` and `ux/` branches are short-lived: delete
a branch once it is merged into `develop` and remove its worktree.

## Backups

The PC has no backup of its own. `scripts/backup.sh` pulls dumps to another machine over ssh;
see `docs/backup-restore.md` for what is kept, how to restore, and known gaps.

## Operations quick reference

```bash
docker compose up -d                  # start everything, apply migrations
docker compose logs -f ingestion      # watch ingestion
docker compose logs -f symmetricds    # watch replication
docker compose build dashboard && docker compose up -d dashboard   # redeploy UI
```

Replication health: check the hub's Grafana "System Overview" → Data Freshness panel.
If data age keeps growing while local ingestion succeeds, SymmetricDS is stalled —
`docker restart symmetricds`.

## Docs

- `docs/ingestion-patterns.md` — ingestion pipeline patterns, file formats
- `docs/ingestion-bugs.md` — the data_20260803 and data_20260813 failures, causes and checks
- `docs/production-data-layout.md` — folder layout and read-only mount on the outdoor PC
- `docs/sensor-data-model.md` — sensor supertype/subtype design
- `docs/solar-cell-data-model.md` — cell registry, grouping model, example queries
- `docs/backup-restore.md` — backups, restore procedure, production-only database objects
- `docs/improvement-backlog.md` — known gaps and planned improvements
- `docs/excel-like-tables.md` — where spreadsheet-like tables would replace the CSV round trip
