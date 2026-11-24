import csv
import datetime
import logging
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path

import psycopg2.extras
from constants import SPECTRAL_FILE_RE
from ingestion_log import finish_ingestion_log, start_ingestion_log
from registry import upsert_spectral_sensor
from timeutil import local_to_utc

logger = logging.getLogger(__name__)

EXPECTED_ROW_LABELS = {
    0: "Date",
    1: "Time",
    2: "Memo",
    3: "Sensor",
    4: "Exposure Time",
    5: "Sensor Temp.",
    6: "Power(V)",
}


class SpectralFileStructureError(ValueError):
    """Raised when a spectral CSV does not match the expected EKO WISER 35 layout."""


class SpectralAxisMismatchError(ValueError):
    """Raised when a file's wavelength axis differs from the axis stored for its sensor."""


# spectral_sensor.wavelengths_nm is NUMERIC(7,2) (migration V19): PostgreSQL rounds every
# axis it stores to two decimals. The comparison has to use the same precision, otherwise
# a file with a finer axis would be rejected on every run although its axis was stored.
AXIS_STEP = Decimal("0.01")


def _stored_axis_value(wavelength) -> Decimal:
    """Rounds one wavelength to the precision the database keeps it with."""
    return Decimal(repr(float(wavelength))).quantize(AXIS_STEP, rounding=ROUND_HALF_UP)


def describe_axis(wavelengths: list) -> str:
    """Short human-readable description of a wavelength axis, for log messages."""
    if not wavelengths:
        return "no wavelengths"
    values = [float(w) for w in wavelengths]
    return f"{values[0]:g}-{values[-1]:g} nm, {len(values)} points"


def describe_axis_difference(stored: list, parsed: list) -> str:
    """
    Names the first wavelength at which two axes of equal length differ, so the log line
    of a mismatch says more than "both are 300-1800 nm, 1501 points".
    """
    for point, (stored_wl, parsed_wl) in enumerate(zip(stored, parsed), start=1):
        if _stored_axis_value(stored_wl) != _stored_axis_value(parsed_wl):
            return (
                f"first difference at point {point} of {len(stored)}: "
                f"stored {float(stored_wl):g} vs file {float(parsed_wl):g} nm"
            )
    return "no difference"


def axis_matches(stored: list, parsed: list) -> bool:
    """
    True when two wavelength axes have the same length and every point is equal once
    rounded to the two decimals `NUMERIC(7,2)` stores. Non-numeric values count as a
    mismatch instead of raising.
    """
    if stored is None or len(stored) != len(parsed):
        return False
    try:
        return all(
            _stored_axis_value(a) == _stored_axis_value(b)
            for a, b in zip(stored, parsed)
        )
    except (InvalidOperation, TypeError, ValueError):
        return False


def verify_wavelength_axis(conn, sensor_id: int, model: str, wavelengths: list) -> None:
    """
    Compares the parsed wavelength axis with the one stored for the sensor head.

    The axis is a property of the head and is written only on first ingestion, so a file
    with a different axis (other range, other resolution) must not be stored against the
    old one: its irradiance array would silently be misaligned. Raises
    SpectralAxisMismatchError in that case.
    """
    with conn.cursor() as cur:
        cur.execute(
            "SELECT wavelengths_nm FROM spectral_sensor WHERE id = %s", (sensor_id,)
        )
        row = cur.fetchone()
    stored = row[0] if row else None
    if stored is not None and not axis_matches(stored, wavelengths):
        message = (
            f"{model}: stored axis {describe_axis(stored)} differs from the file's "
            f"{describe_axis(wavelengths)}"
        )
        if len(stored) == len(wavelengths):
            message += f" ({describe_axis_difference(stored, wavelengths)})"
        raise SpectralAxisMismatchError(message)


def _strip_trailing_empty_column(reader: list) -> list:
    """
    EKO WISER 35 exports terminate every row with a trailing comma, producing
    an extra empty field beyond the documented columns. Drop it uniformly so
    column counts line up with the layout in `parse_spectral_file`.
    """
    if reader and all(not row or row[-1] == "" for row in reader):
        return [row[:-1] for row in reader]
    return reader


def data_start_index(reader: list) -> int:
    """
    Returns the row index of the first wavelength data row.

    Older exports (e.g. 2018) carry a 'Wavelength(nm)' label row at index 7; the
    2025+ exports omit it and start the data there. The row is recognised by its
    first cell not being a number.
    """
    try:
        float(reader[7][0])
    except (ValueError, IndexError):
        return 8
    return 7


def validate_spectral_structure(reader: list) -> None:
    """
    Checks that `reader` (rows from an EKO WISER 35 CSV) matches the fixed
    layout documented in `parse_spectral_file`. Raises SpectralFileStructureError
    with a description of the mismatch if it does not.

    The optional 'Wavelength(nm)' label row is validated when it is present.
    """
    data_start = data_start_index(reader)
    if len(reader) < data_start + 1:
        raise SpectralFileStructureError(
            f"expected at least {data_start + 1} header+data rows, got {len(reader)}"
        )

    for row_idx, expected_label in EXPECTED_ROW_LABELS.items():
        row = reader[row_idx]
        actual = row[0].strip() if row else ""
        if expected_label.lower() not in actual.lower():
            raise SpectralFileStructureError(
                f"row {row_idx} label is '{actual}', expected something containing '{expected_label}'"
            )

    if data_start == 8:
        header_row = reader[7]
        first_label = header_row[0].strip() if header_row else ""
        if first_label != "Wavelength(nm)":
            raise SpectralFileStructureError(
                f"row 7 col 0 is '{first_label}', expected 'Wavelength(nm)'"
            )
        if len(header_row) < 2 or any(
            "irradiance" not in cell.lower() for cell in header_row[1:]
        ):
            raise SpectralFileStructureError(
                "row 7 data columns are not all 'Irradiance(W/m2/um)'"
            )

    n_cols = len(reader[3])
    if n_cols < 2:
        raise SpectralFileStructureError(f"row 3 (Sensor) has only {n_cols} column(s)")
    for row_idx in range(data_start):
        if len(reader[row_idx]) != n_cols:
            raise SpectralFileStructureError(
                f"row {row_idx} has {len(reader[row_idx])} columns, expected {n_cols} (matching row 3)"
            )


def parse_spectral_file(file_path: Path) -> dict:
    """
    Parses an EKO WISER 35 wide-format CSV (7-row header, optional column-label
    row, then wavelength data).

    CSV layout:
      Row 0: Date          — first data cell holds the date ('2026/02/01'); repeated at odd cols
      Row 1: Time          — time per column (naive local time, Europe/Berlin); only
                             populated at odd columns, empty at even
      Row 2: Memo          — instrument name ('EKO WISER', 'EKO WISER 35')
      Row 3: Sensor        — model name per column ('MS-711', 'MS-712' or 'Merge'), all filled
      Row 4: Exposure Time — integer ms per column
      Row 5: Sensor Temp.  — float °C per column
      Row 6: Power(V)      — float V per column
      Row 7: Column labels — 'Wavelength(nm)', 'Irradiance(W/m2/um)' x N; only in older
                             exports, the 2025+ exports start the data here
      Row 7/8+: Data       — wavelength in col 0; irradiance values in cols 1-N (empty = inactive)

    Dates and times are naive local time and are converted with `local_to_utc()`, like in
    every other parser.

    Returns a dict keyed by sensor model:
        {
            model: {
                "instrument": str,
                "wavelengths": list[float],
                "measurements": list of (datetime, list[float], int|None, float|None, float|None)
            }
        }

    Raises:
        SpectralFileStructureError: if the file does not match the layout above.
            Callers must not treat a partial/best-effort parse as valid in this case.
    """
    with open(file_path, newline="") as fh:
        reader = list(csv.reader(fh))

    reader = _strip_trailing_empty_column(reader)

    validate_spectral_structure(reader)
    data_start = data_start_index(reader)

    sensor_row = reader[3]
    exposure_row = reader[4]
    temp_row = reader[5]
    power_row = reader[6]

    n_data_cols = len(sensor_row) - 1

    # Date and time only appear at odd column positions; fill forward to cover even columns.
    def fill_forward(values):
        result, last = [], None
        for v in values:
            if v.strip():
                last = v.strip()
            result.append(last)
        return result

    dates = fill_forward(reader[0][1:])
    times_ff = fill_forward(reader[1][1:])
    memos = fill_forward(reader[2][1:])
    models = [v.strip() for v in sensor_row[1:]]
    exposures = [v.strip() for v in exposure_row[1:]]
    temps = [v.strip() for v in temp_row[1:]]
    powers = [v.strip() for v in power_row[1:]]

    def _safe_float(s):
        try:
            return float(s) if s else None
        except ValueError:
            return None

    def _safe_int(s):
        try:
            return int(float(s)) if s else None
        except ValueError:
            return None

    col_ctx = []
    for i in range(n_data_cols):
        try:
            date_obj = datetime.datetime.strptime(dates[i], "%Y/%m/%d").date()
            time_obj = datetime.time.fromisoformat(times_ff[i])
            ts = local_to_utc(datetime.datetime.combine(date_obj, time_obj))
        except (ValueError, IndexError, TypeError):
            col_ctx.append(None)
            continue

        col_ctx.append(
            {
                "ts": ts,
                "model": models[i] if i < len(models) else None,
                "instr": memos[i] if i < len(memos) else "EKO WISER 35",
                "exp_ms": _safe_int(exposures[i] if i < len(exposures) else ""),
                "temp_c": _safe_float(temps[i] if i < len(temps) else ""),
                "power_v": _safe_float(powers[i] if i < len(powers) else ""),
            }
        )

    # Build the full wavelength axis from col 0. Inactive wavelengths get NaN so every
    # measurement row stays aligned with wavelengths_nm regardless of sensor type.
    all_wavelengths = []
    for data_row in reader[data_start:]:
        if not data_row or not data_row[0].strip():
            continue
        try:
            all_wavelengths.append(float(data_row[0]))
        except ValueError:
            pass

    wl_index = {wl: idx for idx, wl in enumerate(all_wavelengths)}
    col_irr = [[float("nan")] * len(all_wavelengths) for _ in range(n_data_cols)]

    for data_row in reader[data_start:]:
        if not data_row or not data_row[0].strip():
            continue
        try:
            wl = float(data_row[0])
        except ValueError:
            continue
        idx = wl_index[wl]
        for i in range(n_data_cols):
            cell_idx = i + 1
            if cell_idx >= len(data_row):
                break
            cell = data_row[cell_idx].strip()
            if cell:
                try:
                    col_irr[i][idx] = float(cell)
                except ValueError:
                    pass

    result = {}
    for i, ctx in enumerate(col_ctx):
        if ctx is None or not ctx["model"]:
            continue
        model = ctx["model"]
        instr = ctx["instr"] or "EKO WISER 35"
        irradiances = col_irr[i]
        if all(v != v for v in irradiances):  # all NaN → truly empty column
            continue

        if model not in result:
            result[model] = {
                "instrument": instr,
                "wavelengths": all_wavelengths,
                "measurements": [],
            }

        result[model]["measurements"].append(
            (ctx["ts"], irradiances, ctx["exp_ms"], ctx["temp_c"], ctx["power_v"])
        )

    return result


def ingest_spectral_measurements(
    cur, sensor_id: int, rows: list, batch_size: int, dry_run: bool
) -> int:
    """
    Batch-inserts spectral measurement rows. One row per (sensor, timestamp).
    rows: list of (datetime, irradiances, exposure_ms, temp_c, power_v)
    Returns count of rows actually written.
    """
    inserted = 0
    for i in range(0, len(rows), batch_size):
        batch = rows[i : i + batch_size]
        batch_data = [
            (ts, sensor_id, irr_list, exp_ms, temp_c, power_v)
            for ts, irr_list, exp_ms, temp_c, power_v in batch
        ]
        if dry_run:
            logger.info(
                "[DRY RUN] Would insert %d spectral rows for sensor %s",
                len(batch_data),
                sensor_id,
            )
            continue
        psycopg2.extras.execute_values(
            cur,
            """
            INSERT INTO spectral_measurement
                (timestamp, spectral_sensor_id, irradiance_w_m2_um,
                 exposure_time_ms, sensor_temp_c, power_v)
            VALUES %s
            ON CONFLICT (spectral_sensor_id, timestamp) DO NOTHING
            """,
            batch_data,
            page_size=len(batch_data),
        )
        inserted += cur.rowcount
    return inserted


def ingest_spectral_file(
    conn, csv_path: Path, log_key: str, batch_size: int, dry_run: bool
):
    """Wraps spectral file parsing and insertion with ingestion_log lifecycle management."""
    log_id = start_ingestion_log(conn, log_key, dry_run)

    try:
        sensor_data = parse_spectral_file(csv_path)
        if not sensor_data:
            logger.info("No valid data in %s", csv_path.name)
            finish_ingestion_log(conn, log_id, "completed", rows_inserted=0)
            return

        # Register every head and check every axis before a single measurement row is
        # written, so a file whose axis does not match leaves no partial data behind
        # (only the head registration, which carries no measurements).
        sensors = []
        for model, info in sensor_data.items():
            sensor_id = upsert_spectral_sensor(
                conn, model, info["instrument"], info["wavelengths"]
            )
            verify_wavelength_axis(conn, sensor_id, model, info["wavelengths"])
            sensors.append((model, info, sensor_id))

        total_inserted = 0
        for model, info, sensor_id in sensors:
            with conn.cursor() as cur:
                n = ingest_spectral_measurements(
                    cur, sensor_id, info["measurements"], batch_size, dry_run
                )
            conn.commit()
            total_inserted += n
            if dry_run:
                logger.info(
                    "[DRY RUN] Parsed %d spectral rows from %s (model=%s), nothing written",
                    len(info["measurements"]),
                    csv_path.name,
                    model,
                )
            else:
                logger.info(
                    "Committed %d new spectral rows from %s (model=%s, parsed=%d)",
                    n,
                    csv_path.name,
                    model,
                    len(info["measurements"]),
                )

        finish_ingestion_log(conn, log_id, "completed", rows_inserted=total_inserted)
        if dry_run:
            logger.info("[DRY RUN] Spectral file %s stays pending, nothing written", log_key)
        else:
            logger.info(
                "Spectral file %s completed: %d new rows inserted", log_key, total_inserted
            )

    except SpectralFileStructureError as exc:
        conn.rollback()
        error_msg = f"structure mismatch: {exc}"
        logger.error(
            "Spectral file %s does not match expected layout — skipping: %s",
            csv_path.name,
            exc,
        )
        finish_ingestion_log(conn, log_id, "failed", error_message=error_msg)

    except SpectralAxisMismatchError as exc:
        conn.rollback()
        error_msg = f"wavelength axis mismatch: {exc}"
        logger.error(
            "Spectral file %s does not match the stored wavelength axis — skipping: %s",
            csv_path.name,
            exc,
        )
        finish_ingestion_log(conn, log_id, "failed", error_message=error_msg)

    except Exception as exc:
        conn.rollback()
        error_msg = str(exc)
        finish_ingestion_log(conn, log_id, "failed", error_message=error_msg)
        logger.error("Spectral file %s failed: %s", log_key, error_msg)


def discover_pending_spectral_files(conn, spectral_root: Path) -> list:
    """Returns CSV paths under spectral_root not yet marked completed in ingestion_log."""
    all_files = sorted(
        f for f in spectral_root.rglob("*.CSV") if SPECTRAL_FILE_RE.match(f.name)
    )
    with conn.cursor() as cur:
        cur.execute("SELECT folder_name FROM ingestion_log WHERE status = 'completed'")
        completed_keys = {row[0] for row in cur.fetchall()}

    return [
        f
        for f in all_files
        if f"spectral:{f.relative_to(spectral_root)}" not in completed_keys
    ]
