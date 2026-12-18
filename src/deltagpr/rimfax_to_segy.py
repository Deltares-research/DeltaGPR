"""Download NASA PDS RIMFAX calibrated soundings and export SEG-Y Rev 2."""

from __future__ import annotations

import argparse
import csv
import io
import logging
import math
import re
import shutil
import struct
from collections import Counter
from contextlib import ExitStack
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import BinaryIO, Iterable
from urllib.request import urlopen

import numpy as np

ARCHIVE = "https://pds-geosciences.wustl.edu/m2020/urn-nasa-pds-mars2020_rimfax/"
CATALOG = ARCHIVE + "document/rimfax_calibrated_data_catalog.csv"
MODES = {26: "shallow", 78: "surface", 214: "deep"}
LOGGER = logging.getLogger(__name__)
Layout = tuple[int, int, Decimal]


def _write_file_header(file: BinaryIO, cdr_name: str, sol: int, layout: Layout) -> None:
    config, count, dt_ns = layout
    lines = [
        "MARS 2020 PERSEVERANCE / RIMFAX PDS CALIBRATED TIME-DOMAIN DATA",
        f"PRODUCT {cdr_name} / SOL {sol:05d} / {MODES[config]} (CONFIG {config})",
        f"SAMPLE INTERVAL {dt_ns} NS; FIRST SAMPLE AT 0 NS (CDR TIME ZERO)",
        "REV 2 EXTENDED BINARY SAMPLE INTERVAL: BYTES 3273-3280, MICROSECONDS",
        "LEGACY INTEGER INTERVAL FIELDS LEFT ZERO; IEEE FLOAT32 SAMPLES",
        "SOURCE/GROUP X,Y: MARS EAST LONGITUDE, PLANETOCENTRIC LATITUDE",
        "COORDINATES IN ARCSECONDS AFTER SCALAR; LONGITUDE WRAPPED TO +/-180",
        "SOURCE/GROUP ELEVATION: CDR ANT_ELEV (GEODETIC METRES AFTER SCALAR)",
        "ZERO COORDINATE UNIT/SCALAR OR ZERO ELEVATION SCALAR MEANS UNAVAILABLE",
        "FIELD RECORD IS SOL; TRACE WITHIN FIELD IS CDR SOUNDING_NUMBER_SOL",
        "TRACE TIMESTAMPS ARE CDR UTC, WHOLE SECONDS; NO INTERPOLATED POSITIONS",
    ]
    text = [f"C{i:02d} {line:<76}" for i, line in enumerate(lines, start=1)]
    text.extend(f"C{i:02d}".ljust(80) for i in range(len(text) + 1, 40))
    text.append("C40 END TEXTUAL HEADER".ljust(80))
    binary = bytearray(400)
    struct.pack_into(">HHH", binary, 20, count, count, 5)  # Samples, IEEE float
    struct.pack_into(">H", binary, 54, 1)  # Metres
    struct.pack_into(">dd", binary, 72, float(dt_ns / 1000), float(dt_ns / 1000))
    struct.pack_into(">I", binary, 96, 0x01020304)
    struct.pack_into(">BBH", binary, 300, 2, 0, 1)  # Rev 2.0, fixed-length traces
    struct.pack_into(">H", binary, 310, 4)  # UTC
    struct.pack_into(">Q", binary, 320, 3600)  # First trace byte offset
    file.write("".join(text).encode("ascii"))
    file.write(binary)


def _optional_float(value: str) -> float:
    return float(value) if value.strip() else math.nan


def _trace_header(
    row: list[str], columns: dict[str, int], seq: int, sol: int, count: int
) -> bytes:
    header = bytearray(240)
    sounding = int(row[columns["sounding_number_sol"]])
    struct.pack_into(">4i", header, 0, seq, seq, sol, sounding)
    struct.pack_into(">h", header, 28, 1)  # Live trace
    struct.pack_into(">H", header, 114, count)
    lon = _optional_float(row[columns["ant_lon"]])
    lat = _optional_float(row[columns["ant_lat"]])
    if -180 <= lon <= 360 and -90 <= lat <= 90:
        lon = (lon + 180) % 360 - 180
        x, y = round(lon * 3_600_000), round(lat * 3_600_000)
        struct.pack_into(">h4ih", header, 70, -1000, x, y, x, y, 2)  # Arcseconds
    elev = _optional_float(row[columns["ant_elev"]])
    if abs(elev) < 2_147_483:
        value = round(elev * 1000)
        struct.pack_into(">ii", header, 40, value, value)
        struct.pack_into(">h", header, 68, -1000)
    utc = row[columns["utc"]]
    if utc:
        date = datetime.fromisoformat(utc)
        struct.pack_into(
            ">6h",
            header,
            156,
            date.year,
            date.timetuple().tm_yday,
            date.hour,
            date.minute,
            date.second,
            4,
        )
    return header


def _selected_configs(modes: Iterable[str]) -> dict[int, str]:
    if isinstance(modes, str):
        modes = [modes]
    wanted = {mode.lower() for mode in modes}
    if unknown := wanted - set(MODES.values()):
        raise ValueError(
            f"Unknown RIMFAX mode(s): {', '.join(sorted(unknown))}; "
            f"choose from {', '.join(MODES.values())}"
        )
    if not wanted:
        raise ValueError("Select at least one RIMFAX mode")
    return {config: name for config, name in MODES.items() if name in wanted}


def convert_cdr(
    cdr: Path, output_dir: Path, modes: Iterable[str] = tuple(MODES.values())
) -> list[Path]:
    """Write one SEG-Y per requested mode and distinct sampling layout."""
    selected = _selected_configs(modes)
    match = re.fullmatch(r"rimfax_calibrated_(\d{5})\.csv", cdr.name)
    if match is None:
        raise ValueError(f"Expected a PDS RIMFAX CDR filename, got {cdr.name!r}")
    sol = int(match[1])
    output_dir.mkdir(parents=True, exist_ok=True)
    outputs: list[Path] = []
    ignored: Counter[int] = Counter()
    with TemporaryDirectory(dir=output_dir) as tmp:
        with cdr.open(encoding="utf-8-sig", newline="") as source, ExitStack() as stack:
            reader = csv.reader(source, strict=True)
            fields = next(reader, [])
            columns = {name: index for index, name in enumerate(fields)}
            required = {
                "record_type",
                "config_id",
                "n_samples_time",
                "sample_time_increment",
                "sol",
                "sounding_number_sol",
                "ant_lon",
                "ant_lat",
                "ant_elev",
                "utc",
                "s0001",
            }
            if missing := required - columns.keys():
                raise ValueError(
                    f"{cdr.name}: missing columns: {', '.join(sorted(missing))}"
                )
            start = columns["s0001"]
            if fields[start:] != [
                f"s{i:04d}" for i in range(1, len(fields) - start + 1)
            ]:
                raise ValueError(f"{cdr.name}: invalid time-domain sample columns")
            files: dict[Layout, BinaryIO] = {}
            counts: Counter[Layout] = Counter()
            for row in reader:
                try:
                    if len(row) != len(fields):
                        raise ValueError("unexpected number of columns")
                    if int(row[columns["record_type"]]) != 0:
                        continue
                    config = int(row[columns["config_id"]])
                    if config not in selected:
                        ignored[config] += 1
                        continue
                    if int(row[columns["sol"]]) != sol:
                        raise ValueError("sounding sol does not match the CDR filename")
                    count = int(row[columns["n_samples_time"]])
                    dt_ns = Decimal(row[columns["sample_time_increment"]])
                    if not 0 < count <= min(65535, len(fields) - start):
                        raise ValueError(f"invalid sample count: {count}")
                    if not dt_ns.is_finite() or dt_ns <= 0:
                        raise ValueError(f"invalid sample interval: {dt_ns}")
                    samples = np.asarray(row[start : start + count], dtype=">f4")
                    if not np.isfinite(samples).all():
                        raise ValueError("nonfinite calibrated sample")
                    layout = (config, count, dt_ns)
                    if layout not in files:
                        dt = format(dt_ns.normalize(), "f")
                        name = (
                            f"rimfax_{sol:05d}_{MODES[config]}_{count}samp_{dt}ns.sgy"
                        )
                        outputs.append(output_dir / name)
                        file = stack.enter_context((Path(tmp) / name).open("wb"))
                        _write_file_header(file, cdr.name, sol, layout)
                        files[layout] = file
                    counts[layout] += 1
                    files[layout].write(
                        _trace_header(row, columns, counts[layout], sol, count)
                    )
                    files[layout].write(samples.tobytes())
                except (ArithmeticError, ValueError, struct.error) as exc:
                    raise ValueError(f"{cdr.name}:{reader.line_num}: {exc}") from exc
            for layout, file in files.items():
                file.seek(3512)
                file.write(struct.pack(">Q", counts[layout]))
        for path in outputs:
            (Path(tmp) / path.name).replace(path)
    if ignored:
        LOGGER.info(
            "%s: excluded active soundings by other config ID: %s",
            cdr.name,
            dict(sorted(ignored.items())),
        )
    if not outputs:
        LOGGER.warning(
            "%s: no active soundings for configs %s", cdr.name, tuple(selected)
        )
    return sorted(outputs)


def _catalog_urls(sols: list[int]) -> list[tuple[str, str]]:
    with urlopen(CATALOG, timeout=60) as response:
        catalog = csv.DictReader(io.TextIOWrapper(response, encoding="utf-8-sig"))
        products = {int(row["sol"]): row for row in catalog}
    urls = []
    for sol in dict.fromkeys(sols):
        if sol not in products:
            raise ValueError(
                f"No RIMFAX CDR is listed in the PDS catalog for sol {sol}"
            )
        row = products[sol]
        name = f"rimfax_calibrated_{sol:05d}.csv"
        year = row["year_min"]
        if row["cdr_filename"] != name or not re.fullmatch(r"\d{4}", year):
            raise ValueError(f"Unexpected PDS catalog entry for sol {sol}")
        urls.append((name, ARCHIVE + f"data_calibrated/{year}/{name}"))
    return urls


def _download(url: str, destination: Path) -> None:
    if destination.exists():
        LOGGER.info("Using cached %s", destination)
        return
    LOGGER.info("Downloading %s", url)
    with TemporaryDirectory(dir=destination.parent) as tmp:
        staged = Path(tmp) / destination.name
        with urlopen(url, timeout=60) as response, staged.open("wb") as file:
            shutil.copyfileobj(response, file, length=1024 * 1024)
            expected = response.headers.get("Content-Length")
            if expected is not None and file.tell() != int(expected):
                raise OSError(f"Incomplete download of {url}")
        staged.replace(destination)


def rimfax_to_segy(
    sols: int | Iterable[int],
    output_dir: str | Path,
    modes: Iterable[str] = tuple(MODES.values()),
) -> list[Path]:
    """Download RIMFAX calibrated data for the given sols and write SEG-Y files.

    Downloads are cached in ``output_dir/cdr``. ``modes`` selects any of
    ``"shallow"``, ``"surface"`` and ``"deep"``. Returns the written SEG-Y paths.
    """
    if isinstance(sols, int):
        sols = [sols]
    _selected_configs(modes)
    output_dir = Path(output_dir)
    products = _catalog_urls(list(sols))
    cache = output_dir / "cdr"
    cache.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []
    for name, url in products:
        cdr = cache / name
        _download(url, cdr)
        for output in convert_cdr(cdr, output_dir, modes):
            LOGGER.info("Wrote %s", output)
            written.append(output)
    return written


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "sol", nargs="+", type=int, help="One or more Mars mission sols"
    )
    parser.add_argument(
        "--output-dir", type=Path, default=Path("rimfax"), help="Default: rimfax"
    )
    parser.add_argument(
        "--modes",
        nargs="+",
        choices=tuple(MODES.values()),
        default=tuple(MODES.values()),
        help="Sounding modes to export (default: all)",
    )
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    try:
        rimfax_to_segy(args.sol, args.output_dir, args.modes)
    except (OSError, ValueError, csv.Error) as exc:
        parser.exit(1, f"RIMFAX export failed: {exc}\n")


if __name__ == "__main__":
    main()
