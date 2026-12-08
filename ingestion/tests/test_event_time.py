"""The dashboard's date/time -> stored-timestamp convention (no database, no
streamlit).

The Events page only ever knows a local calendar date, optionally with a time.
What it writes must line up with the measurements, which the ingestion stores as
UTC converted from the local wall clock, and must keep the mpp_connection_event
coherence rule satisfiable when a slot changes cell on a single date.
"""
import datetime
import importlib.util
from pathlib import Path

import pytest

# Loaded by path rather than by adding dashboard/ to sys.path: ingestion/ is on
# the path for this suite (pytest.ini) and also has a db.py, which a directory
# insert would shadow.
_SPEC = importlib.util.spec_from_file_location(
    "dashboard_event_time",
    Path(__file__).resolve().parents[2] / "dashboard" / "event_time.py",
)
event_time = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(event_time)

to_timestamptz = event_time.to_timestamptz

UTC = datetime.timezone.utc


def utc(*args):
    return datetime.datetime(*args, tzinfo=UTC)


# --- a date with no time of day -------------------------------------------

def test_bare_date_connection_is_the_start_of_the_local_day_plus_a_minute():
    # 00:01 CET is 23:01 UTC on the previous day.
    assert to_timestamptz(datetime.date(2026, 1, 10), "connection") == utc(
        2026, 1, 9, 23, 1
    )


def test_bare_date_disconnection_is_the_start_of_the_local_day():
    assert to_timestamptz(datetime.date(2026, 1, 10), "disconnection") == utc(
        2026, 1, 9, 23, 0
    )


def test_summer_offsets_are_two_hours():
    assert to_timestamptz(datetime.date(2026, 7, 10), "connection") == utc(
        2026, 7, 9, 22, 1
    )
    assert to_timestamptz(datetime.date(2026, 7, 10), "disconnection") == utc(
        2026, 7, 9, 22, 0
    )


def test_association_follows_the_connection_rule_and_dissociation_the_disconnection():
    for event_type in ("connection", "association"):
        assert to_timestamptz(datetime.date(2026, 1, 10), event_type) == utc(
            2026, 1, 9, 23, 1
        )
    for event_type in ("disconnection", "dissociation"):
        assert to_timestamptz(datetime.date(2026, 1, 10), event_type) == utc(
            2026, 1, 9, 23, 0
        )


def test_midnight_is_what_a_date_without_a_time_becomes():
    """The data editor hands back midnight when only a date was typed, so the two
    spellings must not disagree."""
    for event_type in ("connection", "association", "disconnection", "dissociation"):
        assert to_timestamptz(
            datetime.date(2026, 1, 10), event_type
        ) == to_timestamptz(datetime.datetime(2026, 1, 10, 0, 0), event_type)


# --- a handover on a single date ------------------------------------------

def test_a_same_date_handover_puts_the_disconnection_before_the_connection():
    """This is the whole point: the two events that swap the cell on a slot are
    ordered old cell out, new cell in, so the slot never reads two connections in
    a row."""
    disconnection = to_timestamptz(datetime.date(2026, 1, 10), "disconnection")
    connection = to_timestamptz(datetime.date(2026, 1, 10), "connection")
    assert disconnection < connection
    assert connection - disconnection == datetime.timedelta(minutes=1)


def test_a_handover_into_the_next_date_is_unaffected():
    disconnection = to_timestamptz(datetime.date(2026, 1, 10), "disconnection")
    connection = to_timestamptz(datetime.date(2026, 1, 11), "connection")
    assert disconnection < connection


# --- explicit times -------------------------------------------------------

def test_a_given_time_is_kept_and_converted_from_local():
    assert to_timestamptz(
        datetime.datetime(2026, 1, 10, 10, 5), "connection"
    ) == utc(2026, 1, 10, 9, 5)
    assert to_timestamptz(
        datetime.datetime(2026, 1, 10, 10, 5), "disconnection"
    ) == utc(2026, 1, 10, 9, 5)


def test_an_explicit_time_can_keep_the_whole_last_day():
    """The documented way to avoid losing the outgoing cell's last day."""
    assert to_timestamptz(
        datetime.datetime(2026, 1, 10, 23, 59), "disconnection"
    ) == utc(2026, 1, 10, 22, 59)


def test_a_connection_at_midnight_is_moved_to_one_minute_past():
    """Midnight is the disconnection default; leaving a connection on it would
    make a same-date handover a tie decided by insertion ids."""
    assert to_timestamptz(
        datetime.datetime(2026, 1, 10, 0, 0), "connection"
    ) == utc(2026, 1, 9, 23, 1)


# --- input shapes and errors ----------------------------------------------

def test_an_aware_datetime_is_converted_not_reinterpreted():
    aware = datetime.datetime(2026, 1, 10, 10, 5, tzinfo=datetime.timezone.utc)
    assert to_timestamptz(aware, "connection") == aware


def test_none_passes_through():
    assert to_timestamptz(None, "connection") is None
    assert to_timestamptz(None, "disconnection") is None


def test_a_pandas_timestamp_is_accepted():
    pd = pytest.importorskip("pandas")
    value = pd.Timestamp("2026-01-10 10:05")
    assert isinstance(to_timestamptz(value, "connection"), datetime.datetime)
    assert to_timestamptz(value, "connection") == utc(2026, 1, 10, 9, 5)


def test_an_unknown_event_type_is_an_error():
    with pytest.raises(ValueError):
        to_timestamptz(datetime.date(2026, 1, 10), "connnection")


def test_something_that_is_not_a_date_is_an_error():
    with pytest.raises(TypeError):
        to_timestamptz("2026-01-10", "connection")
