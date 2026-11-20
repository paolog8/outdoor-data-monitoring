import os

import psycopg2

# Arbitrary constant, no other code uses advisory locks. Taken for the whole run of an
# ingestion process (session-wide, not per transaction).
INGESTION_LOCK_KEY = 4711001


def get_connection():
    required = ("PGHOST", "PGPORT", "PGDATABASE", "PGUSER", "PGPASSWORD")
    missing = [k for k in required if not os.environ.get(k)]
    if missing:
        raise RuntimeError(f"Missing required environment variables: {missing}")

    conn = psycopg2.connect(
        host=os.environ["PGHOST"],
        port=int(os.environ["PGPORT"]),
        dbname=os.environ["PGDATABASE"],
        user=os.environ["PGUSER"],
        password=os.environ["PGPASSWORD"],
    )
    conn.autocommit = False
    return conn


def acquire_run_lock(conn) -> bool:
    """
    Takes the session-wide ingestion lock. Returns False when another run already holds it.

    The lock belongs to the connection, so it vanishes when the run ends or crashes and no
    stale lock file can block the next cron run.
    """
    with conn.cursor() as cur:
        cur.execute("SELECT pg_try_advisory_lock(%s)", (INGESTION_LOCK_KEY,))
        acquired = cur.fetchone()[0]
    conn.commit()
    return acquired


def release_run_lock(conn):
    """Releases the lock taken by acquire_run_lock() (closing the connection does it too)."""
    with conn.cursor() as cur:
        cur.execute("SELECT pg_advisory_unlock(%s)", (INGESTION_LOCK_KEY,))
    conn.commit()
