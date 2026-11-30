# Improvement Backlog

Identified 2026-06-12 during a full review of both repos. The previous backlog
(`dashboard-improvements.md`, items 1–5) was fully implemented on
`feature/dashboard-improvements` and has been removed.

## Done in the 2026-06-12 review

- Hub: replaced the scientifically meaningless "Total Power" Grafana panels with
  **Data Freshness** and **Power per Cell** (System Overview).
- Hub: added **Environmental Conditions** and **Connection History & Data Coverage**
  dashboards (completing the dashboard roadmap).
- Hub: documented all dashboards, the PCE formula, and query performance rules in
  `grafana/dashboards/README.md`; rewrote the stale hub README.
- This repo: proper README, this backlog, gitignored `docker-compose.override.yml`.

## Done in the second pass (2026-06-12, branch `feature/registry-and-ops`)

- **Event correction**: Corrections tab on the Events page. Only the most recent event
  per slot is deletable (enforced in SQL) so historical measurement attribution can
  never silently change; explicit confirmation required.
- **CSV cell import**: Registry → Cells → "Import cells from CSV". All-or-nothing with
  per-row validation; resolves owner/manufacturer/group/cell_type/experiment by name.
- **Grafana deep-links**: cell edit form links to the hub's Single Cell Deep-Dive
  (`GRAFANA_BASE_URL` env var, wired through docker-compose; set it in `.env`).
- **CI**: Python syntax check + migration numbering validation (GitLab CI, `.gitlab-ci.yml`; the GitHub workflow is kept for the GitHub copy).
- **Pinned flyway image** to `11-alpine` (was `:latest`).
- Hub side (branch `feature/system-overview-rework`): connection-event annotations on
  Deep-Dive/Degradation, experiment filter on Multi-Cell Comparison, Daily Energy Yield
  panel, Ingestion Runs panel (replicated `ingestion_log`), CI for dashboards/migrations.

## Done in the 2026-11-24 review

- **Tests for the ingestion parsers.** `ingestion/tests/test_parsers.py` parses snippets and
  whole files of every export type (MPP, temperature, irradiance, sun tracker, spectral),
  `test_ingestion_logging.py` covers the dry-run logging, `test_module_imports.py` catches a
  lost module-level import with pyflakes in `ingestion/`, `scripts/` and `dashboard/`, and
  `test_ingest_db.py` ingests a daily export, an
  early export and spectral files against a database (CI runs them with TimescaleDB).

## Done in the 2026-11-27 review

- **Tracked generated files.** Checked all 130 tracked files for generated artifacts: none are
  left. The ingestion fixtures, the spectral notebook (no stored outputs), `.env.dev` and the
  Grafana JSON are intentional. `.gitignore` now also covers `.ipynb_checkpoints/`,
  `.coverage`, `htmlcov/` and `*.egg-info/`, so the usual test and notebook by-products stay out.

## Open items (this repo — measurement PC)

1. **No backup strategy for the local Postgres.** The hub replica covers replicated
   tables, but local-only state and the window before sync are unprotected. Add a
   `pg_dump` cron container or document recovery as "re-run ingestion from `data/`
   exports".
2. **Dashboard has no authentication.** Anyone on the lab network can edit the
   registry. Acceptable on a trusted network, but worth a deliberate decision.
3. **Spectral data not visualized anywhere.** `spectral_measurement` is ingested but
   unused downstream.
4. **Corrections tab covers MPP events only** — sensor_association_event corrections
   would follow the same latest-per-(sensor,cell) pattern.
5. **Per-cell irradiance for PCE** (cross-repo, the big one). PCE currently uses the
   global irradiance sensor. **Partially done:** V32 adds
   `mpp_measurements_with_sensors_for_cell`, which attaches per-cell
   temperature/irradiance (via `sensor_association_event`) to MPP readings. Still
   missing: no fallback to the global irradiance average when a cell has no
   associated sensor (returns `NULL` instead) — needs a decision on which sensor
   counts as "global" before that's added. Hub copy still needed (+3 offset → V35),
   then switch the PCE queries in all hub dashboards. Needs the migration applied
   before the dashboard change is deployed.

## Open items (hub repo — see also `grafana/dashboards/README.md` ideas)

1. **Grafana alerting on Data Freshness** (email/notification when MPP data age exceeds
   the export cadence) — highest operational value, low effort.
2. **`src/api` FastAPI routes return mock data** — either back them with the DB or
   remove them to avoid misleading users.
3. **Legacy `perocube` Streamlit UI / notebooks**: decide deprecation or maintenance;
   they target the legacy schema and confuse new contributors.
4. **Dead migrations** `V26`/`V27` in `db/outdoor_migrations/` — harmless but could be
   cleaned up with a follow-up migration dropping the uncallable functions (low
   priority; coordinate with frozen Flyway history).
