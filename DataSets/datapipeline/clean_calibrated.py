#!/usr/bin/env python3
"""Clean and combine calibrated PM exports into one CSV per pollutant."""
from __future__ import annotations

import argparse
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
SCHEMA = [
    "network",
    "pm2_5_calibrated_value",  # PM10 output substitutes pm10_calibrated_value
    "pm2_5",                   # PM10 output substitutes pm10
    "humidity",
    "latitude",
    "longitude",
    "temperature",
    "datetime",
    "site_name",
    "device_name",
    "frequency",
]
COORD_BOUNDS = {"latitude": (-1.6, -1.0), "longitude": (36.5, 37.2)}


def clean_parameter(folder: Path, parameter: str, output: Path) -> None:
    calibrated_col = f"{parameter}_calibrated_value"
    raw_col = parameter
    files = sorted(folder.glob("*.csv"))
    if not files:
        raise FileNotFoundError(f"No CSV files found in {folder}")

    frames = []
    for path in files:
        frame = pd.read_csv(path, low_memory=False)
        expected = [
            "network", calibrated_col, raw_col, "humidity", "latitude", "longitude",
            "temperature", "datetime", "site_name", "device_name", "frequency",
        ]
        missing = sorted(set(expected) - set(frame.columns))
        if missing:
            raise ValueError(f"{path} is missing expected columns: {', '.join(missing)}")
        frames.append(frame[expected].assign(_source_file=path.name))

    combined = pd.concat(frames, ignore_index=True)
    input_rows = len(combined)
    combined["datetime"] = pd.to_datetime(combined["datetime"], utc=True, errors="coerce")
    for column in [calibrated_col, raw_col, "humidity", "latitude", "longitude", "temperature"]:
        combined[column] = pd.to_numeric(combined[column], errors="coerce")
    # Calibration can produce small negative roundoff: retain it as a tiny
    # positive concentration, while materially negative values (< -1 µg/m³)
    # are invalid and removed below. Never turn a negative into a valid zero.
    tiny_negative = combined[calibrated_col].between(-1.0, 0, inclusive="left")
    combined.loc[tiny_negative, calibrated_col] = 0.1
    for column in ["network", "site_name", "device_name", "frequency"]:
        combined[column] = combined[column].astype("string").str.strip().replace("", pd.NA)

    bad_time = combined["datetime"].isna()
    missing_site = combined["site_name"].isna()
    value = combined[calibrated_col]
    invalid_value = value.isna() | (value < 0)
    remove = bad_time | missing_site | invalid_value
    removed_invalid = int(remove.sum())
    combined = combined.loc[~remove].copy()

    # Zero placeholders and GPS outliers are common in these exports. Preserve
    # the PM observation, but mark its location as unavailable for spatial use.
    lat_ok = combined["latitude"].between(*COORD_BOUNDS["latitude"])
    lon_ok = combined["longitude"].between(*COORD_BOUNDS["longitude"])
    valid_coords = lat_ok & lon_ok
    bad_coords = int((~valid_coords).sum())
    combined.loc[~valid_coords, ["latitude", "longitude"]] = pd.NA
    combined.loc[~combined["humidity"].between(0, 100), "humidity"] = pd.NA

    # Stable tie-breaking: prefer valid coordinates and populated sensor
    # metadata, then the lexically first source file. Values are not averaged.
    combined["_valid_coords"] = valid_coords.astype("int8")
    combined["_metadata_count"] = combined[["humidity", "temperature", "latitude", "longitude"]].notna().sum(axis=1)
    key = ["datetime", "site_name", "device_name"]
    combined = combined.sort_values(
        key + ["_valid_coords", "_metadata_count", "_source_file"],
        ascending=[True, True, True, False, False, True],
        kind="mergesort",
    )
    duplicate_rows = int(combined.duplicated(key, keep="first").sum())
    combined = combined.drop_duplicates(key, keep="first")
    combined["datetime"] = combined["datetime"].dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    output_columns = SCHEMA if parameter == "pm2_5" else [column.replace("pm2_5", "pm10") for column in SCHEMA]
    result = combined[output_columns]

    output.parent.mkdir(parents=True, exist_ok=True)
    result.to_csv(output, index=False)
    print(f"{parameter}: {len(files)} files, {input_rows:,} input rows")
    print(f"  Removed {removed_invalid:,} rows with invalid time/site or missing/negative calibrated value")
    print(f"  Removed {duplicate_rows:,} duplicate station/device/timestamp rows")
    print(f"  Set coordinates missing on {bad_coords:,} retained rows outside Nairobi coordinate bounds")
    print(f"  Wrote {len(result):,} rows to {output}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT, help="Dataset root containing calibrated/.")
    parser.add_argument(
        "--output-dir", type=Path, default=ROOT / "calibrated/clean",
        help="Directory for the two cleaned CSV outputs.",
    )
    args = parser.parse_args()
    clean_parameter(
        args.root / "calibrated/pm_2.5", "pm2_5",
        args.output_dir / "pm2_5_calibrated_clean.csv",
    )
    clean_parameter(
        args.root / "calibrated/pm_10", "pm10",
        args.output_dir / "pm10_calibrated_clean.csv",
    )


if __name__ == "__main__":
    main()
