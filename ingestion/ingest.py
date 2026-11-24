"""
MPP data ingestion pipeline for the PeroCube outdoor monitoring system.

Scans DATA_ROOT for new export folders (data_YYYYMMDD/ and early all_YYYYMMDD/), ingests each
output_boardN_channelN.txt file into the mpp_measurement hypertable, and
records progress in ingestion_log for idempotent re-runs.
"""

import logging
import os
import sys
from pathlib import Path

from constants import (
    BOARDS,
    CHANNELS,
    DEFAULT_BATCH_SIZE,
    FOLDER_RE,
    FOLDER_RE_OLD,
    IGNORED_FILE_RE,
    IRRADIANCE_FILE_RE,
    MBOX_FILE_RE,
    TEMP_FILE_OLD_RE,
    TEMP_FILE_RE,
)
from db import acquire_run_lock, get_connection, release_run_lock
from ingestion_log import close_interrupted_runs, finish_ingestion_log, start_ingestion_log
from irradiance import ingest_irradiance_folder
from mpp import ingest_mpp_folder
from registry import build_slot_map, ensure_registry
from spectral import discover_pending_spectral_files, ingest_spectral_file
from temperature import ingest_temperature_csv_folder, ingest_temperature_folder

logger = logging.getLogger(__name__)

# The file names ingest_mpp_folder() looks for, it builds them from BOARDS and CHANNELS.
MPP_FILE_NAMES = {
    f"output_board{board}_channel{channel}.txt"
    for board in BOARDS
    for channel in CHANNELS
}


# ---------------------------------------------------------------------------
# Folder discovery
# ---------------------------------------------------------------------------

def discover_pending_folders(conn, data_root: Path) -> list:
    """Returns folder names not yet 'completed', sorted oldest-first."""
    all_folders = sorted(
        d.name
        for d in data_root.iterdir()
        if d.is_dir() and (FOLDER_RE.match(d.name) or FOLDER_RE_OLD.match(d.name))
    )
    with conn.cursor() as cur:
        cur.execute(
            "SELECT folder_name FROM ingestion_log WHERE status = 'completed'"
        )
        completed = {row[0] for row in cur.fetchall()}

    return [f for f in all_folders if f not in completed]


def unmatched_files(folder_path: Path, early: bool) -> list:
    """
    Returns the names of the files in an export folder that no ingestion module picks up.

    A silently skipped file is data that never reaches the database: the sun tracker
    exports were ignored for months because nobody saw them. Log files, the channel-ID
    list, Picolog archives and zips are known and ignored, everything else is reported.
    """
    names = []
    for file_path in sorted(folder_path.iterdir()):
        if not file_path.is_file():
            continue
        name = file_path.name
        if name in MPP_FILE_NAMES:
            continue
        if TEMP_FILE_RE.match(name) or IRRADIANCE_FILE_RE.match(name) or MBOX_FILE_RE.match(name):
            continue
        if early and TEMP_FILE_OLD_RE.match(name):
            continue        # the early exports keep all temperatures in one CSV
        if IGNORED_FILE_RE.match(name):
            continue
        names.append(name)
    return names


# ---------------------------------------------------------------------------
# Folder lifecycle (ingestion_log)
# ---------------------------------------------------------------------------

def process_folder(conn, slot_map: dict, folder_name: str, data_root: Path, batch_size: int, dry_run: bool):
    """Wraps folder ingestion with ingestion_log lifecycle management."""
    log_id = start_ingestion_log(conn, folder_name, dry_run)

    # Daily exports keep their files in <folder>/data/, the early ones directly in <folder>/.
    early = bool(FOLDER_RE_OLD.match(folder_name))
    folder_path = data_root / folder_name if early else data_root / folder_name / "data"
    if not folder_path.is_dir():
        msg = f"Data subdirectory not found: {folder_path}"
        logger.error(msg)
        finish_ingestion_log(conn, log_id, "failed", error_message=msg)
        return

    try:
        n = ingest_mpp_folder(conn, slot_map, folder_path, batch_size, dry_run)
        if early:
            n += ingest_temperature_csv_folder(conn, folder_path, batch_size, dry_run)
        else:
            n += ingest_temperature_folder(conn, folder_path, batch_size, dry_run)
            n += ingest_irradiance_folder(conn, folder_path, batch_size, dry_run)
        finish_ingestion_log(conn, log_id, "completed", rows_inserted=n)
        for name in unmatched_files(folder_path, early):
            logger.warning(
                "Not ingested, no file type matches it: %s/%s", folder_name, name
            )
        if dry_run:
            logger.info("[DRY RUN] Folder %s stays pending, nothing written", folder_name)
        else:
            logger.info("Folder %s completed: %d new rows inserted", folder_name, n)
    except Exception as exc:
        conn.rollback()
        error_msg = str(exc)
        finish_ingestion_log(conn, log_id, "failed", error_message=error_msg)
        logger.error("Folder %s failed: %s", folder_name, error_msg)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main():
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)-8s %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S",
        stream=sys.stdout,
    )

    dry_run    = os.environ.get("DRY_RUN", "false").strip().lower() == "true"
    batch_size = int(os.environ.get("BATCH_SIZE", DEFAULT_BATCH_SIZE))
    data_root  = Path(os.environ.get("DATA_ROOT", "/data"))

    if dry_run:
        logger.info("DRY RUN mode — no measurements will be written to the database")

    if not data_root.is_dir():
        logger.error("DATA_ROOT does not exist or is not a directory: %s", data_root)
        sys.exit(1)

    conn = get_connection()
    try:
        # One run at a time: the hourly cron run and a manual run would read the same folders
        # and fight over the same rows.
        if not acquire_run_lock(conn):
            logger.warning(
                "Another ingestion run is still working — leaving this run to it, nothing done"
            )
            return

        if dry_run:
            logger.info("[DRY RUN] Would mark interrupted runs as failed, nothing written")
        else:
            interrupted = close_interrupted_runs(conn)
            if interrupted:
                logger.warning(
                    "Marked %d interrupted run(s) as failed: %s",
                    len(interrupted), interrupted,
                )

        tracker_id = ensure_registry(conn)
        slot_map   = build_slot_map(conn, tracker_id)
        mppt_root  = data_root / "mppt_temp_irr"
        pending    = discover_pending_folders(conn, mppt_root)

        if pending:
            logger.info("%d pending folder(s): %s", len(pending), pending)
            for folder_name in pending:
                process_folder(conn, slot_map, folder_name, mppt_root, batch_size, dry_run)
        else:
            logger.info("No pending folders found.")

        spectral_root = data_root / "spectral_data"
        if spectral_root.is_dir():
            pending_spectral = discover_pending_spectral_files(conn, spectral_root)
            if pending_spectral:
                logger.info(
                    "%d pending spectral file(s): %s",
                    len(pending_spectral), [str(p) for p in pending_spectral],
                )
                for csv_path in pending_spectral:
                    log_key = f"spectral:{csv_path.relative_to(spectral_root)}"
                    ingest_spectral_file(conn, csv_path, log_key, batch_size, dry_run)
            else:
                logger.info("No pending spectral files found.")
    finally:
        try:
            release_run_lock(conn)
        except Exception:
            logger.exception("Could not release the ingestion lock")
        conn.close()


if __name__ == "__main__":
    main()
