"""How a date (and optional time) entered in the dashboard becomes a stored
event timestamp.

Measurements are ingested with the local wall clock converted to UTC
(``ingestion/timeutil.py``, ``LOCAL_TZ = Europe/Berlin``), so the events that
delimit them are read the same way: a naive value entered here is local time and
is stored as UTC.

A value with no time of day - a plain date, or one entered at exactly midnight -
means the start of that local day, and the start is not the same for both kinds
of event: a disconnection is written at 00:00 and a connection at 00:01.

That one minute is what makes a handover expressible. Dated only by day, the old
cell's disconnection and the new cell's connection fall on the same date, and
whichever way the day boundary is drawn the pair either collides or orders
wrongly: with a connection at the start of the day and a disconnection at the
end of it, the slot reads 'connection, connection, disconnection' and the
coherence trigger rejects the new cell. Putting the disconnection first makes a
same-date handover order as old cell out, new cell in, which is what physically
happened.

The cost is the old cell's last day: its interval ends at 00:00 of the day it was
disconnected on, so that day's measurements are not attributed to it. Add a time
to the disconnection (and to the connection) to keep the day.

Midnight therefore never reaches the database for a connection: it is moved to
00:01. Nothing connects at exactly midnight, and leaving an explicit midnight
alone would put a handover back into a tie decided by insertion ids.
"""

from datetime import date, datetime, time, timezone
from zoneinfo import ZoneInfo

LOCAL_TZ = ZoneInfo("Europe/Berlin")

# Minute of the local day used when the value carries no time of day. A
# disconnection comes first, so a same-date handover keeps its order.
DEFAULT_MINUTE = {
    "connection": 1,
    "association": 1,
    "disconnection": 0,
    "dissociation": 0,
}


def to_timestamptz(value, event_type):
    """Converts a date or datetime entered in the dashboard to an aware UTC
    datetime.

    `value` may be a `datetime.date`, a naive `datetime.datetime` (local wall
    clock), an aware one (already unambiguous, converted as it is), or any pandas
    value with `to_pydatetime` - the data editor hands back Timestamps. `None`
    passes through. Raises ValueError for an unknown `event_type`, so that a typo
    cannot silently pick a default.
    """
    if event_type not in DEFAULT_MINUTE:
        raise ValueError(f"unknown event type: {event_type!r}")
    if value is None:
        return None

    if hasattr(value, "to_pydatetime"):  # pandas Timestamp
        value = value.to_pydatetime()
    if isinstance(value, datetime):
        moment = value
    elif isinstance(value, date):
        moment = datetime(value.year, value.month, value.day)
    else:
        raise TypeError(f"expected a date or datetime, got {type(value).__name__}")

    if moment.tzinfo is not None:
        return moment.astimezone(timezone.utc)

    if moment.time() == time(0, 0):
        moment = moment.replace(minute=DEFAULT_MINUTE[event_type])
    return moment.replace(tzinfo=LOCAL_TZ).astimezone(timezone.utc)
