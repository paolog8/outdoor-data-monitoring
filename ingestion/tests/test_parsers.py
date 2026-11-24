"""Parser tests (no database). Fixtures are lines cut from real export files.

The measurement software writes naive timestamps in local time (Europe/Berlin).
They must be stored as the matching UTC instant.
"""
import datetime
import logging
from decimal import Decimal
from pathlib import Path

import pytest

import math

from constants import (
    FOLDER_RE,
    FOLDER_RE_OLD,
    IRRADIANCE_FILE_RE,
    LOCAL_TZ,
    MBOX_FILE_RE,
    MBOX_RAW_SCALE,
    TEMP_FILE_OLD_RE,
)
from ingest import unmatched_files
from irradiance import parse_irradiance_file
from mpp import parse_file as parse_mpp_file
from spectral import (
    SpectralFileStructureError,
    axis_matches,
    describe_axis,
    parse_spectral_file,
)
from temperature import parse_temperature_csv, parse_temperature_file
from timeutil import local_to_utc, utc_to_local

FIXTURES = Path(__file__).parent / "fixtures"
UTC = datetime.timezone.utc


def utc(*args):
    return datetime.datetime(*args, tzinfo=UTC)


# --- local_to_utc ---------------------------------------------------------

def test_local_to_utc_winter_is_one_hour_behind():
    assert local_to_utc(datetime.datetime(2025, 11, 14, 16, 45, 59)) == utc(2025, 11, 14, 15, 45, 59)


def test_local_to_utc_summer_is_two_hours_behind():
    assert local_to_utc(datetime.datetime(2025, 7, 10, 11, 51, 48)) == utc(2025, 7, 10, 9, 51, 48)


def test_utc_to_local_is_the_inverse_of_local_to_utc():
    assert utc_to_local(utc(2025, 11, 14, 15, 45, 59)) == \
        datetime.datetime(2025, 11, 14, 16, 45, 59, tzinfo=LOCAL_TZ)
    assert utc_to_local(utc(2025, 7, 10, 9, 51, 48)).hour == 11
    naive = datetime.datetime(2025, 7, 10, 11, 51, 48)
    assert utc_to_local(naive) is naive


def test_local_to_utc_result_is_utc_aware():
    assert local_to_utc(datetime.datetime(2025, 7, 10, 12, 0)).utcoffset() == datetime.timedelta(0)


def test_local_to_utc_repeated_autumn_hour_takes_first_occurrence():
    # 2024-10-27 02:30 happens twice; the system does not record at night, so this only
    # documents the (deterministic) behaviour: the first, still-summer-time occurrence.
    assert local_to_utc(datetime.datetime(2024, 10, 27, 2, 30)) == utc(2024, 10, 27, 0, 30)


def test_local_to_utc_leaves_aware_timestamps_alone():
    aware = datetime.datetime(2025, 7, 10, 12, 0, tzinfo=UTC)
    assert local_to_utc(aware) == aware


# --- MPP files ------------------------------------------------------------

def test_mpp_winter_row_is_converted_to_utc():
    rows = parse_mpp_file(FIXTURES / "mpp_winter.txt")
    ts, power, current, voltage = rows[0]
    assert ts == utc(2025, 11, 14, 15, 45, 59)
    assert (power, current, voltage) == (0.000036, -0.021966, -0.001625)
    assert len(rows) == 3


def test_mpp_summer_row_is_converted_to_utc():
    rows = parse_mpp_file(FIXTURES / "mpp_summer.txt")
    ts, power, current, voltage = rows[0]
    assert ts == utc(2025, 7, 10, 9, 51, 48)
    assert (power, current, voltage) == (0.050979, 0.146439, 0.348125)


def test_mpp_skips_malformed_rows(tmp_path, caplog):
    f = tmp_path / "output_board1_channel1.txt"
    f.write_text(
        "2025-11-14T16:45:59\t0.1\t0.2\t0.3\n"
        "2025-11-14T16:46:29\t0.1\t0.2\n"            # too few columns
        "not-a-time\t0.1\t0.2\t0.3\n"                 # bad timestamp
        "2025-11-14T16:47:13\tabc\t0.2\t0.3\n"        # bad number
        "2025-11-14T16:47:44\t0.4\t0.5\t0.6\n"
    )
    with caplog.at_level(logging.WARNING):
        rows = parse_mpp_file(f)
    assert [r[0] for r in rows] == [utc(2025, 11, 14, 15, 45, 59), utc(2025, 11, 14, 15, 47, 44)]
    assert len(caplog.records) == 3


def test_mpp_empty_file_gives_no_rows(tmp_path):
    f = tmp_path / "output_board1_channel1.txt"
    f.write_text("")
    assert parse_mpp_file(f) == []


# --- temperature, irradiance ------------------------------------------------

def test_temperature_row_is_converted_to_utc():
    rows = parse_temperature_file(FIXTURES / "m7004_ID_1F00000B7284CF28.txt")
    assert rows[0] == (utc(2025, 11, 14, 15, 45, 59), 10.68)
    assert len(rows) == 3


def test_irradiance_row_is_converted_to_utc():
    rows = parse_irradiance_file(FIXTURES / "PT-104_channel_01.txt")
    assert rows[0] == (utc(2025, 11, 14, 15, 45, 59), -111687, -2.597)
    assert len(rows) == 3


def test_mbox_file_name_with_blanks_before_extension_is_matched():
    assert MBOX_FILE_RE.match("mbox_ID_S19057654       .txt").group(1) == "S19057654"
    assert MBOX_FILE_RE.match("mbox_ID_S19057654.txt").group(1) == "S19057654"
    assert not MBOX_FILE_RE.match("errorLog_M-box.txt")
    assert not IRRADIANCE_FILE_RE.match("mbox_ID_S19057654       .txt")


def test_mbox_raw_value_is_scaled_to_the_integer_unit_of_the_pt104_files():
    rows = parse_irradiance_file(FIXTURES / "mbox_ID_S19057654       .txt", MBOX_RAW_SCALE)
    assert rows[0] == (utc(2025, 11, 14, 15, 45, 59), 43412000, 878.794)
    assert [r[1] for r in rows[1:]] == [1000, -1000]


# --- old temperature CSV (all_YYYYMMDD folders) -------------------------------

def test_old_temperature_csv_is_split_per_sensor_with_clean_names():
    data = parse_temperature_csv(FIXTURES / "TemperatureLog_sample.csv")
    # The header is "time, A100..., 3900..." (space after the comma): names must be stripped.
    assert sorted(data) == ["3900000A10BB0D28", "A100000A109B7628"]
    assert data["A100000A109B7628"][0] == (utc(2021, 11, 19, 16, 21, 12), 12.5)
    assert len(data["3900000A10BB0D28"]) == 2


def test_old_temperature_csv_skips_empty_and_invalid_cells(tmp_path):
    f = tmp_path / "TemperatureLog_started_2022-01-01_00-00-00.csv"
    f.write_text(
        "time, S1, S2\n"
        "2022-07-01T12:00:00,20.5,\n"                 # S2 empty
        "2022-07-01T12:00:30,nan,21.0\n"              # S1 NaN
        "bad-time,22.0,22.0\n"
        "2022-07-01T12:01:00,23.0,23.5\n"
    )
    data = parse_temperature_csv(f)
    assert data["S1"] == [(utc(2022, 7, 1, 10, 0, 0), 20.5), (utc(2022, 7, 1, 10, 1, 0), 23.0)]
    assert data["S2"] == [(utc(2022, 7, 1, 10, 0, 30), 21.0), (utc(2022, 7, 1, 10, 1, 0), 23.5)]


# --- spectral files ---------------------------------------------------------
#
# Two layouts are in the exports: 2025+ files have 7 header rows and start the data
# at row 7, older files have a 'Wavelength(nm)' label row in row 7. Both must parse to
# the same wavelength axis; the label row must not be mistaken for data or vice versa.
# The WISER writes naive local time, so the timestamps must come out as UTC like every
# other export (winter +1, summer +2).

def test_spectral_2025_layout_starts_at_300_nm():
    data = parse_spectral_file(FIXTURES / "spectral_2026_no_label_row.CSV")
    assert set(data) == {"MS-711", "MS-712"}
    assert data["MS-711"]["wavelengths"] == [300.0, 301.0, 1800.0]
    assert data["MS-711"]["instrument"] == "EKO WISER 35"

    ts, irr, exp_ms, temp_c, power_v = data["MS-711"]["measurements"][0]
    assert ts == utc(2026, 2, 1, 11, 0)     # 12:00 local time in winter
    assert irr[:2] == [0.37, 0.47]          # the 300 nm row must not be skipped
    assert math.isnan(irr[2])
    assert (exp_ms, temp_c, power_v) == (500, 23.9, 5.9)

    ts, irr, *_ = data["MS-711"]["measurements"][1]
    assert ts == utc(2026, 2, 1, 11, 5)
    assert irr[:2] == [0.38, 0.42]


def test_spectral_inactive_wavelengths_are_nan_per_sensor():
    data = parse_spectral_file(FIXTURES / "spectral_2026_no_label_row.CSV")
    irr = data["MS-712"]["measurements"][0][1]
    assert math.isnan(irr[0]) and math.isnan(irr[1])
    assert irr[2] == 1.23
    assert data["MS-712"]["measurements"][0][2] == 2000


def test_spectral_2018_layout_with_label_row():
    data = parse_spectral_file(FIXTURES / "spectral_2018_with_label_row.CSV")
    assert set(data) == {"MS-711", "MS-712", "Merge"}
    assert data["MS-711"]["wavelengths"] == [300.0, 301.0, 1800.0]
    assert data["MS-711"]["instrument"] == "EKO WISER"
    assert data["MS-711"]["measurements"][0][0] == utc(2018, 8, 7, 10, 20, 27)  # summer +2
    # The file repeats Date/Time for every column group; both times must survive, or the
    # second group collides with the first on the (sensor, timestamp) key and is dropped.
    assert [m[0] for m in data["MS-711"]["measurements"]] == [
        utc(2018, 8, 7, 10, 20, 27), utc(2018, 8, 7, 10, 25, 0)]
    assert data["MS-711"]["measurements"][0][1][:2] == [22.08, 25.37]
    irr_712 = data["MS-712"]["measurements"][0][1]
    assert math.isnan(irr_712[0]) and math.isnan(irr_712[1])
    assert irr_712[2] == 0.91
    # Merge is its own sensor with values across the whole axis.
    assert data["Merge"]["measurements"][0][1] == [22.08, 25.37, 0.91]


def test_spectral_axis_matches_handles_numeric_arrays():
    # psycopg2 returns wavelengths_nm (NUMERIC[]) as Decimal, the parser produces floats.
    assert axis_matches([Decimal("300.00"), Decimal("301.00")], [300.0, 301.0])
    assert not axis_matches([Decimal("300.00"), Decimal("301.00")], [300.0, 302.0])
    assert not axis_matches([Decimal("300.00")], [300.0, 301.0])
    assert not axis_matches(None, [300.0])
    assert not axis_matches([], [300.0])


def test_spectral_axis_matches_at_the_stored_numeric_precision():
    # wavelengths_nm is NUMERIC(7,2), so a finer axis is stored rounded and must still
    # compare equal to the same file on the next run.
    assert axis_matches([Decimal("300.00"), Decimal("300.25")], [300.0, 300.2549])
    assert axis_matches([Decimal("300.00"), Decimal("300.25")], [300.0, 300.2451])
    assert not axis_matches([Decimal("300.00"), Decimal("300.25")], [300.0, 300.26])


def test_describe_axis_keeps_messages_short():
    assert describe_axis([Decimal("300.00"), Decimal("301.00"), Decimal("1800.00")]) == (
        "300-1800 nm, 3 points"
    )
    assert describe_axis([]) == "no wavelengths"


def test_spectral_file_summary_reports_the_local_and_the_utc_clock(capsys):
    import importlib.util

    script = Path(__file__).resolve().parents[2] / "scripts" / "spectral_file_summary.py"
    spec = importlib.util.spec_from_file_location("spectral_file_summary", script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    assert module.main([str(FIXTURES / "spectral_2018_with_label_row.CSV")]) == 0
    out = capsys.readouterr().out
    # 12:20:27 in the file header is 10:20:27 UTC: both clocks must be labelled.
    assert "2018-08-07 12:20:27 .. 2018-08-07 12:25:00 local (Europe/Berlin)" in out
    assert "2018-08-07 10:20:27 .. 2018-08-07 10:25:00 UTC" in out


def test_spectral_wrong_label_row_is_rejected(tmp_path):
    f = tmp_path / "2026020112.CSV"
    f.write_text(
        "Date,2026/02/01,,\n"
        "Time,12:00:00,,\n"
        "Memo,EKO WISER 35,,\n"
        "Sensor,MS-711,MS-712,\n"
        "Exposure Time(msec),500,2000,\n"
        "Sensor Temp.(deg),23.9,7.9,\n"
        "Power(V),5.9,5.0,\n"
        "Not a label row,Irradiance(W/m2/um),Irradiance(W/m2/um),\n"
        "300.00,0.37,,\n"
    )
    with pytest.raises(SpectralFileStructureError, match="Wavelength"):
        parse_spectral_file(f)


def test_spectral_missing_header_row_is_rejected(tmp_path):
    f = tmp_path / "2026020112.CSV"
    f.write_text("Date,2026/02/01,,\n300.00,0.37,,\n")
    with pytest.raises(SpectralFileStructureError):
        parse_spectral_file(f)


# --- folder / file name patterns ---------------------------------------------

@pytest.mark.parametrize("name", ["data_20240222", "data_20261029"])
def test_daily_export_folder_names(name):
    assert FOLDER_RE.match(name) and not FOLDER_RE_OLD.match(name)


@pytest.mark.parametrize("name", ["all_20211012", "all_20230609"])
def test_old_export_folder_names(name):
    assert FOLDER_RE_OLD.match(name) and not FOLDER_RE.match(name)


@pytest.mark.parametrize("name", ["test", "all_2021", "data_2024022", "all_20220821.zip", "data_20240222_bak"])
def test_other_names_are_not_export_folders(name):
    assert not FOLDER_RE.match(name) and not FOLDER_RE_OLD.match(name)


@pytest.mark.parametrize("name", [
    "TemperatureLog_started_2022-05-14_20-24-40.csv",
    "TemperatureLog2022-05-14_20-24-40.csv",
])
def test_old_temperature_file_names(name):
    assert TEMP_FILE_OLD_RE.match(name)


@pytest.mark.parametrize("name", ["IDs___2021-11-19_17-21-09.csv", "errorLog.txt", "all_20220609.zip"])
def test_other_old_files_are_ignored(name):
    assert not TEMP_FILE_OLD_RE.match(name)


# --- unmatched files in an export folder -------------------------------------
#
# Every file an exporter writes is either ingested or explicitly known and ignored. Anything
# else is reported, so a new export format cannot be skipped silently (the sun tracker file
# went unnoticed that way).

def test_unmatched_files_reports_unknown_export_files(tmp_path):
    for name in (
        "output_board1_channel1.txt",
        "m7004_ID_1F00000B7284CF28.txt",
        "PT-104_channel_01.txt",
        "mbox_ID_S19057654       .txt",
        "errorLog.txt",
        "errorLog_PT-104.txt",
        "event_log.txt",
        "IDs___2021-11-19_17-21-09.csv",
        "Feb 9, 2022 1-32-59 PM.picolog",
        "all_20220609.zip",
    ):
        (tmp_path / name).write_text("")
    (tmp_path / "data").mkdir()                     # subfolders are not files
    (tmp_path / "untitled.txt").write_text("")
    (tmp_path / "Pero semi Modules 2024.csv").write_text("")

    assert unmatched_files(tmp_path, early=False) == ["Pero semi Modules 2024.csv", "untitled.txt"]


def test_unmatched_files_knows_which_sensor_a_folder_name_is_missing(tmp_path):
    (tmp_path / "output_board1_channel99.txt").write_text("")   # no such channel
    assert unmatched_files(tmp_path, early=False) == ["output_board1_channel99.txt"]


def test_unmatched_files_keeps_the_early_temperature_csv_only_for_old_folders(tmp_path):
    name = "TemperatureLog_started_2022-05-14_20-24-40.csv"
    (tmp_path / name).write_text("")
    assert unmatched_files(tmp_path, early=True) == []
    # in a daily export that CSV is not ingested, so it has to be reported there
    assert unmatched_files(tmp_path, early=False) == [name]


# --- a real export -----------------------------------------------------------
#
# data_20260803 is the export that failed in production with `name 'csv' is not
# defined`: the irradiance parser had lost its import, so the first PT-104 file
# aborted the folder. The fixtures are the first rows of that export's files,
# under their real names, and every file type of it is parsed here.

DATA_20260803 = FIXTURES / "data_20260803"


def test_data_20260803_export_files_are_all_parsed():
    first = utc(2026, 7, 23, 16, 22, 32)        # 18:22:32 local time (CEST)

    mpp = parse_mpp_file(DATA_20260803 / "output_board10_channel10.txt")
    assert len(mpp) == 3
    assert mpp[0] == (first, 0.001160, -0.007284, -0.159312)

    temperature = parse_temperature_file(DATA_20260803 / "m7004_ID_3000000F8B22E228.txt")
    assert len(temperature) == 3
    assert temperature[0] == (first, 17.75)

    irradiance_01 = parse_irradiance_file(DATA_20260803 / "PT-104_channel_01.txt")
    assert len(irradiance_01) == 3
    assert irradiance_01[0] == (first, -14880977, -346.069)

    irradiance_03 = parse_irradiance_file(DATA_20260803 / "PT-104_channel_03.txt")
    assert len(irradiance_03) == 3
    assert irradiance_03[0] == (first, 4425206, 87.976)

    sun_tracker = parse_irradiance_file(
        DATA_20260803 / "mbox_ID_S19057654       .txt", MBOX_RAW_SCALE)
    assert len(sun_tracker) == 3
    assert sun_tracker[0] == (first, 8556000, 173.208)

    # Every file of the export is either ingested or known and deliberately ignored.
    assert unmatched_files(DATA_20260803, early=False) == []
