"""End-to-end ingestion tests against a database with the migrations applied.

Run only against a local/CI database, never production:

    INGEST_TEST_DB=1 PGHOST=localhost PGPORT=5440 PGDATABASE=outdoor_dev PGUSER=dev PGPASSWORD=dev pytest -m db

The tests write rows dated 1999 and delete them afterwards. Spectral sensors are
registered under TEST- prefixed models (serial_number = model) and removed again, so a
test run never leaves a head behind that a real spectral file would fail on.
"""
import datetime
import logging
import os
import uuid
from pathlib import Path

import psycopg2
import psycopg2.extras
import pytest

pytestmark = pytest.mark.db

UTC = datetime.timezone.utc
SLOT = "PC01_board01_channel01"
TEMP_SERIAL = "00000000000000A0"
OLD_SERIALS = ("TESTOLD0000000A1", "TESTOLD0000000A2")
FIXTURES = Path(__file__).parent / "fixtures"
# Prefix that marks every sensor head a test registered, so _cleanup can remove it again.
TEST_SENSOR_PREFIX = "TEST-"


def utc(*args):
    return datetime.datetime(*args, tzinfo=UTC)


@pytest.fixture(scope="module")
def conn():
    if os.environ.get("INGEST_TEST_DB") != "1":
        pytest.skip("set INGEST_TEST_DB=1 to run database tests")
    if os.environ.get("PGHOST", "") not in ("localhost", "127.0.0.1", "postgres"):
        pytest.skip("refusing to run database tests against a non-local host")
    from db import get_connection

    connection = get_connection()
    yield connection
    _cleanup(connection)
    connection.close()


def _cleanup(connection):
    # A test that failed while a statement or a commit was rejected can leave the session in
    # an aborted transaction; clearing it first lets this cleanup itself run (it only runs at
    # teardown of the module, not between tests).
    connection.rollback()
    with connection.cursor() as cur:
        cur.execute("DELETE FROM mpp_measurement WHERE timestamp < '2000-01-01'")
        cur.execute("DELETE FROM temperature_measurement WHERE timestamp < '2000-01-01'")
        cur.execute("DELETE FROM irradiance_measurement WHERE timestamp < '2000-01-01'")
        # Spectral tests write 2018-dated rows and register heads with a cut-down axis.
        # Left behind, those rows would sit on the timestamps of the real files and the
        # heads would make the real files fail the wavelength-axis check.
        cur.execute(
            "SELECT id FROM spectral_sensor WHERE serial_number LIKE %s",
            (TEST_SENSOR_PREFIX + "%",),
        )
        sensor_ids = [row[0] for row in cur.fetchall()]
        if sensor_ids:
            cur.execute(
                "DELETE FROM spectral_measurement WHERE spectral_sensor_id = ANY(%s)",
                (sensor_ids,),
            )
            cur.execute("DELETE FROM spectral_sensor WHERE id = ANY(%s)", (sensor_ids,))
            cur.execute("DELETE FROM sensor WHERE id = ANY(%s)", (sensor_ids,))
        cur.execute("DELETE FROM ingestion_log WHERE folder_name LIKE 'data_1999%'"
                    " OR folder_name LIKE 'all_1999%'"
                    " OR folder_name LIKE 'spectral:test/%'")
        # The connection-coherence tests register cells with TEST-COHERENCE- names; deleting
        # the cell cascades to its connection events and releases the slot again.
        cur.execute("DELETE FROM solar_cell WHERE name LIKE 'TEST-COHERENCE-%'")
    connection.commit()


@pytest.fixture(autouse=True)
def clean(conn):
    _cleanup(conn)
    yield


def _slot_map(conn):
    from registry import build_slot_map, ensure_registry

    return build_slot_map(conn, ensure_registry(conn))


def _scalar(conn, sql, params=None):
    with conn.cursor() as cur:
        cur.execute(sql, params)
        return cur.fetchone()[0]


def _timestamps(conn, sql, params=()):
    with conn.cursor() as cur:
        cur.execute(sql, params)
        return [r[0] for r in cur.fetchall()]


def _run(conn, root, folder):
    from ingest import process_folder

    process_folder(conn, _slot_map(conn), folder, root, 1000, False)
    return _scalar(conn, "SELECT status FROM ingestion_log WHERE folder_name=%s ORDER BY id DESC LIMIT 1", (folder,)), \
        _scalar(conn, "SELECT rows_inserted FROM ingestion_log WHERE folder_name=%s ORDER BY id DESC LIMIT 1", (folder,))


def test_daily_export_is_stored_as_utc_and_ingestion_is_idempotent(conn, tmp_path):
    root = tmp_path / "mppt_temp_irr"
    data = root / "data_19990709" / "data"
    data.mkdir(parents=True)
    # one winter and one summer reading per file, in local time, CRLF as the real files
    (data / "output_board1_channel1.txt").write_bytes(
        b"1999-01-15T10:00:00\t0.5\t0.2\t0.4\r\n1999-07-09T10:00:00\t0.6\t0.3\t0.5\r\n")
    (data / f"m7004_ID_{TEMP_SERIAL}.txt").write_bytes(
        b"1999-01-15T10:00:00\t10.5\r\n1999-07-09T10:00:00\t25.5\r\n")
    (data / "PT-104_channel_01.txt").write_bytes(
        b"1999-01-15T10:00:00\t1000\t0.5\r\n1999-07-09T10:00:00\t2000\t1.5\r\n")

    status, rows = _run(conn, root, "data_19990709")
    assert status == "completed" and rows == 6

    expected = [utc(1999, 1, 15, 9, 0, 0), utc(1999, 7, 9, 8, 0, 0)]
    assert _timestamps(conn, """SELECT m.timestamp FROM mpp_measurement m JOIN mpp_tracking_slot s
                                ON s.id=m.mpp_tracking_slot_id WHERE s.slot_code=%s
                                AND m.timestamp < '2000-01-01' ORDER BY 1""", (SLOT,)) == expected
    assert _timestamps(conn, """SELECT m.timestamp FROM temperature_measurement m
                                JOIN temperature_sensor t ON t.id=m.temperature_sensor_id
                                WHERE t.serial_number=%s AND m.timestamp < '2000-01-01' ORDER BY 1""",
                       (TEMP_SERIAL,)) == expected
    assert _timestamps(conn, """SELECT m.timestamp FROM irradiance_measurement m
                                WHERE m.timestamp < '2000-01-01' ORDER BY 1""") == expected

    # Re-ingest the way an operator does: drop the log entry, let the next run pick it up.
    with conn.cursor() as cur:
        cur.execute("DELETE FROM ingestion_log WHERE folder_name = 'data_19990709'")
    conn.commit()
    status, rows = _run(conn, root, "data_19990709")        # nothing new the second time
    assert status == "completed" and rows == 0
    assert _scalar(conn, "SELECT count(*) FROM mpp_measurement WHERE timestamp < '2000-01-01'") == 2


def test_sun_tracker_file_is_ingested_into_its_sensor(conn, tmp_path):
    root = tmp_path / "mppt_temp_irr"
    data = root / "data_19990710" / "data"
    data.mkdir(parents=True)
    (data / "mbox_ID_TESTMBOX99       .txt").write_bytes(
        b"1999-01-15T10:00:00\t43.412\t878.794\r\n1999-07-09T10:00:00\t0.001\t0.012\r\n")

    status, rows = _run(conn, root, "data_19990710")
    assert status == "completed" and rows == 2
    with conn.cursor() as cur:
        cur.execute("""SELECT s.name, m.raw_value, m.irradiance FROM irradiance_measurement m
                       JOIN irradiance_sensor s ON s.id=m.irradiance_sensor_id
                       WHERE s.serial_number='TESTMBOX99' ORDER BY m.timestamp""")
        assert cur.fetchall() == [("MBox_TESTMBOX99", 43412000, 878.794), ("MBox_TESTMBOX99", 1000, 0.012)]
        cur.execute("SELECT id FROM irradiance_sensor WHERE serial_number='TESTMBOX99'")
        sensor_id = cur.fetchone()[0]
        cur.execute("DELETE FROM irradiance_measurement WHERE irradiance_sensor_id=%s", (sensor_id,))
        cur.execute("DELETE FROM irradiance_sensor WHERE id=%s", (sensor_id,))
        cur.execute("DELETE FROM sensor WHERE id=%s", (sensor_id,))
    conn.commit()


def test_only_one_ingestion_run_can_hold_the_lock(conn):
    from db import acquire_run_lock, get_connection, release_run_lock

    second = get_connection()
    try:
        assert acquire_run_lock(conn) is True
        assert acquire_run_lock(second) is False       # a manual run next to the cron run
        release_run_lock(conn)
        assert acquire_run_lock(second) is True
    finally:
        second.close()                                 # closing the connection frees the lock

    third = get_connection()
    try:
        assert acquire_run_lock(third) is True
    finally:
        third.close()


def test_a_started_row_of_a_killed_run_is_marked_as_failed_at_the_next_start(conn):
    """A killed run leaves its row 'started'; the next run's start closes it.

    Without this the row stays 'started' forever and a folder looks like it is being
    ingested right now, which is how data_20260813 was read in production.
    """
    from ingestion_log import close_interrupted_runs, finish_ingestion_log, start_ingestion_log

    killed = start_ingestion_log(conn, "data_19990901", dry_run=False)
    finished = start_ingestion_log(conn, "data_19990902", dry_run=False)
    finish_ingestion_log(conn, finished, "completed", rows_inserted=3)

    assert "data_19990901" in close_interrupted_runs(conn)

    with conn.cursor() as cur:
        cur.execute(
            "SELECT status, completed_at, error_message FROM ingestion_log WHERE id = %s",
            (killed,),
        )
        status, completed_at, error_message = cur.fetchone()
    assert status == "failed"
    assert completed_at is not None
    assert error_message.startswith("interrupted")
    # the row that already had an outcome keeps it
    assert _scalar(conn, "SELECT status FROM ingestion_log WHERE id = %s", (finished,)) == "completed"


def test_dry_run_writes_no_ingestion_log_row_and_leaves_the_folder_pending(conn, tmp_path):
    root = tmp_path / "mppt_temp_irr"
    data = root / "data_19990712" / "data"
    data.mkdir(parents=True)
    (data / "output_board1_channel1.txt").write_bytes(
        b"1999-01-15T10:00:00\t0.5\t0.2\t0.4\r\n")
    (data / "PT-104_channel_01.txt").write_bytes(b"1999-01-15T10:00:00\t1000\t0.5\r\n")

    from ingest import discover_pending_folders, process_folder

    process_folder(conn, _slot_map(conn), "data_19990712", root, 1000, True)

    assert _scalar(conn, "SELECT count(*) FROM ingestion_log WHERE folder_name='data_19990712'") == 0
    assert _scalar(conn, "SELECT count(*) FROM mpp_measurement WHERE timestamp < '2000-01-01'") == 0
    assert "data_19990712" in discover_pending_folders(conn, root)

    # the real run after the preview ingests the folder and marks it completed
    process_folder(conn, _slot_map(conn), "data_19990712", root, 1000, False)
    assert _scalar(conn, "SELECT status FROM ingestion_log WHERE folder_name='data_19990712'") == "completed"
    assert _scalar(conn, "SELECT count(*) FROM mpp_measurement WHERE timestamp < '2000-01-01'") == 1


def test_an_unreadable_file_leaves_a_failed_ingestion_log_row(conn, tmp_path, caplog):
    """A file the parser cannot open aborts the folder; the attempt must be recorded as failed."""
    root = tmp_path / "mppt_temp_irr"
    data = root / "data_19990713" / "data"
    data.mkdir(parents=True)
    (data / "output_board1_channel1.txt").mkdir()      # open() on it raises

    from ingest import discover_pending_folders, process_folder

    with caplog.at_level(logging.ERROR):
        process_folder(conn, _slot_map(conn), "data_19990713", root, 1000, False)

    with conn.cursor() as cur:
        cur.execute("""SELECT status, rows_inserted, error_message FROM ingestion_log
                       WHERE folder_name = 'data_19990713' ORDER BY id DESC LIMIT 1""")
        status, rows_inserted, error_message = cur.fetchone()
    assert status == "failed"
    assert rows_inserted is None
    assert error_message
    # a failed folder is not 'completed', so the next run reads it again
    assert "data_19990713" in discover_pending_folders(conn, root)
    reported = [r.getMessage() for r in caplog.records if "failed" in r.getMessage()]
    assert len(reported) == 1 and reported[0].startswith("Folder data_19990713 failed")


def test_a_folder_without_its_data_subdirectory_leaves_a_failed_row(conn, tmp_path):
    """An export folder whose data/ directory is missing is recorded as failed, not completed."""
    root = tmp_path / "mppt_temp_irr"
    (root / "data_19990714").mkdir(parents=True)

    from ingest import discover_pending_folders, process_folder

    process_folder(conn, _slot_map(conn), "data_19990714", root, 1000, False)

    with conn.cursor() as cur:
        cur.execute("""SELECT status, completed_at, error_message FROM ingestion_log
                       WHERE folder_name = 'data_19990714' ORDER BY id DESC LIMIT 1""")
        status, completed_at, error_message = cur.fetchone()
    assert status == "failed"
    assert completed_at is not None
    assert error_message.startswith("Data subdirectory not found")
    assert "data_19990714" in discover_pending_folders(conn, root)


def test_dry_run_of_a_spectral_file_writes_no_ingestion_log_row(conn, tmp_path):
    from spectral import ingest_spectral_file

    csv_path = Path(__file__).parent / "fixtures" / "spectral_2026_no_label_row.CSV"
    ingest_spectral_file(conn, csv_path, "spectral:test/1999.CSV", 1000, True)

    assert _scalar(conn, "SELECT count(*) FROM ingestion_log WHERE folder_name='spectral:test/1999.CSV'") == 0


def test_unknown_file_in_an_export_folder_is_reported(conn, tmp_path, caplog):
    root = tmp_path / "mppt_temp_irr"
    data = root / "data_19990711" / "data"
    data.mkdir(parents=True)
    (data / "output_board1_channel1.txt").write_bytes(
        b"1999-01-15T10:00:00\t0.5\t0.2\t0.4\r\n")
    (data / "errorLog.txt").write_text("")      # known, not reported
    (data / "untitled.txt").write_text("")

    with caplog.at_level(logging.WARNING):
        status, _ = _run(conn, root, "data_19990711")

    assert status == "completed"
    assert [r.getMessage() for r in caplog.records if "Not ingested" in r.getMessage()] == \
        ["Not ingested, no file type matches it: data_19990711/untitled.txt"]


def test_early_export_with_temperature_csv(conn, tmp_path):
    root = tmp_path / "mppt_temp_irr"
    folder = root / "all_19990709"
    folder.mkdir(parents=True)
    (folder / "output_board1_channel1.txt").write_text(
        "1999-01-15T10:00:00\t0.5\t0.2\t0.4\n1999-07-09T10:00:00\t0.6\t0.3\t0.5\n")
    (folder / "TemperatureLog_started_1999-01-15_09-00-00.csv").write_text(
        f"time, {OLD_SERIALS[0]}, {OLD_SERIALS[1]}\n"
        "1999-01-15T10:00:00,12.5,13.5\n"
        "1999-07-09T10:00:00,30.5,31.5\n")
    (folder / "IDs___1999-01-15_09-00-00.csv").write_text("port,channel,ID\n0,0,X\n")   # ignored
    (folder / "errorLog.txt").write_text("1999-01-15T10:00:00\t-1\tRead\n")             # ignored

    status, rows = _run(conn, root, "all_19990709")
    assert status == "completed" and rows == 2 + 4

    for serial, first in zip(OLD_SERIALS, (12.5, 13.5)):
        # the serial must not carry the space that follows the comma in the header
        got = _scalar(conn, "SELECT count(*) FROM temperature_sensor WHERE serial_number=%s", (serial,))
        assert got == 1
        assert _scalar(conn, """SELECT m.temperature FROM temperature_measurement m
                                JOIN temperature_sensor t ON t.id=m.temperature_sensor_id
                                WHERE t.serial_number=%s ORDER BY m.timestamp LIMIT 1""", (serial,)) == first
    assert _timestamps(conn, """SELECT m.timestamp FROM temperature_measurement m
                                JOIN temperature_sensor t ON t.id=m.temperature_sensor_id
                                WHERE t.serial_number=%s ORDER BY 1""", (OLD_SERIALS[0],)) == \
        [utc(1999, 1, 15, 9, 0, 0), utc(1999, 7, 9, 8, 0, 0)]


def _free_slot(conn):
    """A registry slot without connection events.

    The tests write their own history, so they need a slot that has none; a slot that already
    has events belongs to whatever data the target database holds.
    """
    slots = _slot_map(conn)
    with conn.cursor() as cur:
        cur.execute("SELECT DISTINCT mpp_tracking_slot_id FROM mpp_connection_event")
        used = {row[0] for row in cur.fetchall()}
    free = sorted((code, slot_id) for code, slot_id in slots.items() if slot_id not in used)
    assert free, "every tracker slot already has connection events; clean the test database"
    return free[0]


def _create_cell(conn, purpose):
    """A cell named TEST-COHERENCE-<purpose>-<random>, so runs cannot collide."""
    name = f"TEST-COHERENCE-{purpose}-{uuid.uuid4().hex[:8]}"
    with conn.cursor() as cur:
        cur.execute("INSERT INTO solar_cell (name) VALUES (%s) RETURNING id", (name,))
        return cur.fetchone()[0]


def _event(cell_id, slot_id, event_type, timestamp):
    return {
        "event_type": event_type,
        "timestamp": timestamp,
        "cell_id": cell_id,
        "slot_id": slot_id,
    }


def _insert_events(conn, rows):
    """Writes connection events the way the Events setup tab does.

    dashboard/db.py:insert_events() sends every row of one submit as a batch in grid order
    inside a single transaction, so a cell's 'connection' row reaches the database before its
    'disconnection' row and the coherence trigger only sees the finished transaction.
    """
    with conn.cursor() as cur:
        psycopg2.extras.execute_batch(
            cur,
            """INSERT INTO mpp_connection_event
                   (event_type, mode_id, timestamp, solar_cell_id, mpp_tracking_slot_id)
               VALUES (%(event_type)s,
                       CASE WHEN %(event_type)s = 'connection'
                            THEN (SELECT id FROM mpp_connection_mode
                                  WHERE code = 'mpp_tracking') END,
                       %(timestamp)s, %(cell_id)s, %(slot_id)s)""",
            rows,
        )
    conn.commit()


def _slot_events(conn, slot_id):
    """(cell_id, event_type, timestamp) of the slot, oldest first."""
    with conn.cursor() as cur:
        cur.execute(
            """SELECT solar_cell_id, event_type, timestamp
               FROM mpp_connection_event WHERE mpp_tracking_slot_id = %s
               ORDER BY timestamp, id""",
            (slot_id,),
        )
        return cur.fetchall()


def test_connection_coherence_old_cell_joins_a_slot_with_a_connected_cell(conn):
    """An old cell joins a channel whose new cell is still connected.

    The setup tab submits the old cell's connection and its disconnection together, dated
    before the new cell's (still open) connection. The interval does not overlap, so the
    slot stays coherent and the submission goes through: the coherence check runs at COMMIT
    and never sees the half-written state in which the old cell's connection is on the slot
    without its disconnection.
    """
    _, slot_id = _free_slot(conn)
    new_cell = _create_cell(conn, "new")
    old_cell = _create_cell(conn, "old")
    conn.commit()

    # The new cell is on the channel since 1999-06-15 (00:00 UTC, as the setup tab dates it)
    # and has no disconnection, so it is still connected.
    _insert_events(conn, [_event(new_cell, slot_id, "connection", utc(1999, 6, 15))])

    _insert_events(
        conn,
        [
            _event(old_cell, slot_id, "connection", utc(1999, 6, 1)),
            _event(old_cell, slot_id, "disconnection", utc(1999, 6, 10)),
        ],
    )

    assert _slot_events(conn, slot_id) == [
        (old_cell, "connection", utc(1999, 6, 1)),
        (old_cell, "disconnection", utc(1999, 6, 10)),
        (new_cell, "connection", utc(1999, 6, 15)),
    ]
    # The slot still belongs to the new cell.
    assert _scalar(
        conn,
        """SELECT solar_cell_id FROM mpp_connection_event
           WHERE mpp_tracking_slot_id = %s ORDER BY timestamp DESC, id DESC LIMIT 1""",
        (slot_id,),
    ) == new_cell


@pytest.mark.parametrize(
    "old_date",
    [
        utc(1999, 7, 1),  # after the new cell's connection
        utc(1999, 6, 1),  # before it, but the old cell never gets disconnected
    ],
)
def test_connection_coherence_second_open_connection_is_rejected(conn, old_date):
    """Two cells connected at the same time on one slot stay rejected.

    The old cell is submitted without a disconnection, so it would be the second open
    connection of the slot. The check has to reject it whatever its date, and the whole
    submission has to leave nothing behind.
    """
    _, slot_id = _free_slot(conn)
    new_cell = _create_cell(conn, "new")
    old_cell = _create_cell(conn, "old")
    conn.commit()
    _insert_events(conn, [_event(new_cell, slot_id, "connection", utc(1999, 6, 15))])

    with pytest.raises(psycopg2.errors.CheckViolation) as excinfo:
        _insert_events(conn, [_event(old_cell, slot_id, "connection", old_date)])
    conn.rollback()

    assert f"slot {slot_id}" in str(excinfo.value)
    assert "two connection events in a row" in str(excinfo.value)
    assert _slot_events(conn, slot_id) == [(new_cell, "connection", utc(1999, 6, 15))]


def test_connection_coherence_overlapping_interval_is_rejected(conn):
    """A closed interval that runs into the connected cell's time window is a double booking."""
    _, slot_id = _free_slot(conn)
    new_cell = _create_cell(conn, "new")
    old_cell = _create_cell(conn, "old")
    conn.commit()
    _insert_events(conn, [_event(new_cell, slot_id, "connection", utc(1999, 6, 15))])

    # 1999-06-01 .. 1999-06-20 overlaps 1999-06-15 .. (still open).
    with pytest.raises(psycopg2.errors.CheckViolation):
        _insert_events(
            conn,
            [
                _event(old_cell, slot_id, "connection", utc(1999, 6, 1)),
                _event(old_cell, slot_id, "disconnection", utc(1999, 6, 20)),
            ],
        )
    conn.rollback()

    assert _slot_events(conn, slot_id) == [(new_cell, "connection", utc(1999, 6, 15))]


def test_connection_coherence_moving_an_event_checks_both_slots(conn):
    """An UPDATE that moves an event to another slot is validated on the slot it leaves too."""
    slots = _slot_map(conn)
    with conn.cursor() as cur:
        cur.execute("SELECT DISTINCT mpp_tracking_slot_id FROM mpp_connection_event")
        used = {row[0] for row in cur.fetchall()}
    free = sorted(slot_id for slot_id in slots.values() if slot_id not in used)
    assert len(free) >= 2, "two tracker slots without connection events are needed"
    slot_a, slot_b = free[:2]
    first, second = _create_cell(conn, "first"), _create_cell(conn, "second")
    conn.commit()
    _insert_events(
        conn,
        [
            _event(first, slot_a, "connection", utc(1999, 6, 1)),
            _event(first, slot_a, "disconnection", utc(1999, 6, 10)),
            _event(second, slot_a, "connection", utc(1999, 6, 15)),
            _event(second, slot_a, "disconnection", utc(1999, 6, 20)),
        ],
    )

    def move(cell_id, event_type, to_slot):
        with conn.cursor() as cur:
            cur.execute(
                """UPDATE mpp_connection_event SET mpp_tracking_slot_id = %s
                   WHERE solar_cell_id = %s AND event_type = %s""",
                (to_slot, cell_id, event_type),
            )
        conn.commit()

    # Only the second cell's connection moves: slot B gets a lone connection, which is fine,
    # but slot A is left with two disconnections in a row. Only the check of the slot the
    # event leaves can catch that.
    with pytest.raises(psycopg2.errors.CheckViolation):
        move(second, "connection", slot_b)
    conn.rollback()
    assert len(_slot_events(conn, slot_a)) == 4 and not _slot_events(conn, slot_b)

    # A whole closed interval moves in one transaction: both slots stay coherent.
    with conn.cursor() as cur:
        cur.execute(
            """UPDATE mpp_connection_event SET mpp_tracking_slot_id = %s
               WHERE solar_cell_id = %s""",
            (slot_b, second),
        )
    conn.commit()
    assert [row[0] for row in _slot_events(conn, slot_a)] == [first, first]
    assert [row[0] for row in _slot_events(conn, slot_b)] == [second, second]


def test_connection_coherence_second_disconnection_is_rejected(conn):
    """The mirror case: a disconnection that closes nothing is still rejected."""
    _, slot_id = _free_slot(conn)
    new_cell = _create_cell(conn, "new")
    conn.commit()
    _insert_events(
        conn,
        [
            _event(new_cell, slot_id, "connection", utc(1999, 6, 15)),
            _event(new_cell, slot_id, "disconnection", utc(1999, 6, 20)),
        ],
    )

    with pytest.raises(psycopg2.errors.CheckViolation):
        _insert_events(conn, [_event(new_cell, slot_id, "disconnection", utc(1999, 6, 25))])
    conn.rollback()

    assert len(_slot_events(conn, slot_id)) == 2


def _spectral_fixture(tmp_path, fixture_name, models):
    """
    Writes a fixture copy whose Sensor-row models are all renamed to TEST- prefixed ones.

    `models` must cover every model in the fixture: a test that leaves a real model name in
    the file would register or write rows under the names the real files use.
    """
    text = (FIXTURES / fixture_name).read_text()
    sensor_row = next(line for line in text.splitlines() if line.startswith("Sensor,"))
    file_models = {cell.strip() for cell in sensor_row.split(",")[1:] if cell.strip()}
    assert file_models == set(models), (
        f"rename every model of {fixture_name}: file has {sorted(file_models)}, "
        f"got {sorted(models)}"
    )
    assert all(new.startswith(TEST_SENSOR_PREFIX) for new in models.values())

    for old in sorted(models, key=len, reverse=True):
        text = text.replace(old, models[old])
    path = tmp_path / "1999010100.CSV"
    path.write_text(text)
    return path


def test_spectral_file_with_a_different_wavelength_axis_fails(conn, tmp_path):
    from registry import upsert_spectral_sensor
    from spectral import ingest_spectral_file

    # Register the head with an axis that differs from the file's 300/301/1800 nm, the way
    # a head ingested from another export generation would be registered.
    upsert_spectral_sensor(conn, "TEST-AXIS-711", "EKO WISER 35", [300.0, 301.0])

    csv_path = _spectral_fixture(
        tmp_path,
        "spectral_2026_no_label_row.CSV",
        {"MS-711": "TEST-AXIS-711", "MS-712": "TEST-AXIS-712"},
    )

    ingest_spectral_file(conn, csv_path, "spectral:test/1999-axis.CSV", 1000, False)

    assert _scalar(conn, """SELECT status FROM ingestion_log
                             WHERE folder_name='spectral:test/1999-axis.CSV'""") == "failed"
    assert _scalar(conn, """SELECT error_message FROM ingestion_log
                             WHERE folder_name='spectral:test/1999-axis.CSV'""").startswith(
        "wavelength axis mismatch")
    assert _scalar(conn, """SELECT count(*) FROM spectral_measurement
                             WHERE spectral_sensor_id IN (
                                 SELECT id FROM spectral_sensor
                                 WHERE serial_number LIKE 'TEST-%')""") == 0


def test_spectral_axis_mismatch_writes_no_rows_for_the_other_heads(conn, tmp_path):
    from registry import upsert_spectral_sensor
    from spectral import ingest_spectral_file

    # Only the last head of the file mismatches. The earlier heads are registered by the
    # same ingest run and must not keep measurements under a file marked failed.
    upsert_spectral_sensor(conn, "TEST-ORDER-712", "EKO WISER", [300.0, 999.0, 1800.0])

    csv_path = _spectral_fixture(
        tmp_path,
        "spectral_2018_with_label_row.CSV",
        {
            "MS-711": "TEST-ORDER-711",
            "MS-712": "TEST-ORDER-712",
            "Merge": "TEST-ORDER-Merge",
        },
    )

    ingest_spectral_file(conn, csv_path, "spectral:test/1998-order.CSV", 1000, False)

    assert _scalar(conn, """SELECT status FROM ingestion_log
                             WHERE folder_name='spectral:test/1998-order.CSV'""") == "failed"
    assert _scalar(conn, """SELECT count(*) FROM spectral_measurement m
                             JOIN spectral_sensor s ON s.id = m.spectral_sensor_id
                             WHERE s.serial_number LIKE 'TEST-%'""") == 0


def test_spectral_merge_column_is_stored_as_its_own_sensor(conn, tmp_path):
    from spectral import ingest_spectral_file

    csv_path = _spectral_fixture(
        tmp_path,
        "spectral_2018_with_label_row.CSV",
        {"MS-711": "TEST-MS-711", "MS-712": "TEST-MS-712", "Merge": "TEST-Merge"},
    )
    ingest_spectral_file(conn, csv_path, "spectral:test/1998-merge.CSV", 1000, False)

    assert _scalar(conn, """SELECT status FROM ingestion_log
                             WHERE folder_name='spectral:test/1998-merge.CSV'""") == "completed"
    assert _scalar(conn, """SELECT count(*) FROM spectral_sensor
                             WHERE serial_number IN ('TEST-MS-711', 'TEST-MS-712', 'TEST-Merge')""") == 3
    assert _scalar(conn, """SELECT instrument FROM spectral_sensor
                             WHERE serial_number = 'TEST-Merge'""") == "EKO WISER"
    assert _scalar(conn, """SELECT array_length(wavelengths_nm, 1) FROM spectral_sensor
                             WHERE serial_number = 'TEST-Merge'""") == 3
    # Two timestamp groups in the file, each with its own Date/Time row.
    assert _scalar(conn, """SELECT count(*) FROM spectral_measurement m
                             JOIN spectral_sensor s ON s.id = m.spectral_sensor_id
                             WHERE s.serial_number = 'TEST-Merge'""") == 2
    # Merge is stored as the file has it (22.08 at 300 nm), not derived from the two heads.
    assert _scalar(conn, """SELECT m.irradiance_w_m2_um[1] FROM spectral_measurement m
                             JOIN spectral_sensor s ON s.id = m.spectral_sensor_id
                             WHERE s.serial_number = 'TEST-Merge'
                             ORDER BY m.timestamp LIMIT 1""") == 22.08
