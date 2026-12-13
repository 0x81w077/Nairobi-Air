#!/usr/bin/env python3
"""Download hourly historical weather for stations in calibrated AirQo CSVs.

Uses Open-Meteo's Historical Weather API (ERA5 reanalysis) and writes one
hourly CSV with station/device labels that can be joined to the AQI pipeline
on ``site_name``, ``device_name`` and UTC ``timestamp``.
"""
from __future__ import annotations

import argparse
import csv
import json
import time
from collections import defaultdict
from datetime import date, timedelta
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
API_URL = "https://archive-api.open-meteo.com/v1/archive"
HOURLY_FIELDS = [
    "temperature_2m",
    "relative_humidity_2m",
    "dew_point_2m",
    "precipitation",
    "rain",
    "wind_speed_10m",
    "wind_direction_10m",
    "wind_gusts_10m",
    "surface_pressure",
    "cloud_cover",
]


class HourlyRequestLimit(Exception):
    """Open-Meteo's per-hour request quota has been reached."""


def station_catalog(root: Path) -> tuple[dict, date, date]:
    """Return calibrated station coordinates and the observed date range."""
    records: dict[tuple[str, str], list[tuple[float, float]]] = defaultdict(list)
    first: date | None = None
    last: date | None = None
    folders = [root / "calibrated/pm_2.5", root / "calibrated/pm_10"]
    for folder in folders:
        for path in sorted(folder.glob("*.csv")):
            frame = pd.read_csv(
                path,
                usecols=lambda col: col in {
                    "datetime", "site_name", "device_name", "latitude", "longitude"
                },
                low_memory=False,
            )
            if not {"datetime", "site_name", "device_name", "latitude", "longitude"}.issubset(frame.columns):
                continue
            timestamps = pd.to_datetime(frame["datetime"], utc=True, errors="coerce").dropna()
            if not timestamps.empty:
                start, end = timestamps.min().date(), timestamps.max().date()
                first = min(first, start) if first else start
                last = max(last, end) if last else end
            frame["latitude"] = pd.to_numeric(frame["latitude"], errors="coerce")
            frame["longitude"] = pd.to_numeric(frame["longitude"], errors="coerce")
            for (site, device), group in frame.groupby(["site_name", "device_name"], dropna=True):
                coords = group[["latitude", "longitude"]].dropna().drop_duplicates()
                # Filter zero placeholders and coordinates outside metropolitan Nairobi.
                coords = coords[
                    coords.latitude.between(-1.6, -1.0)
                    & coords.longitude.between(36.5, 37.2)
                ]
                records[(str(site).strip(), str(device).strip())].extend(
                    (float(lat), float(lon)) for lat, lon in coords.itertuples(index=False, name=None)
                )
    if not first or not last:
        raise ValueError(f"No valid calibrated CSV timestamps found under {root / 'calibrated'}")
    stations = {}
    for key, coords in sorted(records.items()):
        if coords:
            # Median is robust to occasional GPS outliers and sensor drift.
            stations[key] = (
                float(pd.Series([c[0] for c in coords]).median()),
                float(pd.Series([c[1] for c in coords]).median()),
            )
    if not stations:
        raise ValueError("No calibrated station has a valid Nairobi coordinate")
    return stations, first, last


def fetch_weather(latitude: float, longitude: float, start: date, end: date) -> dict:
    params = {
        "latitude": f"{latitude:.6f}",
        "longitude": f"{longitude:.6f}",
        "start_date": start.isoformat(),
        "end_date": end.isoformat(),
        "hourly": ",".join(HOURLY_FIELDS),
        "timezone": "GMT",
        "timeformat": "iso8601",
        "temperature_unit": "celsius",
        "wind_speed_unit": "kmh",
        "precipitation_unit": "mm",
    }
    url = f"{API_URL}?{urlencode(params)}"
    request = Request(url, headers={"User-Agent": "nairobi-aqi-weather/1.0", "Accept": "application/json"})
    last_error: Exception | None = None
    for attempt in range(5):
        try:
            with urlopen(request, timeout=90) as response:
                body = response.read()
            if not body.strip():
                raise ValueError("Open-Meteo returned an empty response body")
            try:
                payload = json.loads(body.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                excerpt = body[:300].decode("utf-8", errors="replace")
                raise ValueError(f"Open-Meteo returned a non-JSON response: {excerpt!r}") from exc
            if "hourly" not in payload:
                # Open-Meteo reports invalid parameters and unavailable dates as JSON errors.
                raise RuntimeError(f"Open-Meteo response has no hourly data: {payload}")
            return payload
        except HTTPError as exc:
            body = exc.read(300).decode("utf-8", errors="replace")
            if exc.code == 429 and "Hourly API request limit exceeded" in body:
                raise HourlyRequestLimit(body)
            last_error = RuntimeError(f"HTTP {exc.code} from Open-Meteo: {body or exc.reason}")
            if exc.code not in (429, 500, 502, 503, 504) or attempt == 4:
                raise last_error from exc
        except (URLError, TimeoutError):
            last_error = RuntimeError("Network error while contacting Open-Meteo")
            if attempt == 4:
                raise last_error
        except (ValueError, RuntimeError) as exc:
            last_error = exc
            if attempt == 4:
                raise RuntimeError(
                    f"Open-Meteo request failed after 5 attempts for {latitude:.5f}, "
                    f"{longitude:.5f}, {start} through {end}: {exc}\nRequest URL: {url}"
                ) from exc
        time.sleep(min(2 ** attempt, 30))
    raise RuntimeError(f"Weather request failed after retries: {last_error}")


def date_chunks(start: date, end: date, chunk_days: int) -> list[tuple[date, date]]:
    chunks = []
    chunk_start = start
    while chunk_start <= end:
        chunk_end = min(chunk_start + timedelta(days=chunk_days - 1), end)
        chunks.append((chunk_start, chunk_end))
        chunk_start = chunk_end + timedelta(days=1)
    return chunks


def completed_chunks(output: Path, stations: dict, chunks: list[tuple[date, date]]) -> set[tuple[str, str, int]]:
    """Find fully written station/date chunks so a rerun can resume safely."""
    if not output.exists() or output.stat().st_size == 0:
        return set()
    date_chunk = {
        (chunks[index][0] + timedelta(days=offset)): index
        for index, (chunk_start, chunk_end) in enumerate(chunks)
        for offset in range((chunk_end - chunk_start).days + 1)
    }
    counts: dict[tuple[str, str, int], int] = defaultdict(int)
    for frame in pd.read_csv(
        output,
        usecols=["timestamp", "site_name", "device_name"],
        chunksize=100_000,
        low_memory=False,
    ):
        frame["date"] = pd.to_datetime(frame["timestamp"], utc=True, errors="coerce").dt.date
        frame["chunk"] = frame["date"].map(date_chunk)
        frame = frame.dropna(subset=["chunk"])
        frame = frame.drop_duplicates(["site_name", "device_name", "timestamp"])
        grouped = frame.groupby(["site_name", "device_name", "chunk"], dropna=False).size()
        for (site, device, chunk_index), count in grouped.items():
            counts[(str(site), str(device), int(chunk_index))] += int(count)
    completed = set()
    for (site, device), _coords in stations.items():
        for index, (chunk_start, chunk_end) in enumerate(chunks):
            expected = ((chunk_end - chunk_start).days + 1) * 24
            key = (site, device, index)
            if counts.get(key, 0) == expected:
                completed.add(key)
    return completed


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT, help="Dataset root containing calibrated/.")
    parser.add_argument(
        "--output", type=Path,
        default=ROOT / "datapipeline/weather/openmeteo_nairobi_hourly.csv",
        help="Output CSV path.",
    )
    parser.add_argument("--start-date", type=date.fromisoformat, help="Override earliest calibrated date (YYYY-MM-DD).")
    parser.add_argument("--end-date", type=date.fromisoformat, help="Override latest calibrated date (YYYY-MM-DD).")
    parser.add_argument("--request-delay", type=float, default=0.2, help="Seconds between station requests.")
    parser.add_argument("--chunk-days", type=int, default=180, help="Days per API request; smaller chunks reduce timeouts.")
    args = parser.parse_args()

    stations, observed_start, observed_end = station_catalog(args.root)
    start = args.start_date or observed_start
    end = args.end_date or observed_end
    if end < start:
        parser.error("--end-date must be on or after --start-date")
    if args.chunk_days < 1:
        parser.error("--chunk-days must be at least 1")

    args.output.parent.mkdir(parents=True, exist_ok=True)
    chunks = date_chunks(start, end, args.chunk_days)
    done = completed_chunks(args.output, stations, chunks)
    exists_with_data = args.output.exists() and args.output.stat().st_size > 0
    columns = [
        "timestamp", "site_name", "device_name", "latitude", "longitude",
        "temperature_2m", "relative_humidity_2m", "dew_point_2m",
        "precipitation", "rain", "wind_speed_10m", "wind_direction_10m",
        "wind_gusts_10m", "surface_pressure", "cloud_cover",
    ]
    row_count = 0
    with args.output.open("a" if exists_with_data else "w", newline="", encoding="utf-8") as output_file:
        writer = csv.DictWriter(output_file, fieldnames=columns)
        if not exists_with_data:
            writer.writeheader()
        for index, ((site, device), (latitude, longitude)) in enumerate(stations.items(), start=1):
            station_rows = 0
            for chunk_index, (chunk_start, chunk_end) in enumerate(chunks):
                if (site, device, chunk_index) in done:
                    continue
                try:
                    payload = fetch_weather(latitude, longitude, chunk_start, chunk_end)
                except HourlyRequestLimit as exc:
                    parser.exit(
                        2,
                        "Open-Meteo's hourly request limit has been reached. "
                        "Completed chunks are saved; rerun this command after the quota resets "
                        "to continue. Existing completed chunks will be skipped.\n",
                    )
                except Exception as exc:
                    raise RuntimeError(
                        f"Failed for {site} ({device}), {chunk_start} through {chunk_end}: {exc}"
                    ) from exc
                hourly = payload["hourly"]
                times = hourly.get("time", [])
                for position, timestamp in enumerate(times):
                    row = {
                        "timestamp": pd.to_datetime(timestamp, utc=True).isoformat(),
                        "site_name": site,
                        "device_name": device,
                        "latitude": latitude,
                        "longitude": longitude,
                    }
                    for field in HOURLY_FIELDS:
                        values = hourly.get(field, [])
                        row[field] = values[position] if position < len(values) else ""
                    writer.writerow(row)
                station_rows += len(times)
                row_count += len(times)
                output_file.flush()
                print(
                    f"[{index}/{len(stations)}] {site} ({device}) "
                    f"{chunk_start}–{chunk_end}: {len(times):,} rows"
                )
                done.add((site, device, chunk_index))
                if args.request_delay > 0:
                    time.sleep(args.request_delay)
            if station_rows == 0:
                print(f"[{index}/{len(stations)}] {site} ({device}): already complete; skipped")
    print(f"Appended {row_count:,} rows; output is {args.output}")
    print(f"Date range: {start} through {end}; timestamps are UTC; wind speed is km/h.")


if __name__ == "__main__":
    main()
