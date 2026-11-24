"""
The ingestion_log lifecycle: one 'started' row per ingestion attempt, set to 'completed' or
'failed' when it ends. The log decides what a later run reads again, so only a real run may
write to it: a dry run that logged itself as 'completed' would make the next run skip the
folder or file it only previewed.
"""

import logging

logger = logging.getLogger(__name__)


def start_ingestion_log(conn, key: str, dry_run: bool):
    """
    Inserts the 'started' row of an attempt and returns its id.

    In a dry run nothing is written and None is returned.
    """
    if dry_run:
        logger.info("[DRY RUN] Would record the ingestion run of %s, nothing written", key)
        return None
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO ingestion_log (folder_name, status) VALUES (%s, 'started') RETURNING id",
            (key,),
        )
        log_id = cur.fetchone()[0]
    conn.commit()
    return log_id


def finish_ingestion_log(conn, log_id, status: str, rows_inserted=None, error_message=None):
    """Sets the outcome of an attempt. Does nothing when the run was dry (log_id is None)."""
    if log_id is None:
        return
    with conn.cursor() as cur:
        cur.execute(
            """
            UPDATE ingestion_log
            SET status=%s, completed_at=now(), rows_inserted=%s, error_message=%s
            WHERE id=%s
            """,
            (status, rows_inserted, error_message, log_id),
        )
    conn.commit()


INTERRUPTED_MESSAGE = "interrupted: the run ended without recording an outcome"


def close_interrupted_runs(conn) -> list:
    """
    Marks the 'started' rows of earlier, killed runs as failed and returns their keys.

    Only one run works at a time (db.acquire_run_lock), so every 'started' row a run finds
    when it starts belongs to a process that died before it could record its outcome: a
    container restart, an out-of-memory kill or a lost host. Nothing else closes them, and
    left behind they make a folder look like it is being ingested right now.
    """
    with conn.cursor() as cur:
        cur.execute(
            """
            UPDATE ingestion_log
            SET status = 'failed', completed_at = now(), error_message = %s
            WHERE status = 'started'
            RETURNING folder_name
            """,
            (INTERRUPTED_MESSAGE,),
        )
        keys = [row[0] for row in cur.fetchall()]
    conn.commit()
    return keys
