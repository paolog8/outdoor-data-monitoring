"""Tests of what the folder ingestion logs (no database).

The stand-in connection here is only for dry runs: it answers reads (the spectral axis check
asks for the stored wavelength axis) with "nothing stored" and records no writes. Real runs
are covered by test_ingest_db.py.
"""
import logging

from constants import BOARDS, CHANNELS, SLOT_CODE_PATTERN
from mpp import ingest_mpp_folder


class _NullCursor:
    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False

    def execute(self, *args, **kwargs):
        pass

    def fetchone(self):
        return None


class _NullConnection:
    """Dry-run stand-in for a psycopg2 connection: reads return nothing, no commits."""

    def cursor(self):
        return _NullCursor()

    def commit(self):
        pass

    def rollback(self):
        pass


def _all_slots():
    """A slot map with an id for every board/channel, as a real tracker has."""
    return {
        SLOT_CODE_PATTERN.format(board, channel): index
        for index, (board, channel) in enumerate(
            ((b, c) for b in BOARDS for c in CHANNELS), start=1
        )
    }


def _mpp_file(name: str, value: str = "0.05") -> str:
    return f"2025-07-10T11:51:48\t{value}\t0.146439\t0.348125\n"


def test_missing_mpp_files_are_counted_once_per_folder(tmp_path, caplog):
    folder = tmp_path / "data_20251126" / "data"
    folder.mkdir(parents=True)
    (folder / "output_board1_channel1.txt").write_text(_mpp_file("output_board1_channel1.txt"))
    (folder / "output_board1_channel2.txt").write_text(_mpp_file("output_board1_channel2.txt"))

    with caplog.at_level(logging.INFO):
        inserted = ingest_mpp_folder(_NullConnection(), _all_slots(), folder, 1000, True)

    assert inserted == 0
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert warnings == [f"238 of 240 MPP files missing in {folder}"]

    names_line = [r.getMessage() for r in caplog.records if "Missing MPP files in" in r.getMessage()]
    assert len(names_line) == 1
    assert "output_board1_channel3.txt" in names_line[0]
    assert "output_board10_channel24.txt" in names_line[0]
    assert "output_board1_channel1.txt" not in names_line[0]


def test_a_folder_with_all_mpp_files_logs_no_missing_warning(tmp_path, caplog):
    folder = tmp_path / "data_20251127" / "data"
    folder.mkdir(parents=True)
    for board in BOARDS:
        for channel in CHANNELS:
            (folder / f"output_board{board}_channel{channel}.txt").write_text(_mpp_file("x"))

    with caplog.at_level(logging.INFO):
        ingest_mpp_folder(_NullConnection(), _all_slots(), folder, 1000, True)

    assert [r.getMessage() for r in caplog.records if "missing" in r.getMessage()] == []


def _messages(caplog):
    return [r.getMessage() for r in caplog.records]


def test_dry_run_reports_parsed_rows_instead_of_zero_committed(tmp_path, caplog, monkeypatch):
    import irradiance
    import temperature

    monkeypatch.setattr(irradiance, "upsert_irradiance_sensor", lambda conn, channel: 7)
    monkeypatch.setattr(temperature, "upsert_temperature_sensor", lambda conn, serial: 5)

    folder = tmp_path / "data_20251128" / "data"
    folder.mkdir(parents=True)
    (folder / "output_board1_channel1.txt").write_text(_mpp_file("x"))
    (folder / "PT-104_channel_01.txt").write_text("2025-07-10T11:51:48\t1000\t0.5\n")
    (folder / "m7004_ID_00000000000000A0.txt").write_text("2025-07-10T11:51:48\t25.5\n")

    with caplog.at_level(logging.INFO):
        ingest_mpp_folder(_NullConnection(), _all_slots(), folder, 1000, True)
        irradiance.ingest_irradiance_folder(_NullConnection(), folder, 1000, True)
        temperature.ingest_temperature_folder(_NullConnection(), folder, 1000, True)

    messages = _messages(caplog)
    assert "[DRY RUN] Parsed 1 MPP rows from data_20251128/output_board1_channel1.txt, " \
        "nothing written" in messages
    assert "[DRY RUN] Parsed 1 irradiance rows from data_20251128/PT-104_channel_01.txt, " \
        "nothing written" in messages
    assert "[DRY RUN] Parsed 1 temperature rows from data_20251128/" \
        "m7004_ID_00000000000000A0.txt, nothing written" in messages
    assert [m for m in messages if m.startswith("Committed")] == []


def test_dry_run_of_an_early_export_reports_parsed_temperature_rows(tmp_path, caplog, monkeypatch):
    import temperature

    monkeypatch.setattr(temperature, "upsert_temperature_sensor", lambda conn, serial: 5)

    folder = tmp_path / "all_20251129"
    folder.mkdir(parents=True)
    (folder / "TemperatureLog_started_2025-07-10_10-00-00.csv").write_text(
        "time, 00000000000000A0\n2025-07-10T11:51:48,25.5\n")

    with caplog.at_level(logging.INFO):
        temperature.ingest_temperature_csv_folder(_NullConnection(), folder, 1000, True)

    messages = _messages(caplog)
    assert "[DRY RUN] Parsed 1 temperature rows from all_20251129/" \
        "TemperatureLog_started_2025-07-10_10-00-00.csv sensor 00000000000000A0, " \
        "nothing written" in messages
    assert [m for m in messages if m.startswith("Committed")] == []


def test_dry_run_of_a_spectral_file_reports_parsed_rows(tmp_path, caplog, monkeypatch):
    import spectral
    from pathlib import Path

    monkeypatch.setattr(spectral, "upsert_spectral_sensor", lambda conn, model, instrument, wavelengths: 1)

    csv_path = Path(__file__).parent / "fixtures" / "spectral_2026_no_label_row.CSV"
    with caplog.at_level(logging.INFO):
        spectral.ingest_spectral_file(_NullConnection(), csv_path, "spectral:test/1999.CSV", 1000, True)

    messages = _messages(caplog)
    assert [m for m in messages if m.startswith("Committed")] == []
    assert len([m for m in messages if m.startswith("[DRY RUN] Parsed") and "spectral rows from" in m]) == 2
