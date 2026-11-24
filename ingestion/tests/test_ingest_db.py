"""End-to-end ingestion tests against a database with the migrations applied.

Run only against a local/CI database, never production:

    INGEST_TEST_DB=1 PGHOST=localhost PGPORT=5440 PGDATABASE=outdoor_dev PGUSER=dev PGPASSWORD=dev pytest -m db

The tests write rows dated 1999 and delete them afterwards.
"""
import datetime
import logging
import os
from pathlib import Path

import pytest

pytestmark = pytest.mark.db

UTC = datetime.timezone.utc
SLOT = "PC01_board01_channel01"
TEMP_SERIAL = "00000000000000A0"
OLD_SERIALS = ("TESTOLD0000000A1", "TESTOLD0000000A2")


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
    with connection.cursor() as cur:
        cur.execute("DELETE FROM mpp_measurement WHERE timestamp < '2000-01-01'")
        cur.execute("DELETE FROM temperature_measurement WHERE timestamp < '2000-01-01'")
        cur.execute("DELETE FROM irradiance_measurement WHERE timestamp < '2000-01-01'")
        cur.execute("DELETE FROM ingestion_log WHERE folder_name LIKE 'data_1999%'"
                    " OR folder_name LIKE 'all_1999%'"
                    " OR folder_name LIKE 'spectral:test/%'")
    connection.commit()


@pytest.fixture(autouse=True)
def clean(conn):
    _cleanup(conn)
    yield


def _slot_map(conn):
    from registry import build_slot_map, ensure_registry

    return build_slot_map(conn, ensure_registry(conn))


def _scalar(conn, sql, params=()):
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


def test_spectral_file_with_a_different_wavelength_axis_fails(conn, tmp_path):
    from registry import upsert_spectral_sensor
    from spectral import ingest_spectral_file

    # Register the head with an axis that differs from the file's 300/301/1800 nm, the way
    # a head ingested from another export generation would be registered.
    upsert_spectral_sensor(conn, "TEST-AXIS-711", "EKO WISER 35", [300.0, 301.0])

    source = (Path(__file__).parent / "fixtures" / "spectral_2026_no_label_row.CSV").read_text()
    csv_path = tmp_path / "1999010100.CSV"
    csv_path.write_text(source.replace("MS-711", "TEST-AXIS-711"))

    ingest_spectral_file(conn, csv_path, "spectral:test/1999-axis.CSV", 1000, False)

    assert _scalar(conn, """SELECT status FROM ingestion_log
                             WHERE folder_name='spectral:test/1999-axis.CSV'""") == "failed"
    assert _scalar(conn, """SELECT count(*) FROM spectral_measurement m
                             JOIN spectral_sensor s ON s.id = m.spectral_sensor_id
                             WHERE s.serial_number = 'TEST-AXIS-711'""") == 0


def test_spectral_merge_column_is_stored_as_its_own_sensor(conn):
    from spectral import ingest_spectral_file

    csv_path = Path(__file__).parent / "fixtures" / "spectral_2018_with_label_row.CSV"
    ingest_spectral_file(conn, csv_path, "spectral:test/1998-merge.CSV", 1000, False)

    assert _scalar(conn, """SELECT count(*) FROM spectral_sensor
                             WHERE serial_number IN ('MS-711', 'MS-712', 'Merge')""") == 3
    assert _scalar(conn, """SELECT instrument FROM spectral_sensor
                             WHERE serial_number = 'Merge'""") == "EKO WISER"
    assert _scalar(conn, """SELECT array_length(wavelengths_nm, 1) FROM spectral_sensor
                             WHERE serial_number = 'Merge'""") == 3
    assert _scalar(conn, """SELECT count(*) FROM spectral_measurement m
                             JOIN spectral_sensor s ON s.id = m.spectral_sensor_id
                             WHERE s.serial_number = 'Merge'""") == 2
    # Merge is stored as the file has it (22.08 at 300 nm), not derived from the two heads.
    assert _scalar(conn, """SELECT m.irradiance_w_m2_um[1] FROM spectral_measurement m
                             JOIN spectral_sensor s ON s.id = m.spectral_sensor_id
                             WHERE s.serial_number = 'Merge'
                             ORDER BY m.timestamp LIMIT 1""") == 22.08
