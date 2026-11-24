"""Tests of what the folder ingestion logs (no database).

The stand-in connection here is only for dry runs, where no statement is sent: it gives the
modules a cursor to open and records nothing. Real runs are covered by test_ingest_db.py.
"""
import logging

from constants import BOARDS, CHANNELS, SLOT_CODE_PATTERN
from mpp import ingest_mpp_folder


class _NullCursor:
    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False


class _NullConnection:
    """Dry-run stand-in for a psycopg2 connection: no statements, no commits."""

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
