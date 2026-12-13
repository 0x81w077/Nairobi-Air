#!/usr/bin/env python3
"""Validate and clean the downloaded hourly Open-Meteo weather CSV."""
from __future__ import annotations

import argparse
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_INPUT = ROOT / "datapipeline/weather/openmeteo_nairobi_hourly.csv"
DEFAULT_OUTPUT = ROOT / "datapipeline/weather/openmeteo_nairobi_hourly_clean.csv"
KEY = ["site_name", "device_name", "timestamp"]
WEATHER_LIMITS = {
    "temperature_2m": (-50, 60),
    "relative_humidity_2m": (0, 100),
    "dew_point_2m": (-100, 60),
    "precipitation": (0, 1000),
    "rain": (0, 1000),
    "wind_speed_10m": (0, 300),
    "wind_direction_10m": (0, 360),
    "wind_gusts_10m": (0, 400),
    "surface_pressure": (500, 1100),
    "cloud_cover": (0, 100),
}
REQUIRED = KEY + ["latitude", "longitude", *WEATHER_LIMITS]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, default=DEFAULT_INPUT, help="Downloaded Open-Meteo CSV.")
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT, help="Cleaned output CSV.")
    args = parser.parse_args()

    frame = pd.read_csv(args.input, low_memory=False)
    missing_columns = sorted(set(REQUIRED) - set(frame.columns))
    if missing_columns:
        parser.error(f"Input is missing required columns: {', '.join(missing_columns)}")
    input_rows = len(frame)
    frame["timestamp"] = pd.to_datetime(frame["timestamp"], utc=True, errors="coerce")
    for column in ["latitude", "longitude", *WEATHER_LIMITS]:
        frame[column] = pd.to_numeric(frame[column], errors="coerce")
    for column in ["site_name", "device_name"]:
        frame[column] = frame[column].astype("string").str.strip().replace("", pd.NA)

    invalid_keys = frame[KEY].isna().any(axis=1)
    removed_invalid_keys = int(invalid_keys.sum())
    frame = frame.loc[~invalid_keys].copy()
    invalid_values = 0
    for column, (minimum, maximum) in WEATHER_LIMITS.items():
        invalid = frame[column].notna() & ~frame[column].between(minimum, maximum)
        invalid_values += int(invalid.sum())
        frame.loc[invalid, column] = pd.NA

    invalid_coords = (
        ~frame["latitude"].between(-1.6, -1.0)
        | ~frame["longitude"].between(36.5, 37.2)
    )
    invalid_coords &= frame["latitude"].notna() | frame["longitude"].notna()
    coordinate_rows = int(invalid_coords.sum())
    frame.loc[invalid_coords, ["latitude", "longitude"]] = pd.NA

    duplicate_rows = int(frame.duplicated(KEY, keep="first").sum())
    frame = frame.drop_duplicates(KEY, keep="first")
    frame = frame.sort_values(["site_name", "device_name", "timestamp"], kind="mergesort")
    frame["timestamp"] = frame["timestamp"].dt.strftime("%Y-%m-%dT%H:%M:%SZ")

    # Report any gaps instead of manufacturing interpolated weather readings.
    hourly_gaps = 0
    station_count = 0
    timed = pd.to_datetime(frame["timestamp"], utc=True)
    frame["_parsed_timestamp"] = timed
    for _station, group in frame.groupby(["site_name", "device_name"], sort=False):
        station_count += 1
        actual = group["_parsed_timestamp"].nunique()
        expected = int((group["_parsed_timestamp"].max() - group["_parsed_timestamp"].min()).total_seconds() // 3600) + 1
        hourly_gaps += max(0, expected - actual)
    frame = frame.drop(columns="_parsed_timestamp")

    args.output.parent.mkdir(parents=True, exist_ok=True)
    frame.to_csv(args.output, index=False)
    times = pd.to_datetime(frame["timestamp"], utc=True)
    print(f"Input rows: {input_rows:,}; retained rows: {len(frame):,}; stations: {station_count}")
    print(f"Removed {removed_invalid_keys:,} rows with invalid station keys/timestamps")
    print(f"Removed {duplicate_rows:,} duplicate station/device/hour rows")
    print(f"Set {invalid_values:,} out-of-range weather values and {coordinate_rows:,} invalid coordinates to missing")
    print(f"Hourly gaps across station histories: {hourly_gaps:,} (left missing; no interpolation)")
    print(f"Coverage: {times.min()} through {times.max()}")
    print(f"Saved cleaned data to {args.output}")


if __name__ == "__main__":
    main()
