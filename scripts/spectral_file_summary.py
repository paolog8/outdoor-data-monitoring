#!/usr/bin/env python3
"""Summarise EKO WISER spectral CSV files: instrument name, sensor heads, wavelength grid.

Spectral exports come in two generations whose Memo row differs: the 2018 files say
'EKO WISER', the 2025+ files say 'EKO WISER 35'. The header carries no serial or head ID
(only Memo and Sensor rows), so that is all this command can show of the identity of a
file.

    scripts/spectral_file_summary.py data/spectral_data
    scripts/spectral_file_summary.py --all /mnt/share/WSDac/2025

By default it prints one example file per instrument name, with the wavelength grid and
the active range of every sensor. --all prints every file. Files that do not match the
expected layout are reported and skipped; the exit status is 1 if any file failed to
parse, because the answer is then incomplete.
"""
import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "ingestion"))

from constants import LOCAL_TZ, SPECTRAL_FILE_RE  # noqa: E402
from spectral import (  # noqa: E402
    SpectralFileStructureError,
    describe_axis,
    parse_spectral_file,
)
from timeutil import utc_to_local  # noqa: E402


def spectral_files(paths: list) -> list:
    """Expands files and directories to the spectral CSV files they contain, sorted."""
    files = set()
    for path in paths:
        p = Path(path)
        if p.is_dir():
            files.update(
                f for f in p.rglob("*") if f.is_file() and SPECTRAL_FILE_RE.match(f.name)
            )
        elif p.is_file():
            files.add(p)
        else:
            raise SystemExit(f"not a file or directory: {p}")
    return sorted(files)


def active_range(wavelengths: list, irradiances: list) -> str:
    """First and last wavelength in nm that this sensor actually measured."""
    active = [wl for wl, v in zip(wavelengths, irradiances) if v == v]
    if not active:
        return "no data"
    return f"{active[0]:g}-{active[-1]:g} nm, {len(active)} points"


def print_summary(path: Path, data: dict, indent: str = "  ") -> None:
    wavelengths = next(iter(data.values()))["wavelengths"]
    instruments = ", ".join(sorted({info["instrument"] for info in data.values()}))

    print(f"{indent}file: {path}")
    print(f"{indent}instrument (Memo): {instruments}")
    print(f"{indent}serial/head ID: none in the header (only Memo and Sensor rows)")
    print(f"{indent}wavelength grid: {describe_axis(wavelengths)}")
    for model, info in data.items():
        first_irr = info["measurements"][0][1] if info["measurements"] else []
        print(f"{indent}  {model}: {active_range(info['wavelengths'], first_irr)}, "
              f"{len(info['measurements'])} measurements")
    timestamps = [m[0] for info in data.values() for m in info["measurements"]]
    if timestamps:
        # The parser returns UTC; the file writes its own local clock. Show both so this
        # line can be compared with the header and with the stored rows.
        first, last = min(timestamps), max(timestamps)
        local_first, local_last = utc_to_local(first), utc_to_local(last)
        print(f"{indent}timestamps: {local_first:%Y-%m-%d %H:%M:%S} .. "
              f"{local_last:%Y-%m-%d %H:%M:%S} local ({LOCAL_TZ}), "
              f"{first:%Y-%m-%d %H:%M:%S} .. {last:%Y-%m-%d %H:%M:%S} UTC")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="Show the instrument name, sensor heads and wavelength grid of "
                    "spectral CSV files."
    )
    parser.add_argument("paths", nargs="+", metavar="PATH",
                        help="a spectral CSV file or a directory to search for them")
    parser.add_argument("--all", action="store_true",
                        help="print every file instead of one example per instrument name")
    args = parser.parse_args(argv)

    files = spectral_files(args.paths)
    if not files:
        print("no spectral CSV files found", file=sys.stderr)
        return 1

    groups = {}
    failed = 0
    for path in files:
        try:
            data = parse_spectral_file(path)
        except (SpectralFileStructureError, OSError) as exc:
            print(f"skipped {path}: {exc}")
            failed += 1
            continue
        instrument = ", ".join(sorted({info["instrument"] for info in data.values()}))
        groups.setdefault(instrument, []).append((path, data))

    for instrument in sorted(groups):
        entries = groups[instrument]
        if args.all:
            print(f"{instrument} ({len(entries)} file(s))")
            shown = entries
        else:
            print(f"{instrument} (1 example of {len(entries)} file(s))")
            shown = entries[:1]
        for path, data in shown:
            print_summary(path, data)
        print()

    if failed:
        print(f"{failed} file(s) could not be parsed", file=sys.stderr)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
